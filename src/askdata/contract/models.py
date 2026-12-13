"""语义合同的类型化模型。

依据 spec/03-contracts.md 第一章。合同是 git 仓库里的类型化度量与维度定义，
由 Agent 进程内的编译器直接消费，不依赖任何外部语义层产品。

核心约束写在类型里而不是靠约定：

1. 度量只有 sum / count / count_distinct / ratio / 具名函数五种，合同里不存在 SQL 公式字符串。
   列名只能是标识符，过滤只能是「列 比较符 字面量」。
2. 分量里的字面量不允许出现引号、括号、分号，从类型上堵死 SQL 片段。
3. 成员的业务线由所在文件决定，文件里不允许写别的业务线的成员。
"""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

# 标识符：小写字母开头，只含小写字母、数字、下划线。列名、表名、成员名都用它，
# 一个能写出 `sum(a)/sum(b)` 的字段在这里直接校验失败
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$")]
# 字面量文本：字母、数字、中文与少量安全符号。不允许引号、括号、分号、空白
LiteralText = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_\-+.%\u4e00-\u9fff]+$")]
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

BusinessLine = Literal["auto_finance", "parts_credit"]
TimeSemantics = Literal["point_in_time", "period", "cohort"]
CompareKind = Literal["yoy", "mom", "pop"]
FilterOp = Literal["=", "!=", ">", ">=", "<", "<="]
MeasureType = Literal["sum", "count", "count_distinct", "ratio", "function"]
Aggregation = Literal["sum", "count", "count_distinct"]
TableKind = Literal["fact", "dim"]
# 度量的展示单位。yuan 金额（元），count 计数（需 unit_label，如「笔」），percent 比率（存小数，
# 展示为百分数），multiple 倍数（如用量偏离度 1.2 表示 1.2 倍），days 天数
Unit = Literal["yuan", "count", "percent", "multiple", "days"]

# 相对时间词表。意图模型（T06）与时间解析器（T07）复用这一份，不另建
RelativeToken = Literal[
    "today",
    "yesterday",
    "this_week",
    "last_week",
    "week_before_last",
    "this_month",
    "last_month",
    "month_before_last",
    "this_quarter",
    "last_quarter",
    "this_year",
    "last_year",
    "year_to_date",
    "last_n_days",
    "last_n_months",
]

# 具名函数登记：函数名 -> 它需要的分量名。函数实现在代码里注册（T08），合同只登记名字与分量
NAMED_FUNCTIONS: dict[str, tuple[str, ...]] = {
    "dso": ("ending_balance", "period_amount"),
}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FixedFilter(Strict):
    """分量上的固定过滤：列 比较符 字面量。不是 SQL 片段，编译器按结构展开。"""

    column: Identifier
    op: FilterOp
    value: int | float | LiteralText


class Component(Strict):
    """度量的一个分量。ratio 有两个，其余类型各有一个。"""

    agg: Aggregation
    column: Identifier | None = None
    filters: tuple[FixedFilter, ...] = ()

    @model_validator(mode="after")
    def _check_column(self) -> Self:
        if self.agg == "count" and self.column is not None:
            raise ValueError("count 统计记录数，不应指定列")
        if self.agg != "count" and self.column is None:
            raise ValueError(f"{self.agg} 必须指定列")
        return self


class DefaultTime(Strict):
    """用户没说时间时的合同默认值，回答里必须明示。"""

    token: RelativeToken
    n: int | None = Field(default=None, ge=1, le=366)

    @model_validator(mode="after")
    def _check_n(self) -> Self:
        needs_n = self.token in ("last_n_days", "last_n_months")
        if needs_n != (self.n is not None):
            raise ValueError("只有 last_n_days / last_n_months 需要且必须给 n")
        # 近 N 天最多一年，近 N 个月最多三年
        if self.token == "last_n_months" and self.n is not None and self.n > 36:
            raise ValueError("last_n_months 的 n 不能超过 36")
        return self


class CohortDimension(Strict):
    """队列维度与账龄维度的名字对。"""

    cohort: Identifier
    age: Identifier


