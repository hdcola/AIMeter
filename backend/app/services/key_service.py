from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import acquire_user_xact_lock
from app.litellm_client import LiteLLMClient
from app.models import User, UserKey
from app.money import ZERO, to_micro_dollar_down
from app.services.audit import write_audit_log
from app.services.balance_cache import BalanceCache
from app.services.billing import (
    compute_cycle_limit,
    compute_user_safety_reserve,
    get_open_cycle,
    sync_user_budget,
)
from app.services.config_service import get_all_config


class KeyOperationError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


async def list_user_keys(session: AsyncSession, user_id: str) -> list[UserKey]:
    stmt = (
        select(UserKey)
        .where(UserKey.user_id == user_id, UserKey.revoked_at.is_(None))
        .order_by(UserKey.created_at.desc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def create_user_key(
    session: AsyncSession,
    litellm: LiteLLMClient,
    balance_cache: BalanceCache,
    *,
    user: User,
    key_alias: str | None = None,
    max_parallel_requests: int | None = None,
    worst_case_request_cost: Decimal = ZERO,
) -> tuple[str, UserKey, Decimal]:
    """Create a LiteLLM key with strict race-free ordering (design §4.4).

    1. Under user lock, compute new safety_reserve INCLUDING the new key's max_parallel_requests.
    2. Lower user max_budget on LiteLLM FIRST (so new key cannot burst above old window).
    3. Generate key on LiteLLM (explicit key-level max_parallel_requests, allowed_routes=["llm_api_routes"]).
    4. Persist UserKey row and audit log.
    Returns (plaintext_key, user_key_row, new_safety_reserve).
    """
    await acquire_user_xact_lock(session, user.id)
    config = await get_all_config(session)
    parallel = (
        max_parallel_requests
        if max_parallel_requests is not None
        else int(config.get("max_parallel_requests", 2))
    )
    if parallel < 1:
        raise KeyOperationError("max_parallel_requests must be >= 1", status_code=400)

    cycle = await get_open_cycle(session, user.id)
    if cycle is None:
        raise KeyOperationError("No open billing cycle for user.", status_code=400)

    new_safety_reserve = await compute_user_safety_reserve(
        session,
        user.id,
        config=config,
        worst_case_request_cost=worst_case_request_cost,
        extra_parallel_requests=parallel,
    )

    info = await litellm.get_user_info(user.id)
    remaining = compute_cycle_limit(cycle) - info.spend
    if cycle.activated_at is not None and not user.manual_hold and remaining <= new_safety_reserve:
        # Stop user or refuse creating key when wallet cannot cover new safety_reserve
        raise KeyOperationError(
            "Insufficient wallet balance to cover safety_reserve for the new key.",
            status_code=409,
        )

    # Step 2: update user max_budget FIRST before generating key
    decision = await sync_user_budget(
        session,
        litellm,
        user=user,
        cycle=cycle,
        current_spend=info.spend,
        safety_reserve=new_safety_reserve,
        actor=user.id,
    )

    # Step 3: generate key on LiteLLM
    generated = await litellm.generate_key(
        user_id=user.id,
        max_parallel_requests=parallel,
        key_alias=key_alias,
        allowed_routes=["llm_api_routes"],
    )

    # Step 4: persist local row
    row = UserKey(
        id=str(uuid4()),
        user_id=user.id,
        litellm_key_ref=generated.token_ref,
        key_alias=generated.key_alias,
        key_last4=generated.key[-4:] if len(generated.key) >= 4 else generated.key,
        max_parallel_requests=parallel,
    )
    session.add(row)
    await write_audit_log(
        session,
        actor=user.id,
        action="key.create",
        target_user=user.id,
        ref_type="user_keys",
        ref_id=row.id,
        detail={
            "key_alias": row.key_alias,
            "key_last4": row.key_last4,
            "max_parallel_requests": parallel,
            "safety_reserve": str(new_safety_reserve),
            "target_max_budget": str(decision.target_max_budget),
        },
    )
    await session.flush()
    balance_cache.invalidate(user.id)
    return generated.key, row, new_safety_reserve


async def delete_user_key(
    session: AsyncSession,
    litellm: LiteLLMClient,
    balance_cache: BalanceCache,
    *,
    user: User,
    key_id: str,
    worst_case_request_cost: Decimal = ZERO,
) -> UserKey:
    """Delete a user's key with strict IDOR check and safe ordering (design §4.4 / §8 / §12).

    1. Verify (id, user_id) ownership.
    2. Delete key on LiteLLM FIRST.
    3. Mark revoked locally, then recompute and raise user max_budget.
    """
    await acquire_user_xact_lock(session, user.id)
    row = (
        await session.execute(
            select(UserKey).where(
                UserKey.id == key_id,
                UserKey.user_id == user.id,
                UserKey.revoked_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise KeyOperationError("Key not found.", status_code=404)

    await litellm.delete_key(row.litellm_key_ref)
    row.revoked_at = datetime.now(UTC)
    await session.flush()

    config = await get_all_config(session)
    cycle = await get_open_cycle(session, user.id)
    new_safety_reserve = await compute_user_safety_reserve(
        session,
        user.id,
        config=config,
        worst_case_request_cost=worst_case_request_cost,
    )
    if cycle is not None:
        info = await litellm.get_user_info(user.id)
        await sync_user_budget(
            session,
            litellm,
            user=user,
            cycle=cycle,
            current_spend=info.spend,
            safety_reserve=new_safety_reserve,
            actor=user.id,
        )

    await write_audit_log(
        session,
        actor=user.id,
        action="key.delete",
        target_user=user.id,
        ref_type="user_keys",
        ref_id=row.id,
        detail={"key_last4": row.key_last4, "safety_reserve": str(to_micro_dollar_down(new_safety_reserve))},
    )
    await session.flush()
    balance_cache.invalidate(user.id)
    return row


async def rotate_user_key(
    session: AsyncSession,
    litellm: LiteLLMClient,
    balance_cache: BalanceCache,
    *,
    user: User,
    key_id: str,
    worst_case_request_cost: Decimal = ZERO,
) -> tuple[str, UserKey, Decimal]:
    """Two-step key rotation (design §4.6 / §12): create new key, then delete old key."""
    old_row = (
        await session.execute(
            select(UserKey).where(
                UserKey.id == key_id,
                UserKey.user_id == user.id,
                UserKey.revoked_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if old_row is None:
        raise KeyOperationError("Key not found.", status_code=404)

    plaintext, new_row, _ = await create_user_key(
        session,
        litellm,
        balance_cache,
        user=user,
        key_alias=old_row.key_alias,
        max_parallel_requests=old_row.max_parallel_requests,
        worst_case_request_cost=worst_case_request_cost,
    )
    await delete_user_key(
        session,
        litellm,
        balance_cache,
        user=user,
        key_id=old_row.id,
        worst_case_request_cost=worst_case_request_cost,
    )
    config = await get_all_config(session)
    converged_reserve = await compute_user_safety_reserve(
        session,
        user.id,
        config=config,
        worst_case_request_cost=worst_case_request_cost,
    )
    return plaintext, new_row, converged_reserve
