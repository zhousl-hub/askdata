"""LangGraph 编排（T15），依据 spec/02-architecture.md 的运行边界与 spec/03-contracts.md 7.1。

```
load_context → map → precheck ─┬─(歧义)──────────────→ clarify_emit
                               ├─(规则命中)──→ validate
                               └─(规则未命中)→ llm ─┬─ answer ──→ validate
                                                    ├─ clarify ─→ clarify_emit
                                                    └─ refuse ──→ trace
追问（会话里已有上一轮意图）：precheck → follow_up ─┬─ patch ────→ validate
                                                    ├─ new_question → map（按全新问题重来）
                                                    ├─ clarify ──→ clarify_emit
                                                    └─ refuse ───→ trace
validate ─┬─ 通过 → compile → execute → check → trace
          ├─ 名字或组合错误 → llm（重生成一次）或拒答
          ├─ 时间语义不匹配 → clarify_emit
          └─ 越界、不支持 → trace（拒答）
clarify_emit → trace → clarify_wait（中断，等用户选择）→ precheck 或 validate
```

终态只有 answered、clarified、refused、error 四种，每条路径都经过 trace 节点写留痕。
澄清中断点由 Postgres checkpointer 保存。用户选择后继续的那一段是新的一轮（新 turn_id），
`resumed_from` 指向被澄清的那一轮。
"""

import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, cast

import psycopg
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from askdata.answer.checks import build_result, inspect_result
from askdata.answer.compose import build_answer
from askdata.answer.evidence import build_evidence
from askdata.compile.boundary import BoundaryViolationError
from askdata.compile.compiler import compile_query
from askdata.compile.execute import QueryStat, run
from askdata.compile.models import CompileError, CompileErrorKind
from askdata.graph.state import MAX_LLM_CALLS, Deps, TurnState
from askdata.graph.steps import (
    Step,
    dw_steps,
    last_llm_response,
    llm_step,
    vector_step,
)
from askdata.graph.trace import write_trace
from askdata.intent.models import (
    Decision,
    IntentPatch,
    PreviousTurn,
    QueryIntent,
    RefuseReason,
    ResolvedTime,
)
from askdata.intent.patch import LineChangeError, PatchError, apply_patch
from askdata.intent.timeres import DEFAULT_CALENDAR, local_date, resolve
from askdata.intent.validate import Action, Violation, Whitelist, validate
from askdata.parsing import clarify
from askdata.parsing.followup import generate_follow_up
from askdata.parsing.llm import LlmCall, LlmError, LlmOutputError, generate_decision
from askdata.parsing.prompt import RetryNote
from askdata.parsing.rules import RuleHit, parse_by_rules
from askdata.parsing.schema import SchemaError
from askdata.security.builder import build_context
from askdata.security.context import SecurityContext

Update = dict[str, Any]
Node = Callable[[TurnState], Awaitable[Any]]

# 名字或组合错误在重生成后仍不通过时，拒答原因取自失败的规则
# 兜底类拒答原因：与具体的拒答情形（预测、归因、名单导出等）不同，问题里有已登记指标时不该用
_CATCH_ALL_REFUSE = ("metric_not_registered", "out_of_scope")
_REGEN_REFUSE_REASON: dict[str, RefuseReason] = {
    "V01": "metric_not_registered",
    "V02": "out_of_scope",
    "V03": "out_of_scope",
}


def _refused(reason: RefuseReason, detail: str | None = None) -> Update:
    return {
        "status": "refused",
        "refuse_reason": reason,
        "detail": detail,
        "decision": clarify.refuse(reason),
    }


def _error(code: str, detail: str) -> Update:
    return {"status": "error", "error_code": code, "detail": detail}


def _add_steps(state: TurnState, *new: Step) -> Update:
    """把新步骤追加到本轮的步骤列表。"""
    return {"steps": [*state.get("steps", []), *new]}


