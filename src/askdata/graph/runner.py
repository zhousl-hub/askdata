"""对外入口：提问与澄清恢复。

一次提问（含它的澄清往返）对应一个 ticket，也是 LangGraph 的 thread_id；会话只保存
上一轮已解析意图（qa_conversation），不靠 thread 记忆，所以每次新提问都是新的 thread，
澄清次数、重生成次数天然按提问重新计数。
端到端 30 秒是硬上限：超时或编排里出现未预料的异常，都会补写一条 error 留痕，晚到的结果不展示。
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command
from structlog.contextvars import bound_contextvars

from askdata.answer.checks import Finding, QueryResult
from askdata.answer.compose import Answer
from askdata.answer.evidence import Evidence
from askdata.graph.flow import Flow
from askdata.graph.state import END_TO_END_TIMEOUT_S, Deps, TurnState, TurnStatus
from askdata.graph.steps import Step
from askdata.graph.trace import write_trace
from askdata.intent.models import Clarification, Decision, QueryIntent, ResolvedTime
from askdata.parsing.clarify import ClarifyChoiceError
from askdata.security.builder import build_context
from askdata.store.masking import MaskingError

log = structlog.get_logger(__name__)

# 阶段回调：节点名与该节点的状态更新。前端的阶段进度由它驱动
StageCallback = Callable[[str, dict[str, Any]], Awaitable[None]]
# 对外报告阶段的节点
_REPORTED_NODES = frozenset({"map", "compile"})


@dataclass(frozen=True)
class PendingClarify:
    """一个正在等待用户回答的澄清。"""

    user_id: str
    conversation_id: str
    option_members: tuple[str, ...]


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
    answer: Answer | None
    evidence: Evidence | None
    steps: tuple[Step, ...]
    # 映射阶段召回的成员名（指标、维度，含取值所属维度），评测的单步指标用
    mapped_members: tuple[str, ...]
    timings_ms: dict[str, float]


def _to_result(ticket: str, values: dict[str, Any]) -> TurnResult:
    plan = values.get("plan")
    cs = values.get("cs")
    mapped = (
        tuple(
            dict.fromkeys(
                [c.name for c in cs.metrics]
                + [c.name for c in cs.dimensions]
                + [v.dimension for v in cs.values]
            )
        )
        if cs is not None
        else ()
    )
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
        answer=values.get("answer"),
        evidence=values.get("evidence"),
        steps=tuple(values.get("steps", ())),
        mapped_members=mapped,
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
        as_of: datetime,
        on_stage: StageCallback | None = None,
    ) -> TurnResult:
        # 先确认身份能构造出安全上下文：用户不存在或缺属性时请求在这里被拒绝，什么都不写
        build_context(user_id, self._deps.directory, self._deps.index.contract)
        ticket = str(uuid.uuid4())
        turn_id = str(uuid.uuid4())
        asked_at = datetime.now(tz=as_of.tzinfo)
        try:
            masked = self._deps.masker.mask(question)
        except MaskingError as exc:
            return await self._masking_failed(
                ticket, turn_id, conversation_id, user_id, asked_at, str(exc)
            )
        initial: TurnState = {
            "ticket": ticket,
            "turn_id": turn_id,
            "resumed_from": None,
            "conversation_id": conversation_id,
            "user_id": user_id,
            "question": masked.text,
            "masked": masked.hits,
            "as_of": as_of,
            "asked_at": asked_at,
            "clarify_count": 0,
            "llm_attempts": 0,
            "steps": [],
            "timings": {},
        }
        return await self._drive(ticket, initial, on_stage=on_stage)

    async def _masking_failed(
        self,
        ticket: str,
        turn_id: str,
        conversation_id: str,
        user_id: str,
        asked_at: datetime,
        detail: str,
    ) -> TurnResult:
        """脱敏失败：中止该轮，不进编排、不发模型。留痕只写占位文本，原文不入库。"""
        async with self._deps.app_pool.connection() as conn:
            await conn.execute(
                "INSERT INTO qa_conversation (conversation_id, user_id) VALUES (%s, %s) "
                "ON CONFLICT (conversation_id) DO NOTHING",
                (conversation_id, user_id),
            )
        values: dict[str, Any] = {
            "ticket": ticket,
            "turn_id": turn_id,
            "conversation_id": conversation_id,
            "user_id": user_id,
            "question": "[脱敏失败，原文未保留]",
            "asked_at": asked_at,
            "status": "error",
            "error_code": "masking_failed",
            "detail": detail,
        }
        security = build_context(user_id, self._deps.directory, self._deps.index.contract)
        await write_trace(
            self._deps.app_pool,
            values,  # type: ignore[arg-type]
            self._deps.index.contract.version,
            security,
        )
        result = _to_result(ticket, values)
        self._log_done(result)
        return result

    async def pending(self, ticket: str) -> PendingClarify | None:
        """该提问当前是否在等澄清回答。"""
        snapshot = await self._app.aget_state(self._config(ticket))
        plan = snapshot.values.get("plan")
        if not snapshot.next or plan is None:
            return None
        return PendingClarify(
            user_id=snapshot.values["user_id"],
            conversation_id=snapshot.values["conversation_id"],
            option_members=tuple(plan.clarification.option_members),
        )

    async def resume(
        self, ticket: str, choice: str, on_stage: StageCallback | None = None
    ) -> TurnResult:
        """用户对澄清的回答。选择不在选项里直接报错，不消耗中断点。"""
        config = self._config(ticket)
        snapshot = await self._app.aget_state(config)
        plan = snapshot.values.get("plan")
        if not snapshot.next or plan is None:
            raise ClarifyChoiceError("该提问没有等待回答的澄清")
        if choice not in plan.clarification.option_members:
            raise ClarifyChoiceError(f"{choice} 不在选项 {plan.clarification.option_members} 内")
        return await self._drive(ticket, Command(resume=choice), snapshot.values, on_stage=on_stage)

    async def _drive(
        self,
        ticket: str,
        payload: Any,
        known: dict[str, Any] | None = None,
        on_stage: StageCallback | None = None,
    ) -> TurnResult:
        config = self._config(ticket)
        base = dict(payload) if isinstance(payload, dict) else dict(known or {})
        with bound_contextvars(
            ticket=ticket, conversation_id=base["conversation_id"], user_id=base["user_id"]
        ):
            try:
                async with asyncio.timeout(END_TO_END_TIMEOUT_S):
                    async for chunk in self._app.astream(payload, config, stream_mode="updates"):
                        for node, update in chunk.items():
                            if on_stage is not None and node in _REPORTED_NODES and update:
                                await on_stage(node, update)
            except TimeoutError:
                return await self._fail(ticket, base, known, "end_to_end_timeout", True)
            except Exception as exc:
                # 编排里没有预料到的异常：不让它只落在服务日志里，补写一条 error 留痕
                log.exception("turn_failed")
                return await self._fail(
                    ticket, base, known, "internal", False, f"{type(exc).__name__}: {exc}"
                )
            snapshot = await self._app.aget_state(config)
            result = _to_result(ticket, dict(snapshot.values))
            self._log_done(result)
            return result

    async def _fail(
        self,
        ticket: str,
        base: dict[str, Any],
        known: dict[str, Any] | None,
        code: str,
        timed_out: bool,
        detail: str | None = None,
    ) -> TurnResult:
        """编排没有走完：以最后一个检查点的状态补写 error 留痕。已完成的步骤保留。"""
        snapshot = await self._app.aget_state(self._config(ticket))
        values = {**base, **snapshot.values}
        if known is not None and values.get("turn_id") == known.get("turn_id"):
            # 澄清恢复后在换新轮次编号之前就失败：不能覆盖被澄清的那一轮
            values |= {"turn_id": str(uuid.uuid4()), "resumed_from": known["turn_id"]}
        if timed_out:
            running = "、".join(snapshot.next) or "未知"
            detail = f"超过 {END_TO_END_TIMEOUT_S:g} 秒，中断时待执行的节点：{running}"
        values |= {"status": "error", "error_code": code, "detail": detail}
        security = build_context(values["user_id"], self._deps.directory, self._deps.index.contract)
        await write_trace(
            self._deps.app_pool,
            values,  # type: ignore[arg-type]
            self._deps.index.contract.version,
            security,
        )
        result = _to_result(ticket, values)
        self._log_done(result)
        return result

    @staticmethod
    def _log_done(result: TurnResult) -> None:
        """每轮一行结束日志，带 turn_id 与终态，用于从服务日志定位到留痕。"""
        log.info(
            "turn_done",
            turn_id=result.turn_id,
            status=result.status,
            parser=result.parser,
            error_code=result.error_code,
            refuse_reason=result.refuse_reason,
            llm_calls=sum(1 for s in result.steps if s.kind == "llm"),
            timings_ms=result.timings_ms,
        )
