import os
from collections.abc import AsyncIterator
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import Settings
from app.db import get_db
from app.litellm_client import LiteLLMClient
from app.main import create_app
from app.models import User
from app.security import hash_password

TEST_DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql+asyncpg://aimeter:aimeter@127.0.0.1:5432/aimeter",
)
LITELLM_BASE_URL = "http://litellm.test"

_TABLES_TO_TRUNCATE = (
    "notifications",
    "billing_cycles",
    "alerts",
    "user_keys",
    "audit_log",
    "monthly_usage",
    "topups",
    "api_tokens",
    "auth_tokens",
    "sessions",
    "system_config",
    "users",
)


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        app_secret_key="test-secret-key-for-pytest-only",
        database_url=TEST_DATABASE_URL,
        litellm_base_url=LITELLM_BASE_URL,
        litellm_master_key="sk-test-master",
        cookie_secure=False,
        balance_cache_ttl_seconds=20.0,
        enable_in_process_workers=False,
    )


@pytest_asyncio.fixture
async def db_session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(TEST_DATABASE_URL, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        # Ensure no test data remains in postgres-aimeter after tests
        async with engine.begin() as conn:
            await conn.execute(text(f"TRUNCATE TABLE {', '.join(_TABLES_TO_TRUNCATE)} RESTART IDENTITY CASCADE"))
        await engine.dispose()


@pytest_asyncio.fixture
async def db(db_session_factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with db_session_factory() as session:
        await session.execute(text(f"TRUNCATE TABLE {', '.join(_TABLES_TO_TRUNCATE)} RESTART IDENTITY CASCADE"))
        await session.commit()
    async with db_session_factory() as session:
        yield session


@pytest_asyncio.fixture
async def litellm_client() -> AsyncIterator[LiteLLMClient]:
    client = LiteLLMClient(
        base_url=LITELLM_BASE_URL,
        master_key="sk-test-master",
        timeout_seconds=5.0,
        max_retries=0,
    )
    try:
        yield client
    finally:
        await client.aclose()


@pytest_asyncio.fixture
async def app_client(
    test_settings: Settings,
    db_session_factory: async_sessionmaker[AsyncSession],
    litellm_client: LiteLLMClient,
) -> AsyncIterator[AsyncClient]:
    async with db_session_factory() as session:
        await session.execute(text(f"TRUNCATE TABLE {', '.join(_TABLES_TO_TRUNCATE)} RESTART IDENTITY CASCADE"))
        await session.commit()

    app = create_app(settings=test_settings, litellm_client=litellm_client)

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        async with db_session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db

    async with app.router.lifespan_context(app):
        app.state.worst_case_request_cost = Decimal("1.52")
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client


async def seed_admin(db_session_factory: async_sessionmaker[AsyncSession]) -> tuple[str, str, str]:
    email = "admin@aimeter.test"
    password = "AdminStrongPassword123!"
    async with db_session_factory() as session:
        admin = User(
            id="admin-user-1",
            email=email,
            password_hash=hash_password(password),
            role="admin",
            status="active",
        )
        session.add(admin)
        await session.commit()
        return admin.id, email, password