def _llm_failed(state: TurnState, name: str, exc: LlmError | LlmOutputError) -> Update:
    """模型调用失败或输出不合法：错误终止本轮，但这次调用要留在步骤里。"""
    code = "llm_error" if isinstance(exc, LlmError) else "llm_output_invalid"
    detail = str(exc) if isinstance(exc, LlmError) else f"{exc}｜原文：{exc.raw[:500]}"
    update = _error(code, detail)
    call: LlmCall | None = exc.call
    if call is None:
        return update
    retry = state.get("retry")
    attempt = state.get("llm_attempts", 0) + 1
    step = llm_step(name, attempt, call, retry.errors if retry else None, str(exc))
    return update | _add_steps(state, step)


class Flow:
    def __init__(self, deps: Deps) -> None:
        self._d = deps

    # ------------------------------------------------------------ 构图

    def compile(self, checkpointer: BaseCheckpointSaver[Any]) -> Any:
        g = StateGraph(TurnState)
        nodes: dict[str, Node] = {
            "load_context": self.load_context,
            "map": self.map,
            "precheck": self.precheck,
            "rules": self.rules,
            "llm": self.llm,
            "follow_up": self.follow_up,
            "validate": self.validate,
            "compile": self.compile_step,
            "execute": self.execute,
            "check": self.check,
            "clarify_emit": self.clarify_emit,
            "trace": self.trace,
            "clarify_wait": self.clarify_wait,
        }
        for name, fn in nodes.items():
            g.add_node(name, cast("Any", self._timed(name, fn)))
        g.add_edge(START, "load_context")
        g.add_edge("load_context", "map")
        g.add_edge("map", "precheck")
        g.add_conditional_edges("precheck", self._after_precheck)
        g.add_conditional_edges("rules", self._after_rules)
        g.add_conditional_edges("llm", self._after_llm)
        g.add_conditional_edges("follow_up", self._after_follow_up)
        g.add_conditional_edges("validate", self._after_validate)
        g.add_conditional_edges("compile", self._after_compile)
        g.add_conditional_edges("execute", self._after_execute)
        g.add_edge("check", "trace")
        g.add_edge("clarify_emit", "trace")
        g.add_conditional_edges("trace", self._after_trace)
        g.add_conditional_edges("clarify_wait", self._after_wait)
        return g.compile(checkpointer=checkpointer)

    @staticmethod
    def _timed(name: str, fn: Node) -> Node:
        """记录每个节点的累计耗时。循环经过同一节点（重生成）时累加。"""

        async def wrapper(state: TurnState) -> Update:
            started = time.perf_counter()
            out = await fn(state)
            elapsed = (time.perf_counter() - started) * 1000
            timings = dict(out.get("timings", state.get("timings", {})))
            timings[name] = round(timings.get(name, 0.0) + elapsed, 1)
            return {**out, "timings": timings}

        return wrapper

    # ------------------------------------------------------------ 节点

    async def load_context(self, state: TurnState) -> Update:
        """确保会话行存在，读出上一轮已解析意图。"""
        async with self._d.app_pool.connection() as conn:
            await conn.execute(
                "INSERT INTO qa_conversation (conversation_id, user_id) VALUES (%s, %s) "
                "ON CONFLICT (conversation_id) DO NOTHING",
                (state["conversation_id"], state["user_id"]),
            )
            cur = await conn.execute(
                "SELECT business_line, last_intent, last_turn_id FROM qa_conversation "
                "WHERE conversation_id = %s",
                (state["conversation_id"],),
            )
            row = await cur.fetchone()
        previous = None
        if row is not None and row[1] is not None:
            previous = PreviousTurn(
                turn_id=str(row[2]), line=row[0], intent=QueryIntent.model_validate(row[1])
            )
        return {"previous": previous}

    async def map(self, state: TurnState) -> Update:
        previous = state.get("previous")
        started_at = datetime.now(tz=state["as_of"].tzinfo)
        cs = await self._d.mapper.map_question(
            state["question"],
            self._security(state),
            previous.line if previous else None,
            tuple(previous.intent.metrics) if previous else (),
        )
        update: Update = {"cs": cs}
        if "vector" in cs.timings_ms:
            step = vector_step(
                started_at, cs.timings_ms["vector"], list(cs.degraded), self._d.mapper.embed_model
            )
            update |= _add_steps(state, step)
        return update

    async def precheck(self, state: TurnState) -> Update:
        """调用模型之前由代码判定的出口：个体标识与无权限拒答，歧义澄清（优先级 1 到 3）。

        没有候选指标的新问题不澄清：一定拒答，交给模型按问题性质给出拒答原因。
        追问可以不带指标（「那华南呢」），指标沿用上一轮。
        """
        cs = state["cs"]
        if state.get("masked"):
            kinds = "、".join(sorted(state["masked"]))
            return _refused(
                "detail_export", f"问题里含个人或经销商标识（{kinds}），不支持针对个体的查询"
            )
        if cs.denied_terms:
            # 点名了无权使用的成员：明确告知无权限，既不返回空表，也不在剩下的候选上继续
            terms = "、".join(f"「{t}」" for t in cs.denied_terms)
            return _refused("no_permission", f"无权使用：{terms}")
        if not cs.metrics and state.get("previous") is None:
            return {}
        return {"plan": clarify.from_candidates(cs, self._d.index)}

    async def rules(self, state: TurnState) -> Update:
        hit = parse_by_rules(state["cs"], self._d.index)
        if isinstance(hit, RuleHit):
            return {"decision": hit.decision, "parser": "rule", "template": hit.template}
        return {"rule_miss": hit.reason, "parser": "llm"}

    async def llm(self, state: TurnState) -> Update:
        attempts = state.get("llm_attempts", 0)
        try:
            out = await generate_decision(
                self._d.llm,
                state["question"],
                state["cs"],
                self._d.index,
                state["as_of"],
                retry=state.get("retry"),
                clarified=tuple(state.get("clarified", ())),
            )
        except SchemaError as exc:
            return _error("schema_error", str(exc))
        except (LlmError, LlmOutputError) as exc:
            return _llm_failed(state, "intent", exc)
        retry = state.get("retry")
        step = llm_step("intent", attempts + 1, out.call, retry.errors if retry else None, None)
        update: Update = {
            "decision": out.decision,
            "parser": "llm",
            "scope": out.scope,
            "llm_attempts": attempts + 1,
            "retry": None,
        } | _add_steps(state, step)
        decision = out.decision
        recheck = self._recheck_unregistered(state, decision, attempts + 1, out.call.response_text)
        if recheck is not None:
            return update | {"decision": None, "retry": recheck}
        if decision.kind == "refuse" and decision.refuse_reason is not None:
            update |= {"status": "refused", "refuse_reason": decision.refuse_reason}
        elif decision.kind == "clarify":
            update["plan"] = clarify.from_model(decision, out.scope, self._d.index)
        return update

    @staticmethod
    def _recheck_unregistered(
        state: TurnState, decision: Decision, attempts: int, response_text: str
    ) -> RetryNote | None:
        """模型以兜底类原因拒答，而候选里已有措辞命中的指标：交回模型核对一次。

        常见原因是用户附带了同比、对比一类的要求，模型把「不支持这个对比」误判成「指标不存在」；
        或者词只是模糊命中、分数接近，模型没有选择澄清。对比是否支持由校验判定并给出准确的
        拒答原因。真的问了未登记的指标，模型可以维持拒答。
        """
        if decision.kind != "refuse" or decision.refuse_reason not in _CATCH_ALL_REFUSE:
            return None
        if attempts >= MAX_LLM_CALLS:
            return None
        cs = state["cs"]
        named = [c.name for c in cs.metrics if c.score >= 1.0]
        if not named:
            named = [
                q.partition(".")[2]
                for a in cs.ambiguities
                if a.kind == "metric_gap"
                for q in a.candidates
            ]
        if not named:
            return None
        errors = (
            f"问题里的词已经命中了候选指标 {'、'.join(named)}。"
            "如果问的是其中之一，请输出 answer：用户要求了同比、环比等对比就填 compare，"
            "是否支持由系统校验后答复；拿不准是哪一个时输出 clarify，选项取这些候选；"
            "只有用户要的指标确实不在候选里时，才可以维持原来的拒答。"
        )
        return RetryNote(previous_output=response_text, errors=errors)

    async def follow_up(self, state: TurnState) -> Update:
        """追问：一次模型调用在 patch、new_question、clarify、refuse 里选一种。"""
        previous = state["previous"]
        if previous is None:
            return _error("no_previous", "进入追问时没有上一轮意图")
        line = state["cs"].decision.line
        if line is not None and line != previous.line:
            # 映射的确定性证据已经指向另一条业务线：这是新问题，不必让模型再判断一次
            return self._as_new_question()
        attempts = state.get("llm_attempts", 0)
        try:
            out = await generate_follow_up(
                self._d.llm,
                state["question"],
                state["cs"],
                previous,
                self._d.index,
                state["as_of"],
                retry=state.get("retry"),
                clarified=tuple(state.get("clarified", ())),
            )
        except SchemaError as exc:
            return _error("schema_error", str(exc))
        except (LlmError, LlmOutputError) as exc:
            return _llm_failed(state, "follow_up", exc)
        call = out.call
        retry = state.get("retry")
        step = llm_step("follow_up", attempts + 1, call, retry.errors if retry else None, None)
        fu = out.follow_up
        update: Update = {
            "decision": None,
            "parser": "llm",
            "scope": out.scope,
            "llm_attempts": attempts + 1,
            "retry": None,
            "follow_kind": fu.kind,
        } | _add_steps(state, step)
        if fu.kind == "refuse" and fu.refuse_reason is not None:
            return update | _refused(fu.refuse_reason)
        if fu.kind == "clarify" and fu.clarification is not None:
            decision = Decision(kind="clarify", clarification=fu.clarification)
            return update | {
                "decision": decision,
                "plan": clarify.from_model(decision, out.scope, self._d.index),
            }
        if fu.kind == "patch":
            try:
                intent = apply_patch(previous.intent, fu.ops)
            except LineChangeError:
                return update | self._as_new_question()
            except PatchError as exc:
                note = f"补丁无法应用：{exc}"
                if attempts + 1 >= MAX_LLM_CALLS:
                    return update | _refused("out_of_scope", note)
                return update | {
                    "retry": RetryNote(previous_output=call.response_text, errors=note)
                }
            return update | {
                "decision": Decision(kind="answer", intent=intent),
                "patch": IntentPatch(base_turn_id=previous.turn_id, ops=fu.ops),
            }
        return update | self._as_new_question()

    @staticmethod
    def _as_new_question() -> Update:
        """追问被判定为全新问题：丢弃上一轮基线，回到映射重新开始。模型调用次数不重置。"""
        return {"follow_kind": "new_question", "previous": None, "patch": None}

    def _resolve(self, intent: QueryIntent, as_of: datetime) -> ResolvedTime:
        """用首个指标的默认时间与时间语义解析。指标名不存在时给占位值：V01 会先于它拦截。"""
        if any(m not in self._d.index.measures for m in intent.metrics):
            today = local_date(as_of, DEFAULT_CALENDAR)
            return ResolvedTime(
                start=today, end=today, semantics="period", source="contract_default"
            )
        first = self._d.index.measures[intent.metrics[0]]
        return resolve(intent.time, first.default_time, first.time_semantics, as_of)

    async def validate(self, state: TurnState) -> Update:
        decision = state["decision"]
        if decision is None or decision.intent is None:
            return _error("no_intent", "进入校验时没有意图")
        cs = state["cs"]
        metrics = {(c.line, c.name) for c in cs.metrics}
        dimensions = {(c.line, c.name) for c in cs.dimensions}
        if (previous := state.get("previous")) is not None:
            # 追问沿用上一轮的成员：它们不一定出现在本轮问句的召回里
            prev = previous.intent
            metrics |= {(previous.line, m) for m in prev.metrics}
            dimensions |= {(previous.line, d) for d in prev.dimensions}
            dimensions |= {(previous.line, f.member) for f in prev.filters}
        whitelist = Whitelist(frozenset(metrics), frozenset(dimensions))
        try:
            resolved = self._resolve(decision.intent, state["as_of"])
        except ValueError as exc:
            return _error("time_resolve_failed", str(exc))
        outcome = validate(decision.intent, self._d.index, whitelist, resolved, self._d.dictionary)
        update: Update = {
            "intent": outcome.intent,
            "resolved": resolved,
            "violations": list(outcome.violations),
        }
        if outcome.ok:
            return update
        return update | self._on_violations(state, list(outcome.blocking))

    def _on_violations(self, state: TurnState, blocking: list[Violation]) -> Update:
        """拒答优先于重生成，重生成优先于澄清：已经确定要拒答的问题，没有必要再追问。"""
        refuse = [v for v in blocking if v.action is Action.REFUSE]
        if refuse:
            first = refuse[0]
            return _refused(
                first.refuse_reason or "out_of_scope", "；".join(v.message for v in refuse)
            )
        regen = [v for v in blocking if v.action is Action.REGENERATE]
        if regen:
            return self._regenerate(state, regen)
        clarifiable = [v for v in blocking if v.rule == "V04" and v.code in clarify.TIME_CODES]
        if clarifiable:
            return {"plan": clarify.from_violation(clarifiable[0], self._d.index)}
        # V07 的取值映射不到：没有可枚举的选项，说明情况后拒答
        return _refused("out_of_scope", "；".join(v.message for v in blocking))

    def _regenerate(self, state: TurnState, violations: list[Violation]) -> Update:
        """名字或组合错误：模型产出的交回模型重生成一次，仍不通过则拒答；规则产出的是规则缺陷。"""
        summary = "；".join(f"{v.rule} {v.message}" for v in violations)
        if state.get("parser") == "rule":
            return _error("rule_invalid_intent", summary)
        if state.get("llm_attempts", 0) >= MAX_LLM_CALLS:
            first = violations[0]
            reason = _REGEN_REFUSE_REASON.get(first.rule, "out_of_scope")
            if first.rule == "V01" and first.code != "metric":
                reason = "out_of_scope"
            return _refused(reason, summary)
        previous = last_llm_response(state.get("steps", []))
        return {"retry": RetryNote(previous_output=previous, errors=summary), "decision": None}

    async def compile_step(self, state: TurnState) -> Update:
        out = compile_query(
            state["intent"], self._d.index, self._security(state), state["resolved"]
        )
        if not isinstance(out, CompileError):
            return {"compiled": out}
        if out.kind is CompileErrorKind.NAME:
            return self._regenerate(
                state,
                [Violation("COMPILE", Action.REGENERATE, out.message, out.members)],
            )
        if out.kind is CompileErrorKind.PERMISSION:
            return _refused("no_permission", out.message)
        return _error(f"compile_{out.kind.value}", out.message)

    async def execute(self, state: TurnState) -> Update:
        stats: list[QueryStat] = []
        update: Update
        try:
            update = {"run": await run(self._d.dw_pool, state["compiled"], stats)}
        except BoundaryViolationError as exc:
            update = _error("boundary_violation", str(exc))
        except psycopg.errors.QueryCanceled as exc:
            update = _error("dw_timeout", str(exc))
        except (psycopg.Error, OSError) as exc:
            update = _error("dw_unavailable", f"{type(exc).__name__}: {exc}")
        return update | _add_steps(state, *dw_steps(stats))

    async def check(self, state: TurnState) -> Update:
        result = build_result(state["run"])
        findings = inspect_result(state["compiled"], state["run"], result)
        index = self._d.index
        answer = build_answer(index, state["intent"], state["compiled"], result, findings)
        evidence = build_evidence(
            index,
            state["intent"],
            state["compiled"],
            self._security(state),
            state.get("parser", "rule"),
            result.data_as_of,
        )
        return {
            "result": result,
            "findings": findings,
            "answer": answer,
            "evidence": evidence,
            "status": "answered",
        }

    async def clarify_emit(self, state: TurnState) -> Update:
        plan = state["plan"]
        if plan is None:
            return _error("no_plan", "进入澄清时没有澄清计划")
        count = state.get("clarify_count", 0)
        if count >= clarify.MAX_CLARIFICATIONS:
            return _refused("clarify_exhausted", clarify.exhausted_detail(plan))
        return {
            "status": "clarified",
            "clarify_count": count + 1,
            "decision": Decision(kind="clarify", clarification=plan.clarification),
        }

    def _security(self, state: TurnState) -> SecurityContext:
        return build_context(state["user_id"], self._d.directory, self._d.index.contract)

    async def trace(self, state: TurnState) -> Update:
        await write_trace(
            self._d.app_pool, state, self._d.index.contract.version, self._security(state)
        )
        return {}

    async def clarify_wait(self, state: TurnState) -> Update:
        """中断，等用户选择；恢复后把选择写回，开始新的一轮。"""
        plan = state["plan"]
        if plan is None:
            return _error("no_plan", "进入澄清等待时没有澄清计划")
        choice = interrupt(
            {
                "turn_id": state["turn_id"],
                "priority": plan.priority,
                "clarification": plan.clarification.model_dump(),
            }
        )
        fresh: Update = {
            "turn_id": str(uuid.uuid4()),
            "resumed_from": state["turn_id"],
            "asked_at": datetime.now(tz=state["asked_at"].tzinfo),
            "timings": {},
            "steps": [],
            "llm_attempts": 0,
            "retry": None,
            "status": None,
            "refuse_reason": None,
            "error_code": None,
            "detail": None,
            "decision": None,
            "violations": [],
            "plan": None,
            "follow_kind": None,
            "patch": None,
            "template": None,
            "rule_miss": None,
        }
        try:
            members = plan.clarification.option_members
            if str(choice) not in members:
                raise clarify.ClarifyChoiceError(f"{choice} 不在选项 {members} 内")
            picked = plan.clarification.options[members.index(str(choice))]
            fresh["clarified"] = [
                *state.get("clarified", []),
                f"{plan.clarification.question} 用户选择：{picked}",
            ]
            if plan.resume == "narrow":
                cs = clarify.apply_choice_to_candidates(state["cs"], plan, str(choice))
                return fresh | {"cs": cs}
            intent = clarify.apply_choice_to_intent(
                state["intent"], plan, str(choice), state["resolved"], self._d.index
            )
        except clarify.ClarifyChoiceError as exc:
            return fresh | _error("invalid_choice", str(exc))
        return fresh | {"decision": Decision(kind="answer", intent=intent)}

    # ------------------------------------------------------------ 路由

    @staticmethod
    def _terminal(state: TurnState) -> bool:
        return state.get("status") in ("refused", "error")

    def _after_precheck(self, state: TurnState) -> str:
        if self._terminal(state):
            return "trace"
        if state.get("plan") is not None:
            return "clarify_emit"
        return "rules" if state.get("previous") is None else "follow_up"

    def _after_rules(self, state: TurnState) -> str:
        return "validate" if state.get("decision") is not None else "llm"

    def _after_llm(self, state: TurnState) -> str:
        if self._terminal(state):
            return "trace"
        if state.get("retry") is not None:
            return "llm"
        decision = state["decision"]
        if decision is not None and decision.kind == "clarify":
            return "clarify_emit"
        return "validate"

    def _after_follow_up(self, state: TurnState) -> str:
        if self._terminal(state):
            return "trace"
        if state.get("plan") is not None:
            return "clarify_emit"
        if state.get("retry") is not None:
            return "follow_up"
        return "validate" if state.get("decision") is not None else "map"

    def _generator(self, state: TurnState) -> str:
        """重生成回到产出意图的那个节点。"""
        return "llm" if state.get("previous") is None else "follow_up"

    def _after_validate(self, state: TurnState) -> str:
        if self._terminal(state):
            return "trace"
        if state.get("plan") is not None:
            return "clarify_emit"
        if state.get("retry") is not None:
            return self._generator(state)
        return "compile"

    def _after_compile(self, state: TurnState) -> str:
        if self._terminal(state):
            return "trace"
        if state.get("retry") is not None:
            return self._generator(state)
        return "execute"

    def _after_execute(self, state: TurnState) -> str:
        return "trace" if self._terminal(state) else "check"

    def _after_trace(self, state: TurnState) -> str:
        return "clarify_wait" if state.get("status") == "clarified" else END

    def _after_wait(self, state: TurnState) -> str:
        if self._terminal(state):
            return "trace"
        if state.get("decision") is not None:
            return "validate"
        return "precheck"
