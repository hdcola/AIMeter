from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_db
from app.deps import (
    AuthContext,
    get_balance_cache,
    get_litellm_client,
    get_worst_case_cost,
    require_session,
    require_session_or_read_token,
)
from app.litellm_client import LiteLLMClient
from app.models import ApiToken, BillingCycle, Notification, Session as DbSession, Topup
from app.money import format_cents, to_spend
from app.schemas import (
    ApiTokenOut,
    CreateApiTokenRequest,
    CreateApiTokenResponse,
    CreateKeyRequest,
    CreateKeyResponse,
    NotificationOut,
    PasswordChangeRequest,
    SessionOut,
    StatementOut,
    TopupOut,
    UserKeyOut,
    UserOut,
)
from app.services.audit import write_audit_log
from app.services.auth_service import AuthError, change_password, create_api_token, revoke_session
from app.services.balance_cache import BalanceCache
from app.services.billing import build_balance_snapshot
from app.services.key_service import (
    KeyOperationError,
    create_user_key,
    delete_user_key,
    list_user_keys,
    rotate_user_key,
)
from app.services.usage_service import get_daily_usage, get_monthly_usage

router = APIRouter(prefix="/api/me", tags=["me"])


def _key_out(row) -> UserKeyOut:
    return UserKeyOut(
        id=row.id,
        key_alias=row.key_alias,
        key_last4=row.key_last4,
        max_parallel_requests=row.max_parallel_requests,
        created_at=row.created_at,
        revoked_at=row.revoked_at,
    )


