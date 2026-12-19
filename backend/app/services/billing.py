import calendar
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import acquire_user_xact_lock
from app.litellm_client import LiteLLMClient
from app.models import Alert, BillingCycle, Notification, Topup, User, UserKey
from app.money import ZERO, to_cents, to_decimal, to_micro_dollar_down, to_spend
from app.services.audit import write_audit_log
from app.services.balance_cache import BalanceCache
from app.services.config_service import get_all_config, get_effective_min_fee


def get_zone(billing_timezone: str) -> ZoneInfo:
    return ZoneInfo(billing_timezone or "UTC")


def cycle_month_for_time(dt: datetime, billing_timezone: str) -> str:
    local = dt.astimezone(get_zone(billing_timezone))
    return f"{local.year:04d}-{local.month:02d}"


def previous_cycle_month(month: str) -> str:
    year, mon = map(int, month.split("-"))
    if mon == 1:
        return f"{year - 1:04d}-12"
    return f"{year:04d}-{mon - 1:02d}"


def next_cycle_month(month: str) -> str:
    year, mon = map(int, month.split("-"))
    if mon == 12:
        return f"{year + 1:04d}-01"
    return f"{year:04d}-{mon + 1:02d}"


def month_bounds(month: str) -> tuple[str, str, int]:
    """Return (start_date, end_date, days_in_month) for YYYY-MM."""
    year, mon = map(int, month.split("-"))
    days = calendar.monthrange(year, mon)[1]
    return f"{year:04d}-{mon:02d}-01", f"{year:04d}-{mon:02d}-{days:02d}", days


def remaining_days_inclusive(dt: datetime, billing_timezone: str) -> tuple[int, int]:
    """Return (remaining_days_including_today, total_days_in_month) in billing_timezone."""
    local = dt.astimezone(get_zone(billing_timezone))
    total = calendar.monthrange(local.year, local.month)[1]
    remaining = total - local.day + 1
    return remaining, total


def days_until_month_end(dt: datetime, billing_timezone: str) -> int:
    """Return days remaining after today until month end (0 on last day of month)."""
    local = dt.astimezone(get_zone(billing_timezone))
    total = calendar.monthrange(local.year, local.month)[1]
    return total - local.day


