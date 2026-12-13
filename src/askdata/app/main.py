"""服务入口：uv run uvicorn askdata.app.main:app"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI

from askdata.app.db import Pools
from askdata.app.health import router as health_router
from askdata.app.logconfig import configure_logging
from askdata.app.settings import Settings

log = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    settings = Settings()  # 必填项缺失时 pydantic 抛校验错误，启动即失败
    pools = Pools.create(settings)
    await pools.open()
    app.state.settings = settings
    app.state.pools = pools
    log.info("service_started", dw_statement_timeout_ms=settings.dw_statement_timeout_ms)
    try:
        yield
    finally:
        await pools.close()
        log.info("service_stopped")


def create_app() -> FastAPI:
    app = FastAPI(title="AskData", lifespan=lifespan)
    app.include_router(health_router)
    return app


app = create_app()
