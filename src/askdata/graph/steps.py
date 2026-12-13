"""过程步骤：一轮之内每一次外部调用的留痕单元，依据 spec/07-observability.md 第三章。

三类步骤：向量召回（映射节点内）、模型调用（意图生成或追问，含重生成）、数仓查询。
步骤只记「发出了什么、花了多久、结果如何」，不记结果行与数值。成功与失败都记，
失败的步骤带着错误原文，出了错可以从步骤序列里看到最早出错的一步。
步骤编号 `{turn_id}#{seq}` 由代码在写留痕时按开始时间排序后生成，不进入状态、不交给模型。
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from askdata.compile.execute import QueryStat
from askdata.parsing.llm import LlmCall

StepKind = Literal["vector_recall", "llm", "dw_query"]


@dataclass(frozen=True)
class Step:
    kind: StepKind
    name: str
    started_at: datetime
    duration_ms: float
    ok: bool
    error: str | None = None
    # 各类步骤的专有内容，键见下面的构造函数
    data: dict[str, Any] = field(default_factory=dict)


def vector_step(started_at: datetime, duration_ms: float, degraded: list[str], model: str) -> Step:
    """向量召回。失败只降级，不终止本轮，所以 ok=False 的步骤后面照常有后续步骤。"""
    reasons = [d for d in degraded if d.startswith("vector")]
    return Step(
        kind="vector_recall",
        name="question",
        started_at=started_at,
        duration_ms=duration_ms,
        ok=not reasons,
        error="；".join(reasons) or None,
        # 向量化接口的用量不在响应里取，记为未知而不是 0
        data={"model": model, "usage": None},
    )


def llm_step(
    name: str, attempt: int, call: LlmCall, retry_reason: str | None, error: str | None
) -> Step:
    """一次模型调用。error 为空表示拿到了合法输出；非空时 response_text 仍是模型的原文。"""
    return Step(
        kind="llm",
        name=name,
        started_at=call.started_at,
        duration_ms=call.latency_ms,
        ok=error is None,
        error=error,
        data={
            "attempt": attempt,
            "model": call.model,
            "prompt_version": call.prompt_version,
            "retry_reason": retry_reason,
            "messages": call.messages,
            "schema_sha256": call.schema_sha256,
            "response_text": call.response_text,
            "usage": call.usage,
            "prompt_tokens": call.prompt_tokens,
            "completion_tokens": call.completion_tokens,
        },
    )


def dw_steps(stats: list[QueryStat]) -> list[Step]:
    return [
        Step(
            kind="dw_query",
            name=s.purpose,
            started_at=s.started_at,
            duration_ms=s.duration_ms,
            ok=s.error is None,
            error=s.error,
            data={"sql": s.sql, "rows": s.rows},
        )
        for s in stats
    ]


def last_llm_response(steps: list[Step]) -> str:
    for s in reversed(steps):
        if s.kind == "llm":
            return str(s.data["response_text"])
    raise ValueError("本轮还没有模型调用")


def llm_totals(steps: list[Step]) -> dict[str, Any] | None:
    """本轮模型调用的次数与 token 合计。任何一次缺用量，合计就是未知（None），不当作 0。"""
    calls = [s for s in steps if s.kind == "llm"]
    if not calls:
        return None

    def total(key: str) -> int | None:
        values = [s.data[key] for s in calls]
        return None if any(v is None for v in values) else sum(values)

    return {
        "calls": len(calls),
        "prompt": total("prompt_tokens"),
        "completion": total("completion_tokens"),
    }


def to_records(turn_id: str, steps: list[Step]) -> list[dict[str, Any]]:
    """写进 qa_trace.steps 的形式：按开始时间排序，编号从 1 起。"""
    ordered = sorted(steps, key=lambda s: s.started_at)
    return [
        {
            "id": f"{turn_id}#{seq}",
            "seq": seq,
            "kind": s.kind,
            "name": s.name,
            "started_at": s.started_at.isoformat(),
            "duration_ms": s.duration_ms,
            "ok": s.ok,
            "error": s.error,
            "data": s.data,
        }
        for seq, s in enumerate(ordered, 1)
    ]
