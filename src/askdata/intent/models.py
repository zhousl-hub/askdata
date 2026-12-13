"""查询意图与决定的数据对象，依据 spec/03-contracts.md 第二章。

意图是模型唯一允许产出的查询表达。这里只定义结构与形状约束；名字是否在白名单、
时间语义是否匹配等依赖合同的规则由 validate.py 的 V01-V10 负责。

意图里的成员一律写合同里的短名（如 `fpd30_rate`），业务线由 `line` 字段给出。
度量名全局唯一，维度名在业务线内唯一，所以短名加业务线足以定位成员。
"""

from datetime import date
from typing import Annotated, Literal, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from askdata.contract.models import (
    BusinessLine,
    CompareKind,
    DefaultTime,
    Identifier,
    NonBlank,
    TimeSemantics,
)

Granularity = Literal["day", "week", "month", "quarter", "year"]
IntentFilterOp = Literal["equals", "notEquals", "gt", "gte", "lt", "lte", "inDateRange"]
# 粒度由细到粗，供「分组不得细于时间列粒度」之类的比较
GRANULARITY_RANK: dict[str, int] = {"day": 0, "week": 1, "month": 2, "quarter": 3, "year": 4}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RelativeRange(DefaultTime):
    """相对时间。词表与 n 的约束与合同的默认时间同源，不另建一份。"""

    kind: Literal["relative"] = "relative"


class AbsoluteRange(Strict):
    kind: Literal["absolute"] = "absolute"
    start: date
    end: date

    @model_validator(mode="after")
    def _check_order(self) -> Self:
        if self.start > self.end:
            raise ValueError("start 不能晚于 end")
        return self


class TimeSpec(Strict):
    range: Annotated[RelativeRange | AbsoluteRange, Field(discriminator="kind")]
    granularity: Granularity | None = None


class Filter(Strict):
    """对维度的过滤。`equals` 带多个值表示「属于其中之一」。"""

    member: Identifier
    op: IntentFilterOp
    values: list[str] = Field(min_length=1, max_length=20)


class Order(Strict):
    member: Identifier
    direction: Literal["asc", "desc"]


def _null_as_empty(value: object) -> object:
    """模型用 null 表示「没有」：维度与过滤的 Schema 明确允许 null，这里统一成空列表。"""
    return [] if value is None else value


class QueryIntent(Strict):
    line: BusinessLine
    metrics: list[Identifier] = Field(min_length=1, max_length=3)
    dimensions: Annotated[list[Identifier], BeforeValidator(_null_as_empty)] = Field(
        default_factory=list, max_length=2
    )
    # 为空时由代码填入度量的 default_time
    time: TimeSpec | None = None
    filters: Annotated[list[Filter], BeforeValidator(_null_as_empty)] = Field(
        default_factory=list, max_length=5
    )
    compare: CompareKind | None = None
    order: Order | None = None
    limit: int = Field(default=100, ge=1, le=100)

    @model_validator(mode="after")
    def _no_duplicates(self) -> Self:
        if len(set(self.metrics)) != len(self.metrics):
            raise ValueError("metrics 中有重复成员")
        if len(set(self.dimensions)) != len(self.dimensions):
            raise ValueError("dimensions 中有重复成员")
        return self


class ResolvedTime(Strict):
    """时间解析器的输出（03 的 2.5 节）。一律是绝对闭区间，下游不再做时间算术。"""

    start: date
    end: date
    granularity: Granularity | None = None
    semantics: TimeSemantics
    # user_explicit 用户明说；contract_default 取合同默认，回答里要提示「按默认口径」
    source: Literal["user_explicit", "contract_default"]

    @model_validator(mode="after")
    def _check_order(self) -> Self:
        if self.start > self.end:
            raise ValueError("start 不能晚于 end")
        return self


ClarifyTarget = Literal["business_line", "metric", "dimension", "value", "time"]

