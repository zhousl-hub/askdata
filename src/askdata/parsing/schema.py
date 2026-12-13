"""动态 JSON Schema：把 Decision 的结构按本轮候选收窄成枚举。

依据 spec/03-contracts.md 第五章与 spec/modules/M3-意图决策.md。结构本身取自 `Decision`
的 pydantic 定义，不手写第二份；这里只做两件事：

1. 严格化：所有属性都列为必填（可空的字段用 null 表达），去掉 default 与 title。
2. 收窄：业务线、指标、维度、过滤与排序的成员、澄清选项，一律换成本轮候选的 enum。
   没有候选的位置不留自由文本的出口（如没有维度候选时 dimensions 的 maxItems 为 0）。

模型的拒答原因只开放它能判断的七类；V03b、V05、V06 对应的三类由代码校验产生。
"""

from dataclasses import dataclass
from typing import Any

from askdata.contract.index import ContractIndex
from askdata.contract.models import BusinessLine
from askdata.intent.models import Decision
from askdata.mapping.candidates import CandidateSet

MODEL_REFUSE_REASONS = (
    "metric_not_registered",
    "cross_line_merge",
    "needs_attribution",
    "needs_forecast",
    "model_performance_eval",
    "detail_export",
    "out_of_scope",
)


class SchemaError(Exception):
    """候选不足以构造 Schema。上游应在调用模型之前就已经拒答或澄清。"""


@dataclass(frozen=True)
class SchemaScope:
    """本轮 Schema 的白名单，同时是提示词成员卡片与输出核对的依据。"""

    lines: tuple[BusinessLine, ...]
    metrics: tuple[str, ...]
    dimensions: tuple[str, ...]
    # 成员名 -> 合同标题，澄清选项文本只能取自这里
    titles: dict[str, str]
    # 截断前的候选成员总数与是否截断，进留痕
    members_before_cap: int
    truncated: bool


def build_scope(cs: CandidateSet, index: ContractIndex) -> SchemaScope:
    if not cs.metrics:
        # 没有任何候选指标：不可能给出答案，Schema 只允许拒答，由模型判断拒答原因
        return SchemaScope(
            lines=tuple(ln.line for ln in index.contract.lines),
            metrics=(),
            dimensions=(),
            titles={},
            members_before_cap=cs.members_before_cap,
            truncated=cs.truncated,
        )
    lines: tuple[BusinessLine, ...]
    if cs.decision.line is not None:
        lines = (cs.decision.line,)
    else:
        lines = tuple(sorted({c.line for c in cs.metrics}))
    metrics = tuple(dict.fromkeys(c.name for c in cs.metrics if c.line in lines))
    dimensions = tuple(dict.fromkeys(c.name for c in cs.dimensions if c.line in lines))
    if not metrics:
        raise SchemaError(f"业务线 {lines} 下没有候选指标")
    titles: dict[str, str] = {}
    for c in cs.metrics:
        if c.line in lines:
            titles[c.name] = index.measures[c.name].title
    for c in cs.dimensions:
        if c.line in lines:
            titles[c.name] = index.dimensions[(c.line, c.name)].title
    return SchemaScope(
        lines=lines,
        metrics=metrics,
        dimensions=dimensions,
        titles=titles,
        members_before_cap=cs.members_before_cap,
        truncated=cs.truncated,
    )


def enum_of(values: tuple[str, ...]) -> dict[str, Any]:
    return {"type": "string", "enum": list(values)}


def members_array(
    schema: dict[str, Any], names: tuple[str, ...], *, min_items: int | None = None
) -> None:
    """把数组的 items 收窄成 enum；没有可选成员时数组只能为空。"""
    schema["items"] = enum_of(names) if names else {"type": "string"}
    if not names:
        schema["maxItems"] = 0
        schema.pop("minItems", None)
    elif min_items is not None:
        schema["minItems"] = min_items


def strictify(node: Any) -> None:
    """所有属性必填，去掉 default 与 title；对象与数组递归处理。"""
    if isinstance(node, dict):
        node.pop("default", None)
        node.pop("title", None)
        node.pop("description", None)
        props = node.get("properties")
        if isinstance(props, dict):
            node["required"] = list(props)
            for sub in props.values():
                strictify(sub)
        for key in ("anyOf", "oneOf"):
            for sub in node.get(key, []):
                strictify(sub)
        if "items" in node:
            strictify(node["items"])
        for sub in node.get("$defs", {}).values():
            strictify(sub)


def _refuse_only(schema: dict[str, Any]) -> dict[str, Any]:
    props = schema["properties"]
    props["kind"] = {"type": "string", "enum": ["refuse"]}
    props["intent"] = {"type": "null"}
    props["clarification"] = {"type": "null"}
    props["refuse_reason"] = enum_of(MODEL_REFUSE_REASONS)
    schema.pop("$defs", None)
    strictify(schema)
    return schema


def build_schema(scope: SchemaScope) -> dict[str, Any]:
    schema = Decision.model_json_schema()
    if not scope.metrics:
        return _refuse_only(schema)
    defs = schema["$defs"]
    members = tuple(dict.fromkeys((*scope.metrics, *scope.dimensions)))

    intent = defs["QueryIntent"]["properties"]
    intent["line"] = enum_of(scope.lines)
    members_array(intent["metrics"], scope.metrics)
    members_array(intent["dimensions"], scope.dimensions)

    # 过滤只能落在候选维度上；没有候选维度时不允许出现过滤
    if scope.dimensions:
        defs["Filter"]["properties"]["member"] = enum_of(scope.dimensions)
    else:
        intent["filters"]["maxItems"] = 0
    # 没有维度、没有过滤时，模型倾向于填 null 而不是空数组：明确允许，由 QueryIntent 统一成空列表
    for key in ("dimensions", "filters"):
        intent[key] = {"anyOf": [intent[key], {"type": "null"}]}
    defs["Order"]["properties"]["member"] = enum_of(members)

    clarification = defs["Clarification"]["properties"]
    members_array(clarification["option_members"], members)
    # 选项文本只能取自候选成员的合同标题
    titles = tuple(dict.fromkeys(scope.titles[m] for m in members))
    clarification["options"]["items"] = enum_of(titles)

    schema["properties"]["refuse_reason"] = {
        "anyOf": [enum_of(MODEL_REFUSE_REASONS), {"type": "null"}]
    }
    # 时间范围的两种形态用 anyOf 表达，kind 是区分字段，必须出现
    time_props = defs["TimeSpec"]["properties"]
    time_props["range"] = {
        "anyOf": [{"$ref": "#/$defs/RelativeRange"}, {"$ref": "#/$defs/AbsoluteRange"}]
    }
    strictify(schema)
    return schema
