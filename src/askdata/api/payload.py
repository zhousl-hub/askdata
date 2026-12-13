"""把一轮的结果整理成对外的 JSON，依据 spec/03-contracts.md 4.1。

对外只给用户能读懂、也该看到的东西：结论、表与图、澄清选项、拒答原因、依据。
错误只给固定的错误码与文案，不外发异常内容、数仓细节或堆栈。
"""

import dataclasses
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Any

from askdata.answer.compose import Answer
from askdata.answer.evidence import Evidence
from askdata.graph.runner import TurnResult

# 拒答原因的用户可读类别。detail 由代码或模型按场景生成，已是面向用户的说明
REFUSE_TITLES: dict[str, str] = {
    "metric_not_registered": "指标未登记",
    "cross_line_merge": "不能跨业务线合并",
    "needs_attribution": "暂不支持归因分析",
    "needs_forecast": "暂不支持预测",
    "model_performance_eval": "暂不支持评分卡或策略效果评估",
    "detail_export": "不支持个体或明细查询",
    "out_of_scope": "超出问数范围",
    "metrics_not_combinable": "指标不能放进同一次查询",
    "compare_not_supported": "该指标不支持这种对比",
    "range_too_long": "时间跨度过长",
    "clarify_exhausted": "仍无法确定口径",
    "no_permission": "没有权限",
}

# 错误码到文案。未登记的码一律给通用文案
ERROR_MESSAGES: dict[str, str] = {
    "masking_failed": "问题处理失败，请稍后重试",
    "end_to_end_timeout": "处理超时，请缩小范围或稍后重试",
    "dw_timeout": "查询超时，请缩小范围后重试",
    "dw_unavailable": "数据服务暂不可用，请稍后重试",
    "llm_error": "理解问题的服务暂不可用，请稍后重试",
    "llm_output_invalid": "没能理解这个问题，请换一种问法",
    "invalid_choice": "选择无效，请重新选择",
}
_GENERIC_ERROR = "系统出错了，请稍后重试"


def to_json_value(obj: Any) -> Any:
    """数据类、日期、Decimal 等转成可序列化的值。"""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_json_value(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, dict):
        return {str(k): to_json_value(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple | set | frozenset):
        return [to_json_value(v) for v in obj]
    return obj


def _answer(answer: Answer, result: TurnResult) -> dict[str, Any]:
    res = result.result
    return {
        "shape": answer.shape,
        "conclusion": [{"kind": s.kind, "text": s.text} for s in answer.conclusion],
        "chart": to_json_value(answer.chart),
        "columns": to_json_value(answer.columns),
        "rows": [[to_json_value(c) for c in row] for row in answer.rows],
        "total": None if answer.total is None else [to_json_value(c) for c in answer.total],
        "notes": list(answer.notes),
        "truncated": bool(res and res.truncated),
        "suppressed_rows": res.suppressed_rows if res else 0,
        "data_as_of": res.data_as_of.isoformat() if res and res.data_as_of else None,
    }


def evidence_json(evidence: Evidence) -> dict[str, Any]:
    out = to_json_value(evidence)
    if not isinstance(out, dict):
        raise TypeError("依据应序列化为对象")
    return out


def turn_payload(result: TurnResult, conversation_id: str) -> tuple[str, dict[str, Any]]:
    """返回 (SSE 事件名, 数据)。事件名取自 03 的 4.1：clarify、answered、refused、error。"""
    base = {
        "conversation_id": conversation_id,
        "ticket": result.ticket,
        "turn_id": result.turn_id,
        "status": result.status,
        "parser": result.parser,
    }
    if result.status == "answered" and result.answer is not None and result.evidence is not None:
        return "answered", {
            **base,
            "answer": _answer(result.answer, result),
            "evidence": evidence_json(result.evidence),
        }
    if result.status == "clarified" and result.clarification is not None:
        c = result.clarification
        return "clarify", {
            **base,
            "clarification": {
                "target": c.target,
                "question": c.question,
                "options": [
                    {"label": label, "member": member}
                    for label, member in zip(c.options, c.option_members, strict=True)
                ],
            },
        }
    if result.status == "refused":
        reason = result.refuse_reason or "out_of_scope"
        return "refused", {
            **base,
            "refusal": {
                "reason": reason,
                "title": REFUSE_TITLES.get(reason, "无法回答"),
                "message": result.detail or "",
            },
        }
    code = result.error_code or "internal"
    return "error", {
        **base,
        "error": {"code": code, "message": ERROR_MESSAGES.get(code, _GENERIC_ERROR)},
    }
