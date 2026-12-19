from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.litellm_client import LiteLLMClient
from app.models import MonthlyUsage
from app.money import ZERO, to_decimal, to_spend
from app.services.billing import cycle_month_for_time, month_bounds, tz_offset_minutes_js
from app.services.config_service import get_all_config


def _normalize_model_name(raw_name: str) -> str:
    """Strip provider prefix (e.g. ``openai/fake-small`` -> ``fake-small``)."""
    return raw_name.split("/", 1)[1] if "/" in raw_name else raw_name


def _aggregate_activity_payload(payload: dict[str, Any]) -> tuple[Decimal, int, int, int, dict[str, Any], list[dict[str, Any]]]:
    """Aggregate LiteLLM /user/daily/activity(/aggregated) results.

    Contract notes (LiteLLM v1.108.2):
    - ``breakdown.model_groups`` uses model group names (e.g. ``fake-small``),
      while ``breakdown.models`` keys include provider prefixes (e.g.
      ``openai/fake-small``). Prefer ``model_groups`` and fall back to
      prefix-normalized ``models``.
    - ``metrics.api_requests`` includes HTTP 422 rejected requests in the total count.
    """
    results = payload.get("results", []) if isinstance(payload, dict) else []
    total_spend = ZERO
    prompt_tokens = 0
    completion_tokens = 0
    requests = 0
    models_breakdown: dict[str, dict[str, Any]] = {}
    daily_rows: list[dict[str, Any]] = []

    for day in results:
        if not isinstance(day, dict):
            continue
        metrics = day.get("metrics") or {}
        d_spend = to_decimal(metrics.get("spend", 0))
        d_prompt = int(metrics.get("prompt_tokens") or 0)
        d_completion = int(metrics.get("completion_tokens") or 0)
        # Note: LiteLLM api_requests counts HTTP 422 rejected requests as well.
        d_reqs = int(metrics.get("api_requests") or 0)

        total_spend += d_spend
        prompt_tokens += d_prompt
        completion_tokens += d_completion
        requests += d_reqs

        day_models: dict[str, Any] = {}
        breakdown = day.get("breakdown") or {}
        model_groups = breakdown.get("model_groups") or {}
        if isinstance(model_groups, dict) and model_groups:
            source_items = ((name, data) for name, data in model_groups.items())
        else:
            source_items = (
                (_normalize_model_name(name), data)
                for name, data in (breakdown.get("models") or {}).items()
            )
        for model_name, m_data in source_items:
            if not isinstance(m_data, dict):
                continue
            m_metrics = m_data.get("metrics") or m_data
            ms = to_decimal(m_metrics.get("spend", 0))
            mp = int(m_metrics.get("prompt_tokens") or 0)
            mc = int(m_metrics.get("completion_tokens") or 0)
            mr = int(m_metrics.get("api_requests") or 0)
            existing_day = day_models.get(model_name)
            if existing_day is not None:
                day_models[model_name] = {
                    "spend": str(to_spend(to_decimal(existing_day["spend"]) + ms)),
                    "prompt_tokens": existing_day["prompt_tokens"] + mp,
                    "completion_tokens": existing_day["completion_tokens"] + mc,
                    "requests": existing_day["requests"] + mr,
                }
            else:
                day_models[model_name] = {
                    "spend": str(to_spend(ms)),
                    "prompt_tokens": mp,
                    "completion_tokens": mc,
                    "requests": mr,
                }
            agg = models_breakdown.setdefault(
                model_name,
                {"spend": ZERO, "prompt_tokens": 0, "completion_tokens": 0, "requests": 0},
            )
            agg["spend"] += ms
            agg["prompt_tokens"] += mp
            agg["completion_tokens"] += mc
            agg["requests"] += mr

        daily_rows.append(
            {
                "date": day.get("date"),
                "spend": str(to_spend(d_spend)),
                "prompt_tokens": d_prompt,
                "completion_tokens": d_completion,
                "requests": d_reqs,
                "models": day_models,
            }
        )

    serialized_models = {
        k: {
            "spend": str(to_spend(v["spend"])),
            "prompt_tokens": v["prompt_tokens"],
            "completion_tokens": v["completion_tokens"],
            "requests": v["requests"],
        }
        for k, v in models_breakdown.items()
    }
    return to_spend(total_spend), prompt_tokens, completion_tokens, requests, serialized_models, daily_rows


async def get_daily_usage(
    session: AsyncSession,
    litellm: LiteLLMClient,
    *,
    user_id: str,
    month: str,
) -> dict[str, Any]:
    config = await get_all_config(session)
    billing_tz = config.get("billing_timezone", "UTC")
    start_date, end_date, _ = month_bounds(month)
    now = datetime.now(UTC)
    offset_minutes = tz_offset_minutes_js(now, billing_tz)

    payload = await litellm.get_daily_activity_aggregated(
        user_id=user_id,
        start_date=start_date,
        end_date=end_date,
        timezone_offset_minutes=offset_minutes,
    )
    spend, prompt_tokens, completion_tokens, requests, models_breakdown, daily_rows = (
        _aggregate_activity_payload(payload)
    )

    current_month = cycle_month_for_time(now, billing_tz)
    if month < current_month:
        # Persist closed month snapshot to avoid re-fetching upstream (design §4.3)
        stmt = (
            insert(MonthlyUsage)
            .values(
                user_id=user_id,
                month=month,
                spend=spend,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                requests=requests,
                breakdown_json={"models": models_breakdown, "daily": daily_rows},
                finalized_at=now,
            )
            .on_conflict_do_nothing(index_elements=[MonthlyUsage.user_id, MonthlyUsage.month])
        )
        await session.execute(stmt)
        await session.flush()

    return {
        "month": month,
        "timezone": billing_tz,
        "reference_only": True,
        "spend": str(spend),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "requests": requests,
        "models": models_breakdown,
        "daily": daily_rows,
    }


async def get_monthly_usage(
    session: AsyncSession,
    litellm: LiteLLMClient,
    *,
    user_id: str,
    from_month: str | None = None,
    to_month: str | None = None,
) -> list[dict[str, Any]]:
    stmt = select(MonthlyUsage).where(MonthlyUsage.user_id == user_id).order_by(MonthlyUsage.month.desc())
    if from_month:
        stmt = stmt.where(MonthlyUsage.month >= from_month)
    if to_month:
        stmt = stmt.where(MonthlyUsage.month <= to_month)
    rows = list((await session.execute(stmt)).scalars().all())
    result = [
        {
            "month": r.month,
            "spend": str(to_spend(r.spend)),
            "prompt_tokens": r.prompt_tokens,
            "completion_tokens": r.completion_tokens,
            "requests": r.requests,
            "models": (r.breakdown_json or {}).get("models", {}),
            "finalized_at": r.finalized_at.isoformat() if r.finalized_at else None,
        }
        for r in rows
    ]

    # Include current month live snapshot if within range
    config = await get_all_config(session)
    current_month = cycle_month_for_time(datetime.now(UTC), config.get("billing_timezone", "UTC"))
    in_range = (not from_month or current_month >= from_month) and (not to_month or current_month <= to_month)
    if in_range and not any(item["month"] == current_month for item in result):
        live = await get_daily_usage(session, litellm, user_id=user_id, month=current_month)
        result.insert(
            0,
            {
                "month": current_month,
                "spend": live["spend"],
                "prompt_tokens": live["prompt_tokens"],
                "completion_tokens": live["completion_tokens"],
                "requests": live["requests"],
                "models": live["models"],
                "finalized_at": None,
            },
        )
    return result