def _token_out(row: ApiToken) -> ApiTokenOut:
    return ApiTokenOut(
        id=row.id,
        name=row.name,
        prefix=row.prefix,
        scopes=list(row.scopes or []),
        expires_at=row.expires_at,
        last_used_at=row.last_used_at,
        last_used_ip=row.last_used_ip,
        created_at=row.created_at,
        revoked_at=row.revoked_at,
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


@router.get("", response_model=UserOut)
async def get_me(ctx: AuthContext = Depends(require_session_or_read_token)) -> UserOut:
    u = ctx.user
    return UserOut(
        id=u.id,
        email=u.email,
        role=u.role,
        status=u.status,
        manual_hold=u.manual_hold,
        min_fee=format_cents(u.min_fee) if u.min_fee is not None else None,
        created_at=u.created_at,
    )


@router.post("/password")
async def update_password(
    payload: PasswordChangeRequest,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    assert ctx.session_row is not None
    try:
        await change_password(
            db,
            user=ctx.user,
            current_password=payload.current_password,
            new_password=payload.new_password,
            current_session_id_hash=ctx.session_row.id_hash,
        )
        await db.commit()
    except AuthError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {"status": "ok"}


@router.get("/balance")
async def get_balance(
    ctx: AuthContext = Depends(require_session_or_read_token),
    db: AsyncSession = Depends(get_db),
    litellm: LiteLLMClient = Depends(get_litellm_client),
    cache: BalanceCache = Depends(get_balance_cache),
    worst_case_cost: Decimal = Depends(get_worst_case_cost),
) -> dict[str, Any]:
    cached = cache.get(ctx.user.id)
    if cached is not None:
        return cached
    snapshot = await build_balance_snapshot(
        db,
        litellm,
        ctx.user,
        worst_case_request_cost=worst_case_cost,
    )
    cache.set(ctx.user.id, snapshot)
    return snapshot


@router.get("/usage/monthly")
async def usage_monthly(
    from_month: str | None = Query(default=None, alias="from"),
    to_month: str | None = Query(default=None, alias="to"),
    ctx: AuthContext = Depends(require_session_or_read_token),
    db: AsyncSession = Depends(get_db),
    litellm: LiteLLMClient = Depends(get_litellm_client),
) -> dict[str, Any]:
    items = await get_monthly_usage(
        db,
        litellm,
        user_id=ctx.user.id,
        from_month=from_month,
        to_month=to_month,
    )
    await db.commit()
    return {"items": items, "reference_only": True}


@router.get("/usage/daily")
async def usage_daily(
    month: str = Query(..., pattern=r"^\d{4}-\d{2}$"),
    ctx: AuthContext = Depends(require_session_or_read_token),
    db: AsyncSession = Depends(get_db),
    litellm: LiteLLMClient = Depends(get_litellm_client),
) -> dict[str, Any]:
    result = await get_daily_usage(db, litellm, user_id=ctx.user.id, month=month)
    await db.commit()
    return result


@router.get("/keys", response_model=list[UserKeyOut])
async def get_keys(
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
) -> list[UserKeyOut]:
    rows = await list_user_keys(db, ctx.user.id)
    return [_key_out(r) for r in rows]


@router.post("/keys", response_model=CreateKeyResponse, status_code=status.HTTP_201_CREATED)
async def create_key(
    payload: CreateKeyRequest,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
    litellm: LiteLLMClient = Depends(get_litellm_client),
    cache: BalanceCache = Depends(get_balance_cache),
    worst_case_cost: Decimal = Depends(get_worst_case_cost),
) -> CreateKeyResponse:
    try:
        plaintext, row, reserve = await create_user_key(
            db,
            litellm,
            cache,
            user=ctx.user,
            key_alias=payload.key_alias,
            max_parallel_requests=payload.max_parallel_requests,
            worst_case_request_cost=worst_case_cost,
        )
        await db.commit()
    except KeyOperationError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return CreateKeyResponse(key=plaintext, item=_key_out(row), safety_reserve=format_cents(reserve))


@router.post("/keys/{key_id}/rotate", response_model=CreateKeyResponse)
async def rotate_key(
    key_id: str,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
    litellm: LiteLLMClient = Depends(get_litellm_client),
    cache: BalanceCache = Depends(get_balance_cache),
    worst_case_cost: Decimal = Depends(get_worst_case_cost),
) -> CreateKeyResponse:
    try:
        plaintext, row, reserve = await rotate_user_key(
            db,
            litellm,
            cache,
            user=ctx.user,
            key_id=key_id,
            worst_case_request_cost=worst_case_cost,
        )
        await db.commit()
    except KeyOperationError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return CreateKeyResponse(key=plaintext, item=_key_out(row), safety_reserve=format_cents(reserve))


@router.delete("/keys/{key_id}")
async def delete_key(
    key_id: str,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
    litellm: LiteLLMClient = Depends(get_litellm_client),
    cache: BalanceCache = Depends(get_balance_cache),
    worst_case_cost: Decimal = Depends(get_worst_case_cost),
) -> dict[str, str]:
    try:
        await delete_user_key(
            db,
            litellm,
            cache,
            user=ctx.user,
            key_id=key_id,
            worst_case_request_cost=worst_case_cost,
        )
        await db.commit()
    except KeyOperationError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {"status": "deleted"}


@router.get("/sessions", response_model=list[SessionOut])
async def list_sessions(
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
) -> list[SessionOut]:
    assert ctx.session_row is not None
    stmt = (
        select(DbSession)
        .where(
            DbSession.user_id == ctx.user.id,
            DbSession.revoked_at.is_(None),
            DbSession.expires_at > datetime.now(UTC),
        )
        .order_by(DbSession.last_seen_at.desc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [
        SessionOut(
            id=r.id_hash,
            created_at=r.created_at,
            last_seen_at=r.last_seen_at,
            expires_at=r.expires_at,
            ip=r.ip,
            user_agent=r.user_agent,
            is_current=(r.id_hash == ctx.session_row.id_hash),
        )
        for r in rows
    ]


@router.delete("/sessions/{session_id}")
async def delete_session(
    session_id: str,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    row = await db.get(DbSession, session_id)
    if row is None or row.user_id != ctx.user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    await revoke_session(db, id_hash=row.id_hash)
    await db.commit()
    return {"status": "revoked"}


@router.get("/topups", response_model=list[TopupOut])
async def get_topups(
    ctx: AuthContext = Depends(require_session_or_read_token),
    db: AsyncSession = Depends(get_db),
) -> list[TopupOut]:
    stmt = (
        select(Topup)
        .where(Topup.user_id == ctx.user.id)
        .order_by(Topup.created_at.desc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [
        TopupOut(
            id=r.id,
            order_id=r.order_id,
            amount=format_cents(r.amount),
            currency=r.currency,
            status=r.status,
            source=r.source,
            cycle_month=r.cycle_month,
            created_at=r.created_at,
            applied_at=r.applied_at,
        )
        for r in rows
    ]


@router.get("/statements", response_model=list[StatementOut])
async def get_statements(
    ctx: AuthContext = Depends(require_session_or_read_token),
    db: AsyncSession = Depends(get_db),
) -> list[StatementOut]:
    stmt = (
        select(BillingCycle)
        .where(BillingCycle.user_id == ctx.user.id)
        .order_by(BillingCycle.month.desc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [_statement_out(r) for r in rows]


@router.get("/notifications", response_model=list[NotificationOut])
async def get_notifications(
    ctx: AuthContext = Depends(require_session_or_read_token),
    db: AsyncSession = Depends(get_db),
) -> list[NotificationOut]:
    stmt = (
        select(Notification)
        .where(Notification.user_id == ctx.user.id)
        .order_by(Notification.created_at.desc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [
        NotificationOut(
            id=r.id,
            type=r.type,
            channel=r.channel,
            cycle_month=r.cycle_month,
            variant=r.variant,
            payload=r.payload_json or {},
            created_at=r.created_at,
            read_at=r.read_at,
        )
        for r in rows
    ]


@router.post("/tokens", response_model=CreateApiTokenResponse, status_code=status.HTTP_201_CREATED)
async def create_token(
    payload: CreateApiTokenRequest,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> CreateApiTokenResponse:
    try:
        plaintext, row = await create_api_token(
            db,
            user=ctx.user,
            name=payload.name,
            password=payload.password,
            expires_in_days=payload.expires_in_days,
            settings=settings,
        )
        await db.commit()
    except AuthError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return CreateApiTokenResponse(token=plaintext, item=_token_out(row))


@router.get("/tokens", response_model=list[ApiTokenOut])
async def list_tokens(
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
) -> list[ApiTokenOut]:
    stmt = (
        select(ApiToken)
        .where(ApiToken.user_id == ctx.user.id)
        .order_by(ApiToken.created_at.desc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [_token_out(r) for r in rows]


@router.delete("/tokens/{token_id}")
async def revoke_token(
    token_id: str,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    row = await db.get(ApiToken, token_id)
    if row is None or row.user_id != ctx.user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API token not found.")
    if row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)
        await write_audit_log(
            db,
            actor=ctx.user.id,
            action="api_token.revoke",
            target_user=ctx.user.id,
            ref_type="api_tokens",
            ref_id=row.id,
        )
        await db.commit()
    return {"status": "revoked"}
