import logging
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import acquire_user_xact_lock, release_task_lock, try_acquire_task_lock
from app.litellm_client import LiteLLMClient, compute_worst_case_request_cost
from app.models import BillingCycle, User, UserKey
from app.money import ZERO, to_cents, to_decimal, to_micro_dollar_down
from app.services.balance_cache import BalanceCache
from app.services.billing import (
    close_and_roll_cycle,
    compute_user_safety_reserve,
    create_alert_if_new,
    create_notification_if_new,
    cycle_month_for_time,
    days_until_month_end,
    get_effective_min_fee,
    get_open_cycle,
    next_cycle_month,
    previous_cycle_month,
    sync_user_budget,
)
from app.services.config_service import get_all_config

logger = logging.getLogger(__name__)


async def run_safety_reserve_refresh_task(litellm: LiteLLMClient) -> Decimal:
    """Refresh worst-case single-request cost from GET /model_group/info (design §4.9)."""
    groups = await litellm.get_model_group_info()
    return compute_worst_case_request_cost(groups)


async def run_reconcile_task(
    session: AsyncSession,
    litellm: LiteLLMClient,
    balance_cache: BalanceCache,
    *,
    worst_case_request_cost: Decimal = ZERO,
    reconcile_keys: bool = True,
) -> dict[str, int]:
    """Scan managed users only via GET /user/list & reconcile max_budget + unknown keys (design §4.4)."""
    locked = await try_acquire_task_lock(session, "reconcile")
    if not locked:
        return {"skipped": 1, "users_checked": 0, "budgets_synced": 0, "unknown_keys": 0}

    run_id = str(uuid4())
    stats = {"skipped": 0, "users_checked": 0, "budgets_synced": 0, "unknown_keys": 0}
    try:
        managed_users = {
            u.id: u for u in (await session.execute(select(User))).scalars().all()
        }
        if not managed_users:
            return stats

        config = await get_all_config(session)
        page = 1
        while True:
            litellm_users, total_pages = await litellm.list_users(page=page, page_size=100)
            for info in litellm_users:
                user = managed_users.get(info.user_id)
                if user is None:
                    # Strictly ignore LiteLLM users not owned by AIMeter (design §2, §4.4)
                    continue

                stats["users_checked"] += 1
                await acquire_user_xact_lock(session, user.id)
                cycle = await get_open_cycle(session, user.id)
                if cycle is not None:
                    safety_reserve = await compute_user_safety_reserve(
                        session,
                        user.id,
                        config=config,
                        worst_case_request_cost=worst_case_request_cost,
                    )
                    decision = await sync_user_budget(
                        session,
                        litellm,
                        user=user,
                        cycle=cycle,
                        current_spend=info.spend,
                        safety_reserve=safety_reserve,
                        run_id=run_id,
                        actor="reconcile",
                    )
                    stats["budgets_synced"] += 1
                    current_mb = to_micro_dollar_down(info.max_budget) if info.max_budget is not None else None
                    if current_mb != decision.target_max_budget:
                        balance_cache.invalidate(user.id)

                if reconcile_keys:
                    known_refs = set(
                        (
                            await session.execute(
                                select(UserKey.litellm_key_ref).where(
                                    UserKey.user_id == user.id,
                                    UserKey.revoked_at.is_(None),
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    k_page = 1
                    while True:
                        refs, k_total_pages = await litellm.list_keys(
                            user_id=user.id, page=k_page, page_size=100
                        )
                        for ref in refs:
                            if ref not in known_refs:
                                created = await create_alert_if_new(
                                    session,
                                    alert_type="unknown_key",
                                    user_id=user.id,
                                    dedupe_key=f"unknown_key:{user.id}:{ref}",
                                    detail={"litellm_key_ref": ref},
                                )
                                if created:
                                    stats["unknown_keys"] += 1
                        if k_page >= k_total_pages:
                            break
                        k_page += 1

            if page >= total_pages:
                break
            page += 1

        await session.commit()
        return stats
    finally:
        await release_task_lock(session, "reconcile")


async def run_month_end_settlement_task(
    session: AsyncSession,
    litellm: LiteLLMClient,
    balance_cache: BalanceCache,
    *,
    worst_case_request_cost: Decimal = ZERO,
    now: datetime | None = None,
) -> dict[str, int]:
    """Close ended billing cycles and open the current month cycle (design §4.8)."""
    now = now or datetime.now(UTC)
    locked = await try_acquire_task_lock(session, "month_end_settlement")
    if not locked:
        return {"skipped": 1, "settled": 0}

    run_id = str(uuid4())
    stats = {"skipped": 0, "settled": 0}
    try:
        config = await get_all_config(session)
        billing_tz = config.get("billing_timezone", "UTC")
        current_month = cycle_month_for_time(now, billing_tz)
        target_close_month = previous_cycle_month(current_month)

        users = list((await session.execute(select(User))).scalars().all())
        for user in users:
            cycle = await session.get(BillingCycle, (user.id, target_close_month))
            if cycle is None:
                continue
            await close_and_roll_cycle(
                session,
                litellm,
                balance_cache,
                user=user,
                cycle=cycle,
                next_month=next_cycle_month(cycle.month),
                worst_case_request_cost=worst_case_request_cost,
                now=now,
                run_id=run_id,
            )
            stats["settled"] += 1

        await session.commit()
        return stats
    finally:
        await release_task_lock(session, "month_end_settlement")


async def run_month_end_reminder_task(
    session: AsyncSession,
    litellm: LiteLLMClient,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """Create deduped in-app reminders before month end if projected wallet < next min_fee (design §4.8)."""
    now = now or datetime.now(UTC)
    locked = await try_acquire_task_lock(session, "month_end_reminder")
    if not locked:
        return {"skipped": 1, "reminded": 0}

    stats = {"skipped": 0, "reminded": 0}
    try:
        config = await get_all_config(session)
        billing_tz = config.get("billing_timezone", "UTC")
        reminder_days = [int(d) for d in config.get("reminder_days_before_end", [7, 1])]
        days_left = days_until_month_end(now, billing_tz)
        if days_left not in reminder_days:
            return stats

        current_month = cycle_month_for_time(now, billing_tz)
        variant = f"days_left_{days_left}"

        users = list((await session.execute(select(User))).scalars().all())
        for user in users:
            cycle = await get_open_cycle(session, user.id)
            if cycle is None or cycle.month != current_month or cycle.activated_at is None:
                continue

            info = await litellm.get_user_info(user.id)
            usage_so_far = max(ZERO, to_decimal(info.spend) - to_decimal(cycle.spend_start))
            projected_charge = max(usage_so_far, to_decimal(cycle.min_fee_cycle))
            wallet_pool = to_decimal(cycle.wallet_start) + to_decimal(cycle.topups_total)
            projected_wallet_end = wallet_pool - projected_charge
            next_min_fee = get_effective_min_fee(user.min_fee, config)

            if projected_wallet_end < next_min_fee:
                required_topup = to_cents(next_min_fee - projected_wallet_end)
                created = await create_notification_if_new(
                    session,
                    user_id=user.id,
                    notif_type="month_end_reminder",
                    cycle_month=current_month,
                    variant=variant,
                    channel="in_app",
                    payload={
                        "days_left": days_left,
                        "current_balance": f"{to_cents(max(ZERO, wallet_pool - usage_so_far)):.2f}",
                        "usage_so_far": str(usage_so_far),
                        "projected_charge": f"{to_cents(projected_charge):.2f}",
                        "projected_wallet_end": f"{to_cents(projected_wallet_end):.2f}",
                        "next_min_fee": f"{next_min_fee:.2f}",
                        "required_topup": f"{required_topup:.2f}",
                        "message": f"距离月底还有 {days_left} 天，不充值则下月将停服，预计至少需充值 ${required_topup:.2f}。",
                    },
                )
                if created:
                    stats["reminded"] += 1

        await session.commit()
        return stats
    finally:
        await release_task_lock(session, "month_end_reminder")
