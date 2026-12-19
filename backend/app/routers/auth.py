from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_db
from app.deps import AuthContext, get_client_ip, get_rate_limiter, require_session
from app.money import format_cents
from app.schemas import LoginRequest, LoginResponse, PasswordSetRequest, UserOut
from app.security import LoginRateLimiter, compute_csrf_token
from app.services.auth_service import (
    AuthError,
    consume_auth_token_and_set_password,
    login_with_password,
    revoke_all_user_sessions,
    revoke_session,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _user_out(user) -> UserOut:
    return UserOut(
        id=user.id,
        email=user.email,
        role=user.role,
        status=user.status,
        manual_hold=user.manual_hold,
        min_fee=format_cents(user.min_fee) if user.min_fee is not None else None,
        created_at=user.created_at,
    )


@router.post("/login", response_model=LoginResponse)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    rate_limiter: LoginRateLimiter = Depends(get_rate_limiter),
) -> LoginResponse:
    try:
        user, raw_session_id, db_session = await login_with_password(
            db,
            email=payload.email,
            password=payload.password,
            ip=get_client_ip(request),
            user_agent=request.headers.get("User-Agent"),
            settings=settings,
            rate_limiter=rate_limiter,
        )
        await db.commit()
    except AuthError as exc:
        await db.commit()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    csrf_token = compute_csrf_token(db_session.id_hash, settings.app_secret_key)
    response.set_cookie(
        key=settings.cookie_name,
        value=raw_session_id,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        max_age=settings.session_absolute_days * 86400,
    )
    response.set_cookie(
        key=settings.csrf_cookie_name,
        value=csrf_token,
        httponly=False,
        secure=settings.cookie_secure,
        samesite="lax",
        max_age=settings.session_absolute_days * 86400,
    )
    return LoginResponse(user=_user_out(user), csrf_token=csrf_token)


@router.post("/logout")
async def logout(
    response: Response,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    if ctx.session_row is not None:
        await revoke_session(db, id_hash=ctx.session_row.id_hash)
        await db.commit()
    response.delete_cookie(settings.cookie_name)
    response.delete_cookie(settings.csrf_cookie_name)
    return {"status": "ok"}


@router.post("/logout-all")
async def logout_all(
    response: Response,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, int | str]:
    count = await revoke_all_user_sessions(db, user_id=ctx.user.id)
    await db.commit()
    response.delete_cookie(settings.cookie_name)
    response.delete_cookie(settings.csrf_cookie_name)
    return {"status": "ok", "revoked_count": count}


@router.post("/password/set")
async def set_password(
    payload: PasswordSetRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    try:
        await consume_auth_token_and_set_password(
            db,
            raw_token=payload.token,
            new_password=payload.password,
        )
        await db.commit()
    except AuthError as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {"status": "ok"}
