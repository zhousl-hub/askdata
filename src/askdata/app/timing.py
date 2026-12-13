"""节点耗时埋点。

一轮问答的每个节点用 `with node("name"):` 包起来。耗时同时：

1. 累加进当前轮次的 TurnTimer，最终落入 qa_trace.latency_ms（按节点拆分，见 03-contracts.md 7.3）
2. 打一条结构化日志，失败的节点带 ok=false

没有活动轮次时只打日志，不报错，这样启动检查之类的非问答路径也能复用。
"""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import structlog

log = structlog.get_logger(__name__)

# 问答链路上的节点名，与 qa_trace.latency_ms 的键一致。由编排层（T15）使用
TURN_NODES = ("mapping", "rule", "llm", "validate", "time_resolve", "compile", "execute", "render")


class TurnTimer:
    """一轮问答内各节点的累计耗时。"""

    def __init__(self, turn_id: str) -> None:
        self.turn_id = turn_id
        # 节点名 -> 累计毫秒。同一节点多次执行（如预检失败后重生成）会累加
        self.latency_ms: dict[str, int] = {}

    def add(self, name: str, ms: float) -> None:
        self.latency_ms[name] = self.latency_ms.get(name, 0) + round(ms)


_current_timer: ContextVar[TurnTimer | None] = ContextVar("current_timer", default=None)


def begin_turn(turn_id: str) -> TurnTimer:
    """开始一轮：绑定 turn_id 到日志上下文，并创建本轮计时器。"""
    timer = TurnTimer(turn_id)
    _current_timer.set(timer)
    structlog.contextvars.bind_contextvars(turn_id=turn_id)
    return timer


def end_turn() -> None:
    """结束一轮：清除日志上下文与计时器，避免串到同一 worker 的下一个请求。"""
    _current_timer.set(None)
    structlog.contextvars.clear_contextvars()


@contextmanager
def node(name: str) -> Iterator[None]:
    start = time.perf_counter()
    ok = True
    try:
        yield
    except BaseException:
        ok = False
        raise
    finally:
        ms = (time.perf_counter() - start) * 1000
        timer = _current_timer.get()
        if timer is not None:
            timer.add(name, ms)
        log.info("node_done", node=name, ms=round(ms, 1), ok=ok)
