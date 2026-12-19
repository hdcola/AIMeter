from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import ApiToken, AuthToken, Session as DbSession, User
from app.security import (
    LoginRateLimiter,
    generate_api_token,
    generate_random_token,
    hash_password,
    hash_token,
    verify_password,
)
from app.services.audit import write_audit_log


class AuthError(Exception):
    def __init__(self, message: str, status_code: int = 401) -> None:
        super().__init__(message)
        self.status_code = status_code


async def create_session(
    session: AsyncSession,
    *,
    user: User,
    settings: Settings,
    ip: str | None = None,
    user_agent: str | None = None,
) -> tuple[str, DbSession]:
    """Return (raw_session_id, db_session_row)."""
    now = datetime.now(UTC)
    raw_id = generate_random_token(32)
    id_hash = hash_token(raw_id)
    row = DbSession(
        id_hash=id_hash,
        user_id=user.id,
        created_at=now,
        last_seen_at=now,
        expires_at=now + timedelta(days=settings.session_absolute_days),
        ip=ip,
        user_agent=user_agent,
    )
    session.add(row)
    await session.flush()
    return raw_id, row


async def resolve_session(
    session: AsyncSession,
    *,
    raw_session_id: str,
    settings: Settings,
) -> tuple[DbSession, User] | None:
    if not raw_session_id:
        return None
    id_hash = hash_token(raw_session_id)
    row = await session.get(DbSession, id_hash)
    if row is None or row.revoked_at is not None:
        return None
    now = datetime.now(UTC)
    if row.expires_at <= now:
        return None
    if row.last_seen_at + timedelta(hours=settings.session_idle_hours) <= now:
        row.revoked_at = now
        await session.flush()
        return None
    user = await session.get(User, row.user_id)
    if user is None or user.status == "disabled":
        return None
    row.last_seen_at = now
    await session.flush()
    return row, user


async def revoke_session(session: AsyncSession, *, id_hash: str) -> bool:
    row = await session.get(DbSession, id_hash)
    if row is None or row.revoked_at is not None:
        return False
    row.revoked_at = datetime.now(UTC)
    await session.flush()
    return True


