from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import acquire_user_xact_lock, get_db
from app.deps import (
    AuthContext,
    get_balance_cache,
    get_litellm_client,
    get_worst_case_cost,
    require_admin,
)
from app.litellm_client import LiteLLMClient, LiteLLMError
from app.models import Alert, BillingCycle, User
from app.money import format_cents, to_cents, to_spend
from app.schemas import (
    AdminConfigUpdateRequest,
    AdminCreateUserRequest,
    AdminCreateUserResponse,
    AdminMinFeeRequest,
    AdminResetLinkResponse,
    AdminTopupRequest,
    AlertOut,
    StatementOut,
    TopupOut,
    UserOut,
)
from app.security import verify_password
from app.services.audit import write_audit_log
from app.services.auth_service import create_auth_token
from app.services.balance_cache import BalanceCache
from app.services.billing import (
    apply_topup,
    compute_user_safety_reserve,
    get_open_cycle,
    sync_user_budget,
)
from app.services.config_service import get_all_config, set_config_value
from app.services.user_service import UserConflictError, onboard_user

router = APIRouter(prefix="/admin", tags=["admin"])


def _user_out(user: User) -> UserOut:
    return UserOut(
        id=user.id,
        email=user.email,
        role=user.role,
        status=user.status,
        manual_hold=user.manual_hold,
        min_fee=format_cents(user.min_fee) if user.min_fee is not None else None,
        created_at=user.created_at,
    )


def _statement_out(row: BillingCycle) -> StatementOut:
    return StatementOut(
        month=row.month,
        spend_start=str(to_spend(row.spend_start)),
        spend_end=str(to_spend(row.spend_end)) if row.spend_end is not None else None,
        min_fee=format_cents(row.min_fee),
        min_fee_cycle=format_cents(row.min_fee_cycle),
        activated_at=row.activated_at,
        wallet_start=format_cents(row.wallet_start),
        topups_total=format_cents(row.topups_total),
        usage=str(to_spend(row.usage)) if row.usage is not None else None,
        charge=format_cents(row.charge) if row.charge is not None else None,
        wallet_end=format_cents(row.wallet_end) if row.wallet_end is not None else None,
        overdraft=format_cents(row.overdraft) if row.overdraft is not None else None,
        status=row.status,
        closed_at=row.closed_at,
        synced_at=row.synced_at,
        last_max_budget=str(to_spend(row.last_max_budget)) if row.last_max_budget is not None else None,
        last_sync_run_id=row.last_sync_run_id,
    )


@router.post("/users", response_model=AdminCreateUserResponse, status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: AdminCreateUserRequest,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    litellm: LiteLLMClient = Depends(get_litellm_client),
    settings: Settings = Depends(get_settings),
) -> AdminCreateUserResponse:
    try:
        user, invite_token, cycle = await onboard_user(
            db,
            litellm,
            settings,
            email=payload.email,
            actor=ctx.user.id,
            role=payload.role,
            min_fee=payload.min_fee,
        )
        await db.commit()
    except UserConflictError as exc:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except LiteLLMError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    return AdminCreateUserResponse(
        user=_user_out(user),
        invite_token=invite_token,
        cycle_month=cycle.month,
    )