RefuseReason = Literal[
    "metric_not_registered",  # 指标未登记
    "cross_line_merge",  # 要求跨业务线合并，分母不可加
    "needs_attribution",  # 归因、根因
    "needs_forecast",  # 预测
    "model_performance_eval",  # 评分卡、策略效果评估
    "detail_export",  # 客户级、借据级、经销商级明细或名单
    "out_of_scope",  # 其他超出范围
    "metrics_not_combinable",  # 指标不在同一张事实表或时间语义不同，不能放进一次查询
    "compare_not_supported",  # 指标没有登记该对比
    "range_too_long",  # 时间跨度超过指标登记的上限
    "clarify_exhausted",  # 同一轮对话澄清两次后仍不能确定
    "no_permission",  # 点名了无权使用的成员或取值，由代码产生，不开放给模型
]


class Clarification(Strict):
    target: ClarifyTarget
    question: NonBlank
    # 选项文本来自合同成员标题，option_members 与之一一对应，用户的选择能被代码直接写回意图
    options: list[NonBlank] = Field(min_length=2, max_length=4)
    option_members: list[Identifier] = Field(min_length=2, max_length=4)

    @model_validator(mode="after")
    def _aligned(self) -> Self:
        if len(self.options) != len(self.option_members):
            raise ValueError("options 与 option_members 必须一一对应")
        return self


class Decision(Strict):
    """模型的唯一输出契约。规则解析器产出同一结构，下游不区分来源。"""

    kind: Literal["answer", "clarify", "refuse"]
    intent: QueryIntent | None = None
    clarification: Clarification | None = None
    refuse_reason: RefuseReason | None = None

    @model_validator(mode="after")
    def _matches_kind(self) -> Self:
        expected = {
            "answer": ("intent",),
            "clarify": ("clarification",),
            "refuse": ("refuse_reason",),
        }[self.kind]
        for name in ("intent", "clarification", "refuse_reason"):
            present = getattr(self, name) is not None
            if present != (name in expected):
                raise ValueError(
                    f"kind={self.kind} 时 {name} {'必须' if name in expected else '不应'}给出"
                )
        return self


# ---------------------------------------------------------------------------
# 多轮追问：意图补丁（03 第 2.3 节）
# ---------------------------------------------------------------------------

PatchPath = Literal["line", "metrics", "dimensions", "filters", "time", "compare", "order", "limit"]


class PatchOp(Strict):
    """对上一轮意图的一处修改。path 指向意图字段，op 为 replace、add、remove。

    载荷放在与 path 对应的字段里，其余字段为空：metrics、dimensions 用 member；filters 的
    add 与 replace 用 filter，remove 用 member（维度名，删除该维度上的全部过滤）；
    time、compare、order、limit、line 的 replace 各用同名字段，remove 无载荷。
    """

    op: Literal["replace", "add", "remove"]
    path: PatchPath
    member: Identifier | None = None
    filter: Filter | None = None
    time: TimeSpec | None = None
    compare: CompareKind | None = None
    order: Order | None = None
    limit: int | None = Field(default=None, ge=1, le=100)
    line: BusinessLine | None = None


class FollowUp(Strict):
    """追问时模型的唯一输出契约。patch 修改上一轮意图，new_question 表示问的是独立的新问题。"""

    kind: Literal["patch", "new_question", "clarify", "refuse"]
    ops: list[PatchOp] = Field(default_factory=list, max_length=6)
    clarification: Clarification | None = None
    refuse_reason: RefuseReason | None = None

    @model_validator(mode="after")
    def _matches_kind(self) -> Self:
        if self.kind == "patch" and not self.ops:
            raise ValueError("kind=patch 时 ops 不能为空")
        if self.kind != "patch" and self.ops:
            raise ValueError(f"kind={self.kind} 时 ops 必须为空")
        if (self.kind == "clarify") != (self.clarification is not None):
            raise ValueError("clarification 只在 kind=clarify 时给出")
        if (self.kind == "refuse") != (self.refuse_reason is not None):
            raise ValueError("refuse_reason 只在 kind=refuse 时给出")
        return self


class IntentPatch(Strict):
    """代码在模型输出之外补上基线轮次后的完整补丁。base_turn_id 不让模型生成。"""

    base_turn_id: str | None
    ops: list[PatchOp] = Field(min_length=1, max_length=6)


class PreviousTurn(Strict):
    """同一会话上一轮已解析的意图，多轮追问的基线。"""

    turn_id: str
    line: BusinessLine
    intent: QueryIntent