class Measure(Strict):
    """指标。字段与 03-contracts.md 1.1 的 meta 表一一对应。"""

    code: Annotated[str, StringConstraints(pattern=r"^[AB]\d{2}$")]
    name: Identifier
    line: BusinessLine
    title: NonBlank
    description: NonBlank
    unit: Unit
    # 计数类的量词（笔、户、家……），其余单位不允许写
    unit_label: NonBlank | None = None
    type: MeasureType
    table: Identifier
    # sum / count / count_distinct 用 component；ratio 用 numerator 与 denominator；
    # 具名函数用 function 与 components
    component: Component | None = None
    numerator: Component | None = None
    denominator: Component | None = None
    function: Identifier | None = None
    components: dict[Identifier, Component] | None = None
    aliases: tuple[NonBlank, ...] = Field(min_length=1)
    owner: NonBlank
    time_semantics: TimeSemantics
    time_dimension: Identifier
    # 时间列的最细粒度。月快照表的时间列只有月初一个值，按日分组没有意义，
    # 时点类度量按比它粗的粒度分组还会把多个月末余额相加
    time_grain: Literal["day", "month"]
    default_time: DefaultTime
    max_range_days: int = Field(gt=0, le=3660)
    compare: tuple[CompareKind, ...] = ()
    cohort_dimension: CohortDimension | None = None
    # 时点类度量对应的队列版本：口径相同（如都是 M3+）、观察方式不同。
    # 用户同时点名队列与账龄两个轴时说的是队列版本。
    # 不放进 ambiguous_with，因为那会让模型在没有歧义时也去澄清
    cohort_variant: Identifier | None = None
    subject_count_measure: Identifier
    ambiguous_with: tuple[Identifier, ...] = ()
    cross_line_homonym: tuple[NonBlank, ...] = ()

    @model_validator(mode="after")
    def _check_shape(self) -> Self:
        if (self.unit == "count") != (self.unit_label is not None):
            raise ValueError("计数类度量必须且只有计数类度量写 unit_label")
        if self.type in ("sum", "count", "count_distinct"):
            if self.component is None or self.component.agg != self.type:
                raise ValueError(f"{self.type} 度量必须有且只有一个同类型的 component")
            if self.numerator or self.denominator or self.function or self.components:
                raise ValueError(f"{self.type} 度量不能带 ratio 或函数字段")
        elif self.type == "ratio":
            if self.numerator is None or self.denominator is None:
                raise ValueError("ratio 必须声明 numerator 与 denominator")
            for part in (self.numerator, self.denominator):
                if part.agg == "count_distinct":
                    raise ValueError("ratio 的分量只能是 sum 或 count")
            if self.component or self.function or self.components:
                raise ValueError("ratio 不能带 component 或函数字段")
        else:
            if self.function is None or not self.components:
                raise ValueError("具名函数必须声明 function 与 components")
            if self.component or self.numerator or self.denominator:
                raise ValueError("具名函数不能带 component 或 ratio 字段")
        return self


class DimensionColumn(Strict):
    """维度在某张事实表上的取法：直接取事实表的列，或经一条已声明的关联取维表的列。"""

    join: Identifier | None = None
    column: Identifier


class ValueSource(Strict):
    """维度值词典的刷新来源（T11）。高基数维度留空，只走向量召回。"""

    table: Identifier
    column: Identifier


class Dimension(Strict):
    name: Identifier
    line: BusinessLine
    title: NonBlank
    description: NonBlank
    aliases: tuple[NonBlank, ...] = Field(min_length=1)
    # 事实表名 -> 取法。字符串写法等价于直接取该表同名列
    columns: dict[Identifier, DimensionColumn]
    role: Literal["cohort", "age"] | None = None
    # individual：分组结果等同个体，最小聚合粒度下不可展示，必须拒答而不是返回被抑制的空表
    grain: Literal["aggregate", "individual"] = "aggregate"
    value_source: ValueSource | None = None
    value_labels: dict[str, NonBlank] = {}

    @model_validator(mode="before")
    @classmethod
    def _expand_shorthand(cls, data: object) -> object:
        if isinstance(data, dict) and isinstance(data.get("columns"), dict):
            expanded = {
                table: {"column": spec} if isinstance(spec, str) else spec
                for table, spec in data["columns"].items()
            }
            return {**data, "columns": expanded}
        return data


