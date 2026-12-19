import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config import Settings, get_settings
from app.db import dispose_engine, get_session_factory
from app.litellm_client import LiteLLMClient
from app.money import ZERO
from app.routers import admin, auth, health, me
from app.security import LoginRateLimiter
from app.services.balance_cache import BalanceCache
from app.tasks import run_reconcile_task, run_safety_reserve_refresh_task

logger = logging.getLogger(__name__)


async def _worker_loop(app: FastAPI, settings: Settings) -> None:
    while True:
        try:
            async with get_session_factory()() as session:
                await run_reconcile_task(
                    session,
                    app.state.litellm,
                    app.state.balance_cache,
                    worst_case_request_cost=app.state.worst_case_request_cost,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Background reconcile task failed")
        await asyncio.sleep(settings.reconcile_interval_seconds)


def create_app(
    *,
    settings: Settings | None = None,
    litellm_client: LiteLLMClient | None = None,
) -> FastAPI:
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owns_litellm = litellm_client is None
        app.state.litellm = litellm_client or LiteLLMClient(
            base_url=cfg.litellm_base_url,
            master_key=cfg.litellm_master_key,
            timeout_seconds=cfg.litellm_timeout_seconds,
            max_retries=cfg.litellm_max_retries,
        )
        app.state.balance_cache = BalanceCache(ttl_seconds=cfg.balance_cache_ttl_seconds)
        app.state.rate_limiter = LoginRateLimiter()
        app.state.worst_case_request_cost = ZERO

        if cfg.litellm_master_key and owns_litellm:
            try:
                app.state.worst_case_request_cost = await run_safety_reserve_refresh_task(
                    app.state.litellm
                )
            except Exception:
                logger.warning("Could not refresh worst-case request cost on startup", exc_info=True)

        worker_task: asyncio.Task[None] | None = None
        if cfg.enable_in_process_workers:
            worker_task = asyncio.create_task(_worker_loop(app, cfg))

        try:
            yield
        finally:
            if worker_task is not None:
                worker_task.cancel()
                try:
                    await worker_task
                except asyncio.CancelledError:
                    pass
            if owns_litellm:
                await app.state.litellm.aclose()
            await dispose_engine()

    app = FastAPI(title=cfg.app_name, version="0.1.0", lifespan=lifespan)
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(me.router)
    app.include_router(admin.router)
    return app


app = create_app()
