"""Postgres checkpointer：澄清中断点的持久化。

checkpointer 自己的表由 `setup()` 创建（`jobs/setup_checkpointer.py`），不在 Alembic 里。
状态里的数据类与 pydantic 模型只允许项目自己的类型反序列化，避免 checkpoint 被改写后
还原出任意对象。
"""

import dataclasses
import enum
import importlib
import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from pydantic import BaseModel

# 进入状态的类型所在的模块
_STATE_MODULES = (
    "askdata.answer.checks",
    "askdata.answer.compose",
    "askdata.answer.evidence",
    "askdata.compile.execute",
    "askdata.compile.models",
    "askdata.compile.post",
    "askdata.graph.state",
    "askdata.graph.steps",
    "askdata.intent.models",
    "askdata.intent.validate",
    "askdata.mapping.candidates",
    "askdata.parsing.clarify",
    "askdata.parsing.prompt",
    "askdata.parsing.schema",
)


def _allowed() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for name in _STATE_MODULES:
        module = importlib.import_module(name)
        for cls_name, cls in inspect.getmembers(module, inspect.isclass):
            if cls.__module__ != name:
                continue
            if dataclasses.is_dataclass(cls) or issubclass(cls, BaseModel | enum.Enum):
                out.append((name, cls_name))
    return out


def make_serde() -> JsonPlusSerializer:
    return JsonPlusSerializer(allowed_msgpack_modules=_allowed())


@asynccontextmanager
async def open_checkpointer(dsn: str) -> AsyncIterator[AsyncPostgresSaver]:
    async with AsyncPostgresSaver.from_conn_string(dsn, serde=make_serde()) as saver:
        yield saver
