"""对外入口：提问与澄清恢复。

一次提问（含它的澄清往返）对应一个 ticket，也是 LangGraph 的 thread_id；会话只保存
上一轮已解析意图（qa_conversation），不靠 thread 记忆，所以每次新提问都是新的 thread，
澄清次数、重生成次数天然按提问重新计数。
端到端 30 秒是硬上限：超时后补写一条 error 留痕，晚到的结果不展示。
"""

import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command

from askdata.answer.checks import Finding, QueryResult
from askdata.graph.flow import Flow
from askdata.graph.state import END_TO_END_TIMEOUT_S, Deps, LlmRecord, TurnState, TurnStatus
from askdata.graph.trace import write_trace
from askdata.intent.models import Clarification, Decision, QueryIntent, ResolvedTime
from askdata.parsing.clarify import ClarifyChoiceError
from askdata.security.context import SecurityContext


@dataclass(frozen=True)
class TurnResult:
    ticket: str
    turn_id: str
    status: TurnStatus
    parser: str
    template: str | None
    decision: Decision | None
    clarification: Clarification | None
    refuse_reason: str | None
    error_code: str | None
    detail: str | None
    intent: QueryIntent | None
    resolved: ResolvedTime | None
    sql: str | None
    result: QueryResult | None
    findings: tuple[Finding, ...]
    llm_calls: tuple[LlmRecord, ...]
    timings_ms: dict[str, float]


def _to_result(ticket: str, values: dict[str, Any]) -> TurnResult:
    plan = values.get("plan")
    status = values["status"]
    compiled = values.get("compiled")
    return TurnResult(
        ticket=ticket,
        turn_id=values["turn_id"],
        status=status,
        parser=values.get("parser", "rule"),
        template=values.get("template"),
        decision=values.get("decision"),
        clarification=plan.clarification if status == "clarified" and plan is not None else None,
        refuse_reason=values.get("refuse_reason"),
        error_code=values.get("error_code"),
        detail=values.get("detail"),
        intent=values.get("intent"),
        resolved=values.get("resolved"),
        sql=compiled.sql if compiled is not None else None,
        result=values.get("result"),
        findings=tuple(values.get("findings", ())),
        llm_calls=tuple(values.get("llm_calls", ())),
        timings_ms=dict(values.get("timings", {})),
    )


class TurnRunner:
    def __init__(self, deps: Deps, checkpointer: BaseCheckpointSaver[Any]) -> None:
        self._deps = deps
        self._app = Flow(deps).compile(checkpointer)

    @staticmethod
    def _config(ticket: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": ticket}}

    async def ask(
        self,
        question: str,
        *,
        conversation_id: str,
        user_id: str,
        security: SecurityContext,
        as_of: datetime,
    ) -> TurnResult:
        ticket = str(uuid.uuid4())
        initial: TurnState = {
            "ticket": ticket,
            "turn_id": str(uuid.uuid4()),
            "resumed_from": None,
            "conversation_id": conversation_id,
            "user_id": user_id,
            "question": question,
            "security": security,
            "as_of": as_of,
            "asked_at": datetime.now(tz=as_of.tzinfo),
            "clarify_count": 0,
            "llm_attempts": 0,
            "llm_calls": [],
            "timings": {},
        }
        return await self._drive(ticket, initial)

    async def resume(self, ticket: str, choice: str) -> TurnResult:
        """用户对澄清的回答。选择不在选项里直接报错，不消耗中断点。"""
        config = self._config(ticket)
        snapshot = await self._app.aget_state(config)
        plan = snapshot.values.get("plan")
        if not snapshot.next or plan is None:
            raise ClarifyChoiceError("该提问没有等待回答的澄清")
        if choice not in plan.clarification.option_members:
            raise ClarifyChoiceError(f"{choice} 不在选项 {plan.clarification.option_members} 内")
        return await self._drive(ticket, Command(resume=choice), snapshot.values)

    async def _drive(
        self, ticket: str, payload: Any, known: dict[str, Any] | None = None
    ) -> TurnResult:
        config = self._config(ticket)
        base = dict(payload) if isinstance(payload, dict) else dict(known or {})
        try:
            async with asyncio.timeout(END_TO_END_TIMEOUT_S):
                await self._app.ainvoke(payload, config)
        except TimeoutError:
            snapshot = await self._app.aget_state(config)
            values = {**base, **snapshot.values}
            values |= {
                "status": "error",
                "error_code": "end_to_end_timeout",
                "detail": f"超过 {END_TO_END_TIMEOUT_S:g} 秒",
            }
            await write_trace(self._deps.app_pool, values, self._deps.index.contract.version)  # type: ignore[arg-type]
            return _to_result(ticket, values)
        snapshot = await self._app.aget_state(config)
        return _to_result(ticket, dict(snapshot.values))
