from dataclasses import dataclass
from decimal import Decimal

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_db
from app.litellm_client import LiteLLMClient
from app.models import ApiToken, Session as DbSession, User
from app.money import ZERO
from app.security import LoginRateLimiter, compute_csrf_token, constant_time_equal
from app.services.auth_service import resolve_api_token, resolve_session
from app.services.balance_cache import BalanceCache

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass
class AuthContext:
    user: User
    auth_type: str  # "session" | "api_token"
    session_row: DbSession | None = None
    api_token_row: ApiToken | None = None


def get_litellm_client(request: Request) -> LiteLLMClient:
    return request.app.state.litellm


def get_balance_cache(request: Request) -> BalanceCache:
    return request.app.state.balance_cache


def get_rate_limiter(request: Request) -> LoginRateLimiter:
    return request.app.state.rate_limiter


def get_worst_case_cost(request: Request) -> Decimal:
    return getattr(request.app.state, "worst_case_request_cost", ZERO)


def get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


async def _authenticate_cookie_session(
    request: Request,
    db: AsyncSession,
    settings: Settings,
    *,
    enforce_csrf: bool = True,
) -> AuthContext | None:
    raw_session_id = request.cookies.get(settings.cookie_name)
    if not raw_session_id:
        return None
    resolved = await resolve_session(db, raw_session_id=raw_session_id, settings=settings)
    if resolved is None:
        return None
    db_session, user = resolved

    if enforce_csrf and request.method not in _SAFE_METHODS:
        expected = compute_csrf_token(db_session.id_hash, settings.app_secret_key)
        provided = request.headers.get(settings.csrf_header_name, "")
        if not provided or not constant_time_equal(expected, provided):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid or missing CSRF token.",
            )

    return AuthContext(user=user, auth_type="session", session_row=db_session)


async def require_session(
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> AuthContext:
    """Require Cookie session authentication (rejects API tokens per design §4.7/§5)."""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer aim_"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="API tokens are not allowed for this endpoint.",
        )
    ctx = await _authenticate_cookie_session(request, db, settings, enforce_csrf=True)
    if ctx is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")
    return ctx


async def require_session_or_read_token(
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> AuthContext:
    """Allow Cookie session OR read-only API token (`aim_...`)."""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        raw_token = auth_header[7:].strip()
        resolved = await resolve_api_token(db, raw_token=raw_token, ip=get_client_ip(request))
        if resolved is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API token.")
        token_row, user = resolved
        if request.method not in _SAFE_METHODS or "read" not in (token_row.scopes or []):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="API token only permits read-only access.",
            )
        return AuthContext(user=user, auth_type="api_token", api_token_row=token_row)

    ctx = await _authenticate_cookie_session(request, db, settings, enforce_csrf=True)
    if ctx is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")
    return ctx


async def require_admin(
    ctx: AuthContext = Depends(require_session),
) -> AuthContext:
    """Require authenticated admin session (never accepts API tokens)."""
    if ctx.user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin privilege required.")
    return ctx
