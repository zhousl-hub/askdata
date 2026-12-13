"""两个数据库连接池。

数仓池用只读账号，连接上设 statement_timeout；业务库池用 askdata_app。
两个账号互相连不上对方的库，由数据库权限保证，不靠这里的代码约束。
启动时必须连通，连不上直接启动失败，不降级运行。
"""

from dataclasses import dataclass

from psycopg_pool import AsyncConnectionPool

from askdata.app.settings import Settings

_OPEN_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class Pools:
    dw: AsyncConnectionPool
    app: AsyncConnectionPool

    @classmethod
    def create(cls, settings: Settings) -> "Pools":
        return cls(
            dw=AsyncConnectionPool(
                settings.dw_dsn.get_secret_value(),
                name="dw",
                min_size=1,
                max_size=5,
                open=False,
                kwargs={"options": f"-c statement_timeout={settings.dw_statement_timeout_ms}"},
            ),
            app=AsyncConnectionPool(
                settings.app_dsn.get_secret_value(),
                name="app",
                min_size=1,
                max_size=5,
                open=False,
            ),
        )

    async def open(self) -> None:
        # wait=True 在连不上时抛 PoolTimeout，使服务启动失败
        await self.dw.open(wait=True, timeout=_OPEN_TIMEOUT_SECONDS)
        await self.app.open(wait=True, timeout=_OPEN_TIMEOUT_SECONDS)

    async def close(self) -> None:
        await self.dw.close()
        await self.app.close()
