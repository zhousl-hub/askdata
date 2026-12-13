"""留痕与会话写入，依据 spec/03-contracts.md 7.2、7.3。

每轮必写，包括 refused、clarified 与 error。同一个 turn_id 重复写入（重生成、超时补写）
以 upsert 覆盖，不产生新行。会话表只在 answered 时更新上一轮意图。
脱敏（03 第八章）属于 T20，目前问题文本按原文写入。
"""

import json
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from askdata.graph.state import TurnState
from askdata.graph.steps import llm_totals, to_records
from askdata.mapping.candidates import CandidateSet
from askdata.security.context import SecurityContext


def _default(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, date | datetime):
        return obj.isoformat()
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, set | frozenset):
        return sorted(obj, key=str)
    raise TypeError(f"留痕里出现无法序列化的类型：{type(obj).__name__}")


def to_json(obj: Any) -> str:
    return json.dumps(obj, default=_default, ensure_ascii=False)


def _candidates(
    cs: CandidateSet | None, state: TurnState, sec: SecurityContext | None
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if cs is not None:
        out |= {
            "line": cs.decision.line,
            "line_rule": cs.decision.rule,
            "metrics": [(c.name, round(c.score, 3), c.via) for c in cs.metrics],
            "dimensions": [(c.name, round(c.score, 3), c.via) for c in cs.dimensions],
            "values": [(v.dimension, v.value, v.surface, v.negated) for v in cs.values],
            "ambiguities": [(a.kind, a.term, list(a.candidates)) for a in cs.ambiguities],
            "degraded": list(cs.degraded),
            "truncated": cs.truncated,
            "members_before_cap": cs.members_before_cap,
            "dropped_invisible": cs.dropped_invisible,
            "denied_terms": list(cs.denied_terms),
            "map_timings_ms": cs.timings_ms,
        }
    if (scope := state.get("scope")) is not None:
        out["enum_scope"] = {
            "lines": list(scope.lines),
            "metrics": len(scope.metrics),
            "dimensions": len(scope.dimensions),
            "truncated": scope.truncated,
            "members_before_cap": scope.members_before_cap,
        }
    if sec is not None:
        out["security"] = {
            "group": sec.group,
            "row_conditions": [
                {"line": c.line, "dimension": c.dimension, "values": list(c.values)}
                for c in sec.row_conditions
            ],
        }
    if state.get("masked"):
        out["masked"] = state["masked"]
    if state.get("rule_miss"):
        out["rule_miss"] = state["rule_miss"]
    if state.get("template"):
        out["rule_template"] = state["template"]
    if state.get("follow_kind"):
        out["follow_up"] = {"kind": state["follow_kind"]}
        if (patch := state.get("patch")) is not None:
            out["follow_up"]["patch"] = patch.model_dump(mode="json", exclude_none=True)
    if (answer := state.get("answer")) is not None:
        # 回答的形态与提示类别。结论文字与数值不留：运营回放看不到用户的结果数值
        out["answer_meta"] = {
            "shape": answer.shape,
            "chart": answer.chart.kind,
            "findings": [f.kind for f in state.get("findings", [])],
        }
    if (plan := state.get("plan")) is not None:
        out["clarify_priority"] = plan.priority
    if state.get("violations"):
        out["violations"] = [
            {"rule": v.rule, "action": v.action.value, "message": v.message}
            for v in state["violations"]
        ]
    return out


async def write_trace(
    pool: AsyncConnectionPool,
    state: TurnState,
    contract_version: str,
    security: SecurityContext | None = None,
) -> None:
    cs = state.get("cs")
    decision = state.get("decision")
    steps = state.get("steps", [])
    llm_calls = [s for s in steps if s.kind == "llm"]
    result = state.get("result")
    compiled = state.get("compiled")
    intent = state.get("intent")
    line = (cs.decision.line if cs is not None else None) or (intent.line if intent else None)
    totals = llm_totals(steps)
    async with pool.connection() as conn:
        await conn.execute(
            """
            INSERT INTO qa_trace (
                turn_id, conversation_id, user_id, asked_at, question, business_line,
                contract_version, prompt_version, model, parser, candidates, decision,
                resolved_time, compiled_query, expanded_sql, row_count, truncated,
                suppressed_rows, result_fingerprint, status, refuse_reason, error_code,
                latency_ms, llm_tokens, evidence, ticket, resumed_from, detail, steps
            ) VALUES (
                %(turn_id)s, %(conversation_id)s, %(user_id)s, %(asked_at)s, %(question)s,
                %(line)s, %(contract_version)s, %(prompt_version)s, %(model)s, %(parser)s,
                %(candidates)s::jsonb, %(decision)s::jsonb, %(resolved)s::jsonb,
                %(compiled)s::jsonb, %(sql)s, %(row_count)s, %(truncated)s, %(suppressed)s,
                %(fingerprint)s, %(status)s, %(refuse_reason)s, %(error_code)s,
                %(latency)s::jsonb, %(llm_tokens)s::jsonb, %(evidence)s::jsonb,
                %(ticket)s, %(resumed_from)s, %(detail)s, %(steps)s::jsonb
            )
            ON CONFLICT (turn_id) DO UPDATE SET
                business_line = EXCLUDED.business_line, parser = EXCLUDED.parser,
                candidates = EXCLUDED.candidates, decision = EXCLUDED.decision,
                resolved_time = EXCLUDED.resolved_time, compiled_query = EXCLUDED.compiled_query,
                expanded_sql = EXCLUDED.expanded_sql, row_count = EXCLUDED.row_count,
                truncated = EXCLUDED.truncated, suppressed_rows = EXCLUDED.suppressed_rows,
                result_fingerprint = EXCLUDED.result_fingerprint, status = EXCLUDED.status,
                refuse_reason = EXCLUDED.refuse_reason, error_code = EXCLUDED.error_code,
                latency_ms = EXCLUDED.latency_ms, llm_tokens = EXCLUDED.llm_tokens,
                model = EXCLUDED.model, prompt_version = EXCLUDED.prompt_version,
                evidence = EXCLUDED.evidence, detail = EXCLUDED.detail,
                steps = EXCLUDED.steps
            """,
            {
                "turn_id": state["turn_id"],
                "conversation_id": state["conversation_id"],
                "user_id": state["user_id"],
                "asked_at": state["asked_at"],
                "question": state["question"],
                "line": line,
                "contract_version": contract_version,
                "prompt_version": llm_calls[-1].data["prompt_version"] if llm_calls else "n/a",
                "model": llm_calls[-1].data["model"] if llm_calls else None,
                "parser": state.get("parser", "rule"),
                "candidates": to_json(_candidates(cs, state, security)),
                "decision": to_json(decision) if decision is not None else "{}",
                "resolved": to_json(state["resolved"]) if "resolved" in state else None,
                "compiled": to_json(compiled) if compiled is not None else None,
                "sql": compiled.sql if compiled is not None else None,
                "row_count": result.total if result is not None else None,
                "truncated": result.truncated if result is not None else None,
                "suppressed": result.suppressed_rows if result is not None else None,
                "fingerprint": result.fingerprint if result is not None else None,
                "status": state["status"],
                "refuse_reason": state.get("refuse_reason"),
                "error_code": state.get("error_code"),
                "latency": to_json(state.get("timings", {})),
                "llm_tokens": to_json(totals) if totals is not None else None,
                "evidence": to_json(state["evidence"]) if "evidence" in state else None,
                "ticket": state["ticket"],
                "resumed_from": state.get("resumed_from"),
                "detail": state.get("detail"),
                "steps": to_json(to_records(state["turn_id"], steps)),
            },
        )
        if state["status"] == "answered" and intent is not None:
            await conn.execute(
                """
                UPDATE qa_conversation
                SET business_line = %s, last_intent = %s::jsonb, last_turn_id = %s,
                    updated_at = now()
                WHERE conversation_id = %s
                """,
                (intent.line, to_json(intent), state["turn_id"], state["conversation_id"]),
            )
