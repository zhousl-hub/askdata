"""创建 LangGraph checkpointer 的表。幂等，可重复执行。

用法：uv run --env-file .env python jobs/setup_checkpointer.py
"""

import asyncio

from askdata.app.settings import Settings
from askdata.graph.checkpoint import open_checkpointer


async def main() -> None:
    settings = Settings()
    async with open_checkpointer(settings.app_dsn.get_secret_value()) as saver:
        await saver.setup()
    print("checkpointer 表已就绪")


if __name__ == "__main__":
    asyncio.run(main())
