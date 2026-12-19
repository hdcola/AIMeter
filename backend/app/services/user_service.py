from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.litellm_client import LiteLLMClient, LiteLLMError
from app.models import BillingCycle, User
from app.money import ZERO, to_cents, to_spend
from app.services.audit import write_audit_log
from app.services.auth_service import create_auth_token
from app.services.billing import cycle_month_for_time
from app.services.config_service import get_all_config, get_effective_min_fee


class UserConflictError(Exception):
    pass


async def onboard_user(
    session: AsyncSession,
    litellm: LiteLLMClient,
    settings: Settings,
    *,
    email: str,
    actor: str,
    role: str = "user",
    min_fee: Decimal | None = None,
    now: datetime | None = None,
) -> tuple[User, str, BillingCycle]:
    """Admin onboarding (design §4.1).

    Creates local user + invite token, provisions LiteLLM internal_user_viewer
    with max_budget=0 and no password/budget_duration, and creates initial billing_cycle.
    """
    now = now or datetime.now(UTC)
    normalized_email = email.strip().lower()
    existing = (await session.execute(select(User).where(User.email == normalized_email))).scalar_one_or_none()
    if existing is not None:
        raise UserConflictError(f"Email already exists: {normalized_email}")

    config = await get_all_config(session)
    user = User(
        id=str(uuid4()),
        email=normalized_email,
        password_hash=None,
        role=role,
        status="invited",
        manual_hold=False,
        min_fee=to_cents(min_fee) if min_fee is not None else None,
    )
    session.add(user)
    await session.flush()

    try:
        await litellm.create_user(
            user_id=user.id,
            user_email=normalized_email,
            max_budget=ZERO,
        )
        info = await litellm.get_user_info(user.id)
    except LiteLLMError:
        await session.rollback()
        raise

    billing_tz = config.get("billing_timezone", "UTC")
    month = cycle_month_for_time(now, billing_tz)
    effective_min_fee = get_effective_min_fee(user.min_fee, config)

    cycle = BillingCycle(
        user_id=user.id,
        month=month,
        spend_start=to_spend(info.spend),
        min_fee=effective_min_fee,
        min_fee_cycle=effective_min_fee,
        activated_at=None,
        wallet_start=ZERO,
        topups_total=ZERO,
        status="open",
        synced_at=now,
        last_max_budget=ZERO,
    )
    session.add(cycle)

    invite_token, _ = await create_auth_token(
        session,
        user_id=user.id,
        purpose="invite",
        ttl_hours=settings.invite_token_ttl_hours,
    )
    await write_audit_log(
        session,
        actor=actor,
        action="user.onboard",
        target_user=user.id,
        ref_type="users",
        ref_id=user.id,
        detail={"email": normalized_email, "role": role, "cycle_month": month},
    )
    await session.flush()
    return user, invite_token, cycle
