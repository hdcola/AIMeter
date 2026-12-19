import hashlib
from collections.abc import AsyncIterator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings


class Base(DeclarativeBase):
    pass


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        settings = get_settings()
        _engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(get_engine(), expire_on_commit=False)
    return _session_factory


async def get_db() -> AsyncIterator[AsyncSession]:
    factory = get_session_factory()
    async with factory() as session:
        yield session


async def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None


def advisory_lock_key(namespace: str, identifier: str = "") -> int:
    """Derive a deterministic signed 64-bit integer for PostgreSQL advisory locks."""
    digest = hashlib.blake2b(f"{namespace}:{identifier}".encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


async def acquire_user_xact_lock(session: AsyncSession, user_id: str) -> None:
    """Serialize per-user billing/LiteLLM updates inside the current transaction."""
    key = advisory_lock_key("user", user_id)
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


async def try_acquire_task_lock(session: AsyncSession, task_name: str) -> bool:
    """Try acquiring a session-level PostgreSQL advisory lock for background tasks."""
    key = advisory_lock_key("task", task_name)
    result = await session.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
    return bool(result.scalar())


async def release_task_lock(session: AsyncSession, task_name: str) -> None:
    key = advisory_lock_key("task", task_name)
    await session.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