@router.put("/users/{user_id}/min-fee", response_model=UserOut)
async def update_user_min_fee(
    user_id: str,
    payload: AdminMinFeeRequest,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> UserOut:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
    user.min_fee = to_cents(payload.min_fee) if payload.min_fee is not None else None
    await write_audit_log(
        db,
        actor=ctx.user.id,
        action="user.min_fee_update",
        target_user=user.id,
        ref_type="users",
        ref_id=user.id,
        detail={"min_fee": format_cents(user.min_fee) if user.min_fee is not None else None},
    )
    await db.commit()
    return _user_out(user)


@router.post("/users/{user_id}/reset-link", response_model=AdminResetLinkResponse)
async def create_reset_link(
    user_id: str,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> AdminResetLinkResponse:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
    raw_token, _ = await create_auth_token(
        db,
        user_id=user.id,
        purpose="reset",
        ttl_hours=settings.invite_token_ttl_hours,
    )
    await write_audit_log(
        db,
        actor=ctx.user.id,
        action="user.reset_link_create",
        target_user=user.id,
        ref_type="users",
        ref_id=user.id,
    )
    await db.commit()
    return AdminResetLinkResponse(reset_token=raw_token, expires_in_hours=settings.invite_token_ttl_hours)


@router.post("/users/{user_id}/topup", response_model=TopupOut)
async def manual_topup(
    user_id: str,
    payload: AdminTopupRequest,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    litellm: LiteLLMClient = Depends(get_litellm_client),
    cache: BalanceCache = Depends(get_balance_cache),
    worst_case_cost: Decimal = Depends(get_worst_case_cost),
) -> TopupOut:
    # Design §5 / §8 / §12: high-risk topup requires re-entering admin password
    if not verify_password(ctx.user.password_hash, payload.admin_password):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin password confirmation failed.",
        )
    try:
        topup, _ = await apply_topup(
            db,
            litellm,
            cache,
            user_id=user_id,
            order_id=payload.order_id,
            amount=payload.amount,
            actor=ctx.user.id,
            source="manual",
            worst_case_request_cost=worst_case_cost,
        )
        await db.commit()
    except LookupError as exc:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except LiteLLMError as exc:
        await db.commit()
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    return TopupOut(
        id=topup.id,
        order_id=topup.order_id,
        amount=format_cents(topup.amount),
        currency=topup.currency,
        status=topup.status,
        source=topup.source,
        cycle_month=topup.cycle_month,
        created_at=topup.created_at,
        applied_at=topup.applied_at,
    )


@router.get("/users/{user_id}/statements", response_model=list[StatementOut])
async def get_user_statements(
    user_id: str,
    _: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> list[StatementOut]:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
    stmt = (
        select(BillingCycle)
        .where(BillingCycle.user_id == user_id)
        .order_by(BillingCycle.month.desc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [_statement_out(r) for r in rows]


async def _set_manual_hold(
    user_id: str,
    hold: bool,
    ctx: AuthContext,
    db: AsyncSession,
    litellm: LiteLLMClient,
    cache: BalanceCache,
    worst_case_cost: Decimal,
) -> dict[str, Any]:
    await acquire_user_xact_lock(db, user_id)
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

    user.manual_hold = hold
    cycle = await get_open_cycle(db, user.id)
    in_service = False
    reason = "manual_hold" if hold else "no_cycle"
    if cycle is not None:
        info = await litellm.get_user_info(user.id)
        config = await get_all_config(db)
        reserve = await compute_user_safety_reserve(
            db,
            user.id,
            config=config,
            worst_case_request_cost=worst_case_cost,
        )
        decision = await sync_user_budget(
            db,
            litellm,
            user=user,
            cycle=cycle,
            current_spend=info.spend,
            safety_reserve=reserve,
            actor=ctx.user.id,
        )
        in_service = decision.in_service
        reason = decision.reason

    await write_audit_log(
        db,
        actor=ctx.user.id,
        action="user.hold" if hold else "user.unhold",
        target_user=user.id,
        ref_type="users",
        ref_id=user.id,
        detail={"manual_hold": hold, "in_service": in_service, "reason": reason},
    )
    await db.commit()
    cache.invalidate(user.id)
    return {"user_id": user.id, "manual_hold": hold, "in_service": in_service, "reason": reason}


@router.post("/users/{user_id}/hold")
async def hold_user(
    user_id: str,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    litellm: LiteLLMClient = Depends(get_litellm_client),
    cache: BalanceCache = Depends(get_balance_cache),
    worst_case_cost: Decimal = Depends(get_worst_case_cost),
) -> dict[str, Any]:
    return await _set_manual_hold(user_id, True, ctx, db, litellm, cache, worst_case_cost)


@router.post("/users/{user_id}/unhold")
async def unhold_user(
    user_id: str,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    litellm: LiteLLMClient = Depends(get_litellm_client),
    cache: BalanceCache = Depends(get_balance_cache),
    worst_case_cost: Decimal = Depends(get_worst_case_cost),
) -> dict[str, Any]:
    return await _set_manual_hold(user_id, False, ctx, db, litellm, cache, worst_case_cost)


@router.get("/config")
async def read_config(
    _: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    return await get_all_config(db)


@router.put("/config/{key}")
async def update_config(
    key: str,
    payload: AdminConfigUpdateRequest,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    try:
        row = await set_config_value(db, key=key, value=payload.value, actor=ctx.user.id)
        await db.commit()
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {"key": row.key, "value": row.value_json, "updated_at": row.updated_at}


@router.get("/alerts", response_model=list[AlertOut])
async def list_alerts(
    status_filter: str | None = None,
    _: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> list[AlertOut]:
    stmt = select(Alert).order_by(Alert.created_at.desc())
    if status_filter:
        stmt = stmt.where(Alert.status == status_filter)
    rows = (await db.execute(stmt)).scalars().all()
    return [
        AlertOut(
            id=r.id,
            type=r.type,
            user_id=r.user_id,
            dedupe_key=r.dedupe_key,
            detail=r.detail_json or {},
            status=r.status,
            created_at=r.created_at,
            resolved_at=r.resolved_at,
            resolved_by=r.resolved_by,
        )
        for r in rows
    ]


@router.post("/alerts/{alert_id}/resolve", response_model=AlertOut)
async def resolve_alert(
    alert_id: str,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> AlertOut:
    row = await db.get(Alert, alert_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Alert not found.")
    row.status = "resolved"
    row.resolved_at = datetime.now(UTC)
    row.resolved_by = ctx.user.id
    await write_audit_log(
        db,
        actor=ctx.user.id,
        action="alert.resolve",
        target_user=row.user_id,
        ref_type="alerts",
        ref_id=row.id,
        detail={"type": row.type, "dedupe_key": row.dedupe_key},
    )
    await db.commit()
    return AlertOut(
        id=row.id,
        type=row.type,
        user_id=row.user_id,
        dedupe_key=row.dedupe_key,
        detail=row.detail_json or {},
        status=row.status,
        created_at=row.created_at,
        resolved_at=row.resolved_at,
        resolved_by=row.resolved_by,
    )