class Table(Strict):
    name: Identifier
    line: BusinessLine
    kind: TableKind
    grain: NonBlank
    # 维表的主键；事实表为空
    key: Identifier | None = None
    # 事实表的主体列，对应内部主体计数度量（最小聚合粒度判定）
    subject_column: Identifier | None = None

    @model_validator(mode="after")
    def _check_kind(self) -> Self:
        if self.kind == "dim" and self.key is None:
            raise ValueError("维表必须声明主键 key")
        if self.kind == "fact" and self.subject_column is None:
            raise ValueError("事实表必须声明 subject_column")
        if self.kind == "dim" and self.subject_column is not None:
            raise ValueError("维表不应声明 subject_column")
        return self


class Join(Strict):
    """多对一关联：事实表的外键指向维表主键。至多一跳，所以源只能是事实表、目标只能是维表。"""

    name: Identifier
    line: BusinessLine
    fact_tables: tuple[Identifier, ...] = Field(min_length=1)
    key: Identifier
    to_table: Identifier
    to_key: Identifier


class SubjectCount(Strict):
    """内部主体计数度量，每张事实表一个。由校验 V09 自动补入查询，不进白名单，模型选不到。"""

    name: Identifier
    line: BusinessLine
    table: Identifier
    column: Identifier


class LineContract(Strict):
    line: BusinessLine
    # 业务线的中文名与用户明示业务线的说法，M2 业务线判定用
    title: NonBlank
    aliases: tuple[NonBlank, ...] = Field(min_length=1)
    tables: tuple[Table, ...]
    joins: tuple[Join, ...]
    dimensions: tuple[Dimension, ...]
    measures: tuple[Measure, ...]
    subject_counts: tuple[SubjectCount, ...]


class RowScope(Strict):
    """行级范围：该组用户在某业务线的某个维度上只能看到自己的取值。

    取值来自用户的数据属性（身份系统给出），合同只声明用哪个属性，不写死具体取值。
    """

    line: BusinessLine
    dimension: Identifier
    attribute: Identifier


class Group(Strict):
    """权限组。可见成员 = 可访问业务线的全部成员减去列级拒绝项。"""

    name: Identifier
    title: NonBlank
    lines: tuple[BusinessLine, ...] = Field(min_length=1)
    # 列级拒绝：度量名；维度写成「业务线.维度名」
    deny_measures: tuple[Identifier, ...] = ()
    deny_dimensions: tuple[str, ...] = ()
    row_scope: tuple[RowScope, ...] = ()


class Policy(Strict):
    """合同声明的权限策略，由 compile_query 强制执行，全系统只有这一份。"""

    groups: tuple[Group, ...] = Field(min_length=1)

    def group(self, name: str) -> Group:
        for g in self.groups:
            if g.name == name:
                return g
        raise KeyError(name)


class Contract(Strict):
    """加载并通过检查的完整合同。"""

    version: NonBlank
    content_hash: NonBlank
    lines: tuple[LineContract, ...]
    policy: Policy

    def line(self, line: BusinessLine) -> LineContract:
        for item in self.lines:
            if item.line == line:
                return item
        raise KeyError(line)

    @property
    def measures(self) -> tuple[Measure, ...]:
        return tuple(m for item in self.lines for m in item.measures)

    @property
    def dimensions(self) -> tuple[Dimension, ...]:
        return tuple(d for item in self.lines for d in item.dimensions)

    @property
    def tables(self) -> tuple[Table, ...]:
        return tuple(t for item in self.lines for t in item.tables)

    @property
    def subject_counts(self) -> tuple[SubjectCount, ...]:
        return tuple(s for item in self.lines for s in item.subject_counts)