async def revoke_all_user_sessions(
    session: AsyncSession,
    *,
    user_id: str,
    except_id_hash: str | None = None,
) -> int:
    stmt = (
        update(DbSession)
        .where(DbSession.user_id == user_id, DbSession.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )
    if except_id_hash:
        stmt = stmt.where(DbSession.id_hash != except_id_hash)
    result = await session.execute(stmt)
    return int(result.rowcount or 0)


async def revoke_all_user_api_tokens(session: AsyncSession, *, user_id: str) -> int:
    stmt = (
        update(ApiToken)
        .where(ApiToken.user_id == user_id, ApiToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )
    result = await session.execute(stmt)
    return int(result.rowcount or 0)


async def login_with_password(
    session: AsyncSession,
    *,
    email: str,
    password: str,
    ip: str,
    user_agent: str | None,
    settings: Settings,
    rate_limiter: LoginRateLimiter,
) -> tuple[User, str, DbSession]:
    normalized_email = email.strip().lower()
    retry_after = rate_limiter.check_allowed(ip, normalized_email)
    if retry_after > 0:
        raise AuthError(f"Too many failed login attempts. Retry in {retry_after}s.", status_code=429)

    user = (
        await session.execute(select(User).where(User.email == normalized_email))
    ).scalar_one_or_none()

    if user is None or user.status != "active" or not verify_password(user.password_hash, password):
        rate_limiter.record_failure(ip, normalized_email)
        if user is not None:
            user.failed_logins += 1
            await session.flush()
        # Unified error message (design §4.7)
        raise AuthError("邮箱或密码错误", status_code=401)

    rate_limiter.reset(ip, normalized_email)
    user.failed_logins = 0
    user.locked_until = None
    raw_session_id, db_session = await create_session(
        session,
        user=user,
        settings=settings,
        ip=ip,
        user_agent=user_agent,
    )
    await write_audit_log(
        session,
        actor=user.id,
        action="auth.login",
        target_user=user.id,
        ref_type="sessions",
        ref_id=db_session.id_hash,
        detail={"ip": ip},
    )
    return user, raw_session_id, db_session


async def create_auth_token(
    session: AsyncSession,
    *,
    user_id: str,
    purpose: str,
    ttl_hours: int = 24,
) -> tuple[str, AuthToken]:
    raw_token = generate_random_token(32)
    row = AuthToken(
        token_hash=hash_token(raw_token),
        user_id=user_id,
        purpose=purpose,
        expires_at=datetime.now(UTC) + timedelta(hours=ttl_hours),
    )
    session.add(row)
    await session.flush()
    return raw_token, row


async def consume_auth_token_and_set_password(
    session: AsyncSession,
    *,
    raw_token: str,
    new_password: str,
) -> User:
    token_hash = hash_token(raw_token)
    token = await session.get(AuthToken, token_hash)
    now = datetime.now(UTC)
    if token is None or token.used_at is not None or token.expires_at <= now:
        raise AuthError("Invalid or expired token.", status_code=400)

    user = await session.get(User, token.user_id)
    if user is None or user.status == "disabled":
        raise AuthError("User not available.", status_code=400)

    try:
        pw_hash = hash_password(new_password)
    except ValueError as exc:
        raise AuthError(str(exc), status_code=400) from exc

    user.password_hash = pw_hash
    user.status = "active"
    user.failed_logins = 0
    user.locked_until = None
    token.used_at = now

    if token.purpose == "reset":
        await revoke_all_user_sessions(session, user_id=user.id)
        await revoke_all_user_api_tokens(session, user_id=user.id)

    await write_audit_log(
        session,
        actor=user.id,
        action=f"auth.password_set.{token.purpose}",
        target_user=user.id,
        ref_type="auth_tokens",
        ref_id=token.token_hash,
    )
    await session.flush()
    return user


async def change_password(
    session: AsyncSession,
    *,
    user: User,
    current_password: str,
    new_password: str,
    current_session_id_hash: str,
) -> None:
    if not verify_password(user.password_hash, current_password):
        raise AuthError("Current password is incorrect.", status_code=400)
    try:
        user.password_hash = hash_password(new_password)
    except ValueError as exc:
        raise AuthError(str(exc), status_code=400) from exc

    await revoke_all_user_sessions(session, user_id=user.id, except_id_hash=current_session_id_hash)
    await write_audit_log(
        session,
        actor=user.id,
        action="auth.password_change",
        target_user=user.id,
    )
    await session.flush()


async def create_api_token(
    session: AsyncSession,
    *,
    user: User,
    name: str,
    password: str,
    expires_in_days: int,
    settings: Settings,
) -> tuple[str, ApiToken]:
    if not verify_password(user.password_hash, password):
        raise AuthError("Password verification failed.", status_code=403)
    if expires_in_days < 1 or expires_in_days > settings.api_token_max_days:
        raise AuthError(
            f"expires_in_days must be between 1 and {settings.api_token_max_days}.",
            status_code=400,
        )

    now = datetime.now(UTC)
    active_count = int(
        (
            await session.execute(
                select(func.count(ApiToken.id)).where(
                    ApiToken.user_id == user.id,
                    ApiToken.revoked_at.is_(None),
                    ApiToken.expires_at > now,
                )
            )
        ).scalar()
        or 0
    )
    if active_count >= settings.api_token_max_active_per_user:
        raise AuthError(
            f"Maximum of {settings.api_token_max_active_per_user} active API tokens reached.",
            status_code=400,
        )

    plaintext, token_hash, prefix = generate_api_token()
    row = ApiToken(
        id=str(uuid4()),
        user_id=user.id,
        name=name.strip(),
        token_hash=token_hash,
        prefix=prefix,
        scopes=["read"],
        expires_at=now + timedelta(days=expires_in_days),
    )
    session.add(row)
    await write_audit_log(
        session,
        actor=user.id,
        action="api_token.create",
        target_user=user.id,
        ref_type="api_tokens",
        ref_id=row.id,
        detail={"name": row.name, "prefix": row.prefix},
    )
    await session.flush()
    return plaintext, row


async def resolve_api_token(
    session: AsyncSession,
    *,
    raw_token: str,
    ip: str | None = None,
) -> tuple[ApiToken, User] | None:
    if not raw_token.startswith("aim_"):
        return None
    token_hash = hash_token(raw_token)
    row = (
        await session.execute(select(ApiToken).where(ApiToken.token_hash == token_hash))
    ).scalar_one_or_none()
    if row is None or row.revoked_at is not None:
        return None
    now = datetime.now(UTC)
    if row.expires_at <= now:
        return None
    user = await session.get(User, row.user_id)
    if user is None or user.status == "disabled":
        return None
    row.last_used_at = now
    row.last_used_ip = ip
    await session.flush()
    return row, user
