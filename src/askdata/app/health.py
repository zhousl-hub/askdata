"""健康检查。

- /livez  进程存活。不依赖任何外部组件，供进程守护判断是否需要重启
- /readyz 依赖就绪。实际连通两个数据库，供流量入口判断是否可以接请求

接口只回报是否就绪与耗时，不回报数据库账号、超时等配置，避免信息外泄。
"""

import time
from typing import TYPE_CHECKING, Literal

import structlog
from fastapi import APIRouter, Request, Response, status
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from askdata.app.timing import node

if TYPE_CHECKING:
    from askdata.app.db import Pools

log = structlog.get_logger(__name__)
router = APIRouter(tags=["health"])


class CheckResult(BaseModel):
    ok: bool
    latency_ms: float | None = None
    # 失败时给固定错误码，不外发异常内容
    code: str | None = None


class ReadyResponse(BaseModel):
    status: Literal["ok", "unavailable"]
    checks: dict[str, CheckResult]


class LiveResponse(BaseModel):
    status: Literal["ok"]


async def _check(pool: AsyncConnectionPool, error_code: str) -> CheckResult:
    started = time.perf_counter()
    try:
        with node(f"ready_{pool.name}"):
            async with pool.connection(timeout=3) as conn:
                await conn.execute("select 1")
    except Exception:
        # 堆栈进服务端日志；对外只给固定错误码
        log.exception("ready_check_failed", pool=pool.name)
        return CheckResult(ok=False, code=error_code)
    return CheckResult(ok=True, latency_ms=round((time.perf_counter() - started) * 1000, 1))


@router.get("/livez")
async def livez() -> LiveResponse:
    return LiveResponse(status="ok")


@router.get("/readyz")
async def readyz(request: Request, response: Response) -> ReadyResponse:
    pools: Pools = request.app.state.pools
    checks = {
        "app_db": await _check(pools.app, "app_db_unavailable"),
        "dw_db": await _check(pools.dw, "dw_db_unavailable"),
    }
    healthy = all(c.ok for c in checks.values())
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadyResponse(status="ok" if healthy else "unavailable", checks=checks)
