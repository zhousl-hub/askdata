"""编译产物与编译错误，依据 spec/03-contracts.md 4.2 节。"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from askdata.contract.models import BusinessLine
from askdata.intent.models import Order, ResolvedTime


class CompileErrorKind(StrEnum):
    # 名字或组合错误：交回模型重生成一次
    NAME = "name"
    # 时间语义不匹配：返回澄清，不重试
    TIME_SEMANTICS = "time_semantics"
    # 无权限：直接拒答，不重试
    PERMISSION = "permission"
    # 合同允许但当前编译器不支持的形状：按 error 终止
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class CompileError:
    kind: CompileErrorKind
    message: str
    members: tuple[str, ...] = ()


@dataclass(frozen=True)
class JoinSpec:
    name: str
    to_table: str
    key: str
    to_key: str


@dataclass(frozen=True)
class SelectColumn:
    alias: str
    role: Literal["dimension", "time_bucket", "component", "subject_count"]
    # 维度名、度量名或主体计数名
    member: str


@dataclass(frozen=True)
class MeasureOutput:
    """一个度量在结果里怎么得到：直接取列、分量相除，或交给具名函数。"""

    measure: str
    kind: Literal["value", "ratio", "function"]
    # value：{"value": alias}；ratio：{"numerator": alias, "denominator": alias}；
    # function：分量名到列别名
    parts: dict[str, str]
    function: str | None = None
    # 参与合计行：分量全是 sum 或 count 时，各分组的分量可以直接相加
    additive: bool = True


@dataclass(frozen=True)
class WhereSegments:
    """WHERE 的三段，缺一不可。每段是渲染后的条件文本，用于展示与留痕。"""

    time: tuple[str, ...]
    user: tuple[str, ...]
    security: tuple[str, ...]


@dataclass(frozen=True)
class CompiledQuery:
    line: BusinessLine
    fact_table: str
    joins: tuple[JoinSpec, ...]
    select: tuple[SelectColumn, ...]
    where: WhereSegments
    group_by: tuple[str, ...]
    limit: int
    sql: str
    # 渲染出的 SQL 应当引用的全部表，越界检查的基准
    tables: frozenset[str]
    outputs: tuple[MeasureOutput, ...]
    resolved: ResolvedTime
    # 时间列的最细粒度，决定区间如何落到列上，也决定具名函数用的天数
    time_grain: Literal["day", "month"]
    # 辅助查询。count_sql 在结果行数恰好等于上限时用来得到分组总数（没有分组则为 None）；
    # as_of_sql 取事实表在行级权限过滤后的最大业务时间
    count_sql: str | None
    as_of_sql: str
    # 时间分组列的别名，没有分组时为 None
    time_bucket: str | None
    # 非 SQL 可排序（比率、函数）时由 Python 排序并截断；此时 SQL 取上限行数
    python_order: Order | None
    python_limit: int
    # 对比：平移区间后编译出的同一条查询，以及两期按月对齐的月数差
    compare_kind: Literal["yoy", "mom", "pop"] | None = None
    compare_query: "CompiledQuery | None" = None
    compare_shift_months: int | None = None

    @property
    def dimension_aliases(self) -> tuple[str, ...]:
        return tuple(c.alias for c in self.select if c.role == "dimension")