def tz_offset_minutes_js(dt: datetime, billing_timezone: str) -> int:
    """Return LiteLLM/JS getTimezoneOffset() minutes (UTC+8 -> -480)."""
    local = dt.astimezone(get_zone(billing_timezone))
    offset = local.utcoffset()
    if offset is None:
        return 0
    return -int(offset.total_seconds() // 60)


def compute_prorated_min_fee(min_fee: Decimal, dt: datetime, billing_timezone: str) -> Decimal:
    """Design §4.8: mid-month activation min_fee_cycle = min_fee * remaining_days / total_days."""
    remaining, total = remaining_days_inclusive(dt, billing_timezone)
    return to_cents(to_decimal(min_fee) * Decimal(remaining) / Decimal(total))


def compute_cycle_limit(cycle: BillingCycle) -> Decimal:
    return to_decimal(cycle.spend_start) + to_decimal(cycle.wallet_start) + to_decimal(cycle.topups_total)


async def get_active_keys_parallel_sum(session: AsyncSession, user_id: str) -> int:
    stmt = select(func.coalesce(func.sum(UserKey.max_parallel_requests), 0)).where(
        UserKey.user_id == user_id,
        UserKey.revoked_at.is_(None),
    )
    return int((await session.execute(stmt)).scalar() or 0)


async def compute_user_safety_reserve(
    session: AsyncSession,
    user_id: str,
    *,
    config: dict[str, Any],
    worst_case_request_cost: Decimal,
    extra_parallel_requests: int = 0,
) -> Decimal:
    """Design §4.4 / §4.9: dynamic safety_reserve = sum(active keys max_parallel_requests) * worst_case_cost."""
    mode = config.get("safety_reserve_mode", "auto")
    if mode == "fixed":
        return to_decimal(config.get("safety_reserve_fixed", "0.00"))
    parallel_sum = await get_active_keys_parallel_sum(session, user_id) + extra_parallel_requests
    if parallel_sum <= 0:
        return ZERO
    return to_decimal(parallel_sum) * to_decimal(worst_case_request_cost)


async def create_alert_if_new(
    session: AsyncSession,
    *,
    alert_type: str,
    dedupe_key: str,
    user_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> bool:
    stmt = (
        insert(Alert)
        .values(
            id=str(uuid4()),
            type=alert_type,
            user_id=user_id,
            dedupe_key=dedupe_key,
            detail_json=detail or {},
            status="open",
        )
        .on_conflict_do_nothing(index_elements=[Alert.dedupe_key])
    )
    result = await session.execute(stmt)
    return (result.rowcount or 0) > 0


async def create_notification_if_new(
    session: AsyncSession,
    *,
    user_id: str,
    notif_type: str,
    cycle_month: str,
    variant: str = "default",
    channel: str = "in_app",
    payload: dict[str, Any] | None = None,
) -> bool:
    stmt = (
        insert(Notification)
        .values(
            id=str(uuid4()),
            user_id=user_id,
            type=notif_type,
            channel=channel,
            cycle_month=cycle_month,
            variant=variant,
            payload_json=payload or {},
        )
        .on_conflict_do_nothing(constraint="uq_notifications_dedupe")
    )
    result = await session.execute(stmt)
    return (result.rowcount or 0) > 0


@dataclass(frozen=True)
class SyncResult:
    target_max_budget: Decimal
    in_service: bool
    reason: str
    spend_regression: bool = False


def determine_target_max_budget(
    *,
    user: User,
    cycle: BillingCycle,
    current_spend: Decimal,
    safety_reserve: Decimal,
) -> SyncResult:
    """Compute target LiteLLM max_budget using Decimal ROUND_DOWN to 6 decimals.

    Design §4.4 / §4.8 / §12:
    - spend < spend_start -> regression! Stop service immediately.
    - manual_hold -> stop service.
    - unactivated cycle -> stop service.
    - remaining <= safety_reserve -> stop service.
    - otherwise -> max_budget = limit - safety_reserve (rounded down to micro-dollar).
    """
    spend_now = to_spend(current_spend)
    spend_start = to_spend(cycle.spend_start)
    stopped_budget = to_micro_dollar_down(spend_now)

    if spend_now < spend_start:
        return SyncResult(
            target_max_budget=stopped_budget,
            in_service=False,
            reason="spend_regression",
            spend_regression=True,
        )
    if user.manual_hold:
        return SyncResult(target_max_budget=stopped_budget, in_service=False, reason="manual_hold")
    if cycle.activated_at is None:
        return SyncResult(
            target_max_budget=stopped_budget,
            in_service=False,
            reason="below_min_fee",
        )

    limit = compute_cycle_limit(cycle)
    remaining = limit - spend_now
    if remaining <= safety_reserve:
        return SyncResult(
            target_max_budget=stopped_budget,
            in_service=False,
            reason="insufficient_balance",
        )

    target = to_micro_dollar_down(limit - safety_reserve)
    if target <= spend_now:
        return SyncResult(
            target_max_budget=stopped_budget,
            in_service=False,
            reason="insufficient_balance",
        )
    return SyncResult(target_max_budget=target, in_service=True, reason="ok")


async def sync_user_budget(
    session: AsyncSession,
    litellm: LiteLLMClient,
    *,
    user: User,
    cycle: BillingCycle,
    current_spend: Decimal,
    safety_reserve: Decimal,
    run_id: str | None = None,
    actor: str = "system",
) -> SyncResult:
    """Apply recalculated max_budget to LiteLLM and update billing_cycles sync fields."""
    decision = determine_target_max_budget(
        user=user,
        cycle=cycle,
        current_spend=current_spend,
        safety_reserve=safety_reserve,
    )

    if decision.spend_regression:
        await create_alert_if_new(
            session,
            alert_type="spend_regression",
            user_id=user.id,
            dedupe_key=f"spend_regression:{user.id}:{cycle.month}:{to_spend(current_spend)}",
            detail={
                "month": cycle.month,
                "spend_start": str(cycle.spend_start),
                "observed_spend": str(to_spend(current_spend)),
            },
        )
        await write_audit_log(
            session,
            actor=actor,
            action="budget.stop_spend_regression",
            target_user=user.id,
            ref_type="billing_cycles",
            ref_id=f"{user.id}:{cycle.month}",
            detail={
                "spend_start": str(cycle.spend_start),
                "observed_spend": str(to_spend(current_spend)),
            },
        )

    await litellm.update_user_budget(user_id=user.id, max_budget=decision.target_max_budget)
    cycle.synced_at = datetime.now(UTC)
    cycle.last_max_budget = decision.target_max_budget
    cycle.last_sync_run_id = run_id or str(uuid4())
    await session.flush()
    return decision


async def get_open_cycle(session: AsyncSession, user_id: str) -> BillingCycle | None:
    stmt = (
        select(BillingCycle)
        .where(BillingCycle.user_id == user_id, BillingCycle.status == "open")
        .order_by(BillingCycle.month.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def apply_topup(
    session: AsyncSession,
    litellm: LiteLLMClient,
    balance_cache: BalanceCache,
    *,
    user_id: str,
    order_id: str,
    amount: Decimal,
    actor: str,
    source: str = "manual",
    worst_case_request_cost: Decimal = ZERO,
    now: datetime | None = None,
) -> tuple[Topup, bool]:
    """Idempotently record and apply a topup under per-user advisory lock.

    Returns (topup, created_or_applied). If order_id was already applied, returns existing row.
    """
    now = now or datetime.now(UTC)
    amount_cents = to_cents(amount)
    if amount_cents <= ZERO:
        raise ValueError("Topup amount must be positive.")

    await acquire_user_xact_lock(session, user_id)

    user = await session.get(User, user_id)
    if user is None:
        raise LookupError(f"User not found: {user_id}")

    existing = (await session.execute(select(Topup).where(Topup.order_id == order_id))).scalar_one_or_none()
    if existing is not None:
        if existing.status == "applied":
            return existing, False
        topup = existing
    else:
        topup = Topup(
            id=str(uuid4()),
            user_id=user_id,
            order_id=order_id,
            amount=amount_cents,
            currency="USD",
            status="pending",
            source=source,
        )
        session.add(topup)
        await session.flush()

    config = await get_all_config(session)
    billing_tz = config.get("billing_timezone", "UTC")
    cycle = await get_open_cycle(session, user_id)
    if cycle is None:
        month = cycle_month_for_time(now, billing_tz)
        info = await litellm.get_user_info(user_id)
        min_fee = get_effective_min_fee(user.min_fee, config)
        cycle = BillingCycle(
            user_id=user_id,
            month=month,
            spend_start=to_spend(info.spend),
            min_fee=min_fee,
            min_fee_cycle=min_fee,
            wallet_start=ZERO,
            topups_total=ZERO,
            status="open",
        )
        session.add(cycle)
        await session.flush()

    safety_reserve = await compute_user_safety_reserve(
        session,
        user_id,
        config=config,
        worst_case_request_cost=worst_case_request_cost,
    )

    try:
        info = await litellm.get_user_info(user_id)
        cycle.topups_total = to_cents(to_decimal(cycle.topups_total) + amount_cents)
        wallet_available = to_decimal(cycle.wallet_start) + to_decimal(cycle.topups_total)

        if cycle.activated_at is None:
            prorated_fee = compute_prorated_min_fee(to_decimal(cycle.min_fee), now, billing_tz)
            if wallet_available >= prorated_fee and wallet_available > safety_reserve:
                cycle.min_fee_cycle = prorated_fee
                cycle.activated_at = now

        topup.cycle_month = cycle.month
        decision = await sync_user_budget(
            session,
            litellm,
            user=user,
            cycle=cycle,
            current_spend=info.spend,
            safety_reserve=safety_reserve,
            actor=actor,
        )
        topup.status = "applied"
        topup.applied_at = now

        await write_audit_log(
            session,
            actor=actor,
            action="topup.apply",
            target_user=user_id,
            ref_type="topups",
            ref_id=topup.id,
            detail={
                "order_id": order_id,
                "amount": f"{amount_cents:.2f}",
                "cycle_month": cycle.month,
                "target_max_budget": str(decision.target_max_budget),
                "in_service": decision.in_service,
                "reason": decision.reason,
            },
        )
        await session.flush()
    except Exception:
        topup.status = "failed"
        await session.flush()
        raise

    balance_cache.invalidate(user_id)
    return topup, True


async def close_and_roll_cycle(
    session: AsyncSession,
    litellm: LiteLLMClient,
    balance_cache: BalanceCache,
    *,
    user: User,
    cycle: BillingCycle,
    next_month: str,
    worst_case_request_cost: Decimal = ZERO,
    now: datetime | None = None,
    run_id: str | None = None,
) -> tuple[BillingCycle, BillingCycle]:
    """Idempotently settle a billing cycle and open the next cycle (design §4.8)."""
    now = now or datetime.now(UTC)
    await acquire_user_xact_lock(session, user.id)
    config = await get_all_config(session)
    safety_reserve = await compute_user_safety_reserve(
        session,
        user.id,
        config=config,
        worst_case_request_cost=worst_case_request_cost,
    )

    info = await litellm.get_user_info(user.id)

    if cycle.status == "open":
        spend_end = to_spend(info.spend)
        spend_start = to_spend(cycle.spend_start)
        usage = max(ZERO, spend_end - spend_start)
        wallet_pool = to_decimal(cycle.wallet_start) + to_decimal(cycle.topups_total)

        if cycle.activated_at is not None:
            charge = to_cents(max(usage, to_decimal(cycle.min_fee_cycle)))
        else:
            charge = to_cents(usage)

        wallet_end = to_cents(max(ZERO, wallet_pool - charge))
        overdraft = to_cents(max(ZERO, charge - wallet_pool))

        cycle.spend_end = spend_end
        cycle.usage = usage
        cycle.charge = charge
        cycle.wallet_end = wallet_end
        cycle.overdraft = overdraft
        cycle.status = "closed"
        cycle.closed_at = now

        if overdraft > ZERO:
            await create_alert_if_new(
                session,
                alert_type="overdraft",
                user_id=user.id,
                dedupe_key=f"overdraft:{user.id}:{cycle.month}",
                detail={
                    "month": cycle.month,
                    "overdraft": f"{overdraft:.2f}",
                    "charge": f"{charge:.2f}",
                    "wallet_pool": f"{to_cents(wallet_pool):.2f}",
                },
            )

        await write_audit_log(
            session,
            actor="system",
            action="billing_cycle.close",
            target_user=user.id,
            ref_type="billing_cycles",
            ref_id=f"{user.id}:{cycle.month}",
            detail={
                "spend_end": str(spend_end),
                "usage": str(usage),
                "charge": f"{charge:.2f}",
                "wallet_end": f"{wallet_end:.2f}",
                "overdraft": f"{overdraft:.2f}",
            },
        )

    existing_next = await session.get(BillingCycle, (user.id, next_month))
    if existing_next is not None:
        return cycle, existing_next

    min_fee = get_effective_min_fee(user.min_fee, config)
    wallet_start = to_cents(cycle.wallet_end or ZERO)
    activated = wallet_start >= min_fee and wallet_start > safety_reserve

    new_cycle = BillingCycle(
        user_id=user.id,
        month=next_month,
        spend_start=to_spend(cycle.spend_end if cycle.spend_end is not None else info.spend),
        min_fee=min_fee,
        min_fee_cycle=min_fee,
        activated_at=now if activated else None,
        wallet_start=wallet_start,
        topups_total=ZERO,
        status="open",
    )
    session.add(new_cycle)
    await session.flush()

    decision = await sync_user_budget(
        session,
        litellm,
        user=user,
        cycle=new_cycle,
        current_spend=info.spend,
        safety_reserve=safety_reserve,
        run_id=run_id,
        actor="system",
    )

    if not activated:
        required_topup = to_cents(max(ZERO, min_fee - wallet_start))
        await create_notification_if_new(
            session,
            user_id=user.id,
            notif_type="next_month_stopped",
            cycle_month=next_month,
            variant="cycle_start",
            payload={
                "month": next_month,
                "wallet_balance": f"{wallet_start:.2f}",
                "min_fee": f"{min_fee:.2f}",
                "required_topup": f"{required_topup:.2f}",
                "message": "余额不足最低月费，本月服务已暂停，充值达标后立即恢复。",
            },
        )

    # Read-back check (design §4.8 step 3)
    verify_info = await litellm.get_user_info(user.id)
    if verify_info.max_budget is None or to_micro_dollar_down(verify_info.max_budget) != decision.target_max_budget:
        await litellm.update_user_budget(user_id=user.id, max_budget=decision.target_max_budget)

    balance_cache.invalidate(user.id)
    return cycle, new_cycle


async def build_balance_snapshot(
    session: AsyncSession,
    litellm: LiteLLMClient,
    user: User,
    *,
    worst_case_request_cost: Decimal = ZERO,
) -> dict[str, Any]:
    config = await get_all_config(session)
    cycle = await get_open_cycle(session, user.id)
    info = await litellm.get_user_info(user.id)
    safety_reserve = await compute_user_safety_reserve(
        session,
        user.id,
        config=config,
        worst_case_request_cost=worst_case_request_cost,
    )

    spend_now = to_decimal(info.spend)
    max_budget = to_decimal(info.max_budget) if info.max_budget is not None else ZERO
    in_service = (max_budget - spend_now) > ZERO

    if cycle is None:
        return {
            "currency": "USD",
            "cycle_month": None,
            "wallet_balance": "0.00",
            "available_balance": "0.00",
            "safety_reserve": f"{to_cents(safety_reserve):.2f}",
            "month_usage": "0.00",
            "min_fee_cycle": "0.00",
            "projected_charge": "0.00",
            "in_service": False,
            "stop_reason": "no_cycle",
            "activated": False,
            "manual_hold": user.manual_hold,
        }

    limit = compute_cycle_limit(cycle)
    balance = max(ZERO, limit - spend_now)
    available = max(ZERO, balance - safety_reserve)
    usage = max(ZERO, spend_now - to_decimal(cycle.spend_start))
    projected_charge = (
        max(usage, to_decimal(cycle.min_fee_cycle)) if cycle.activated_at is not None else ZERO
    )

    stop_reason: str | None = None
    if not in_service:
        if user.manual_hold:
            stop_reason = "manual_hold"
        elif cycle.activated_at is None:
            stop_reason = "below_min_fee"
        elif spend_now < to_decimal(cycle.spend_start):
            stop_reason = "spend_regression"
        else:
            stop_reason = "insufficient_balance"

    return {
        "currency": "USD",
        "cycle_month": cycle.month,
        "wallet_balance": f"{to_cents(balance):.2f}",
        "available_balance": f"{to_cents(available):.2f}",
        "safety_reserve": f"{to_cents(safety_reserve):.2f}",
        "month_usage": str(to_spend(usage)),
        "min_fee_cycle": f"{to_cents(cycle.min_fee_cycle):.2f}",
        "projected_charge": f"{to_cents(projected_charge):.2f}",
        "in_service": in_service,
        "stop_reason": stop_reason,
        "activated": cycle.activated_at is not None,
        "manual_hold": user.manual_hold,
    }
