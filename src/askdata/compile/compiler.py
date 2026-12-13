"""编译器：已校验的意图加解析后的时间，编译成一条只取分量的 PostgreSQL 查询。

这是纯函数，不连数据库。它不是 SQL 生成的通用工具，而是合同的窄展开：
SQL 永远只有一种形状（取分量的分组聚合），比率、增长率、具名函数都在 post_compute 里算。
编译成功即预检通过：名字、归属、可达性、可见性、时间语义全部成立。
"""

from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from typing import Literal

from sqlglot import exp

from askdata.compile.models import (
    CompiledQuery,
    CompileError,
    CompileErrorKind,
    JoinSpec,
    MeasureOutput,
    SelectColumn,
    WhereSegments,
)
from askdata.contract.index import ContractIndex
from askdata.contract.models import (
    BusinessLine,
    Component,
    Dimension,
    DimensionColumn,
    FixedFilter,
    Join,
    Measure,
)
from askdata.intent.models import (
    GRANULARITY_RANK,
    Filter,
    Order,
    QueryIntent,
    ResolvedTime,
)
from askdata.intent.timeres import month_end, shift_for_compare
from askdata.intent.validate import check_time_semantics
from askdata.security.context import SecurityContext

# 由 Python 排序时，SQL 一次最多取回的分组数
FETCH_CAP = 1000

_OPS: dict[str, type[exp.Binary]] = {
    "=": exp.EQ,
    "!=": exp.NEQ,
    ">": exp.GT,
    ">=": exp.GTE,
    "<": exp.LT,
    "<=": exp.LTE,
}
_FILTER_OPS: dict[str, type[exp.Binary]] = {
    "equals": exp.EQ,
    "notEquals": exp.NEQ,
    "gt": exp.GT,
    "gte": exp.GTE,
    "lt": exp.LT,
    "lte": exp.LTE,
}


def _err(kind: CompileErrorKind, message: str, *members: str) -> CompileError:
    return CompileError(kind, message, members)


def _date_lit(d: date) -> exp.Expr:
    return exp.Cast(this=exp.Literal.string(d.isoformat()), to=exp.DataType.build("date"))


def _value_lit(value: int | float | str, *, numeric: bool = False) -> exp.Expr:
    if isinstance(value, bool):
        raise TypeError("合同取值不允许布尔")
    if isinstance(value, int | float):
        return exp.Literal.number(value)
    return exp.Literal.number(value) if numeric else exp.Literal.string(value)


def _and(conds: Sequence[exp.Expr]) -> exp.Expr | None:
    result: exp.Expr | None = None
    for cond in conds:
        result = cond if result is None else exp.And(this=result, expression=cond)
    return result


class _Builder:
    """一次编译的上下文：事实表、已用到的关联、表集合。"""

    def __init__(self, index: ContractIndex, line: BusinessLine, fact: str) -> None:
        self.index = index
        self.line = line
        self.fact = fact
        self.joins: dict[str, Join] = {j.name: j for j in index.contract.line(line).joins}
        self.used_joins: dict[str, JoinSpec] = {}

    def column(self, spec: DimensionColumn) -> exp.Expr:
        if spec.join is None:
            return exp.column(spec.column, table=self.fact)
        join = self.joins[spec.join]
        self.used_joins.setdefault(
            join.name, JoinSpec(join.name, join.to_table, join.key, join.to_key)
        )
        return exp.column(spec.column, table=join.to_table)

    def dim_column(self, dim: Dimension) -> exp.Expr:
        return self.column(dim.columns[self.fact])

    def fact_column(self, name: str) -> exp.Expr:
        return exp.column(name, table=self.fact)

    def fixed_filter(self, flt: FixedFilter) -> exp.Expr:
        return _OPS[flt.op](this=self.fact_column(flt.column), expression=_value_lit(flt.value))

    def aggregate(self, comp: Component) -> exp.Expr:
        if comp.agg == "count":
            inner: exp.Expr = exp.Count(this=exp.Star())
        else:
            column = self.fact_column(comp.column or "")
            inner = (
                exp.Sum(this=column)
                if comp.agg == "sum"
                else exp.Count(this=exp.Distinct(expressions=[column]))
            )
        cond = _and([self.fixed_filter(f) for f in comp.filters])
        return inner if cond is None else exp.Filter(this=inner, expression=exp.Where(this=cond))


def _measure_parts(measure: Measure) -> list[tuple[str, Component]]:
    """度量要从数仓取的分量，顺序固定。"""
    # 度量的形状由合同模型保证，缺字段在加载时就已失败
    if measure.type == "ratio" and measure.numerator and measure.denominator:
        return [("numerator", measure.numerator), ("denominator", measure.denominator)]
    if measure.type == "function" and measure.components:
        return list(measure.components.items())
    if measure.component:
        return [("value", measure.component)]
    raise ValueError(f"度量 {measure.name} 缺少分量定义")


def _filter_condition(b: _Builder, flt: Filter, dim: Dimension) -> exp.Expr:
    col = b.dim_column(dim)
    numeric = dim.role == "age"
    lits = [_value_lit(v, numeric=numeric) for v in flt.values]
    if flt.op == "inDateRange":
        return exp.Between(
            this=col,
            low=_date_lit(date.fromisoformat(flt.values[0])),
            high=_date_lit(date.fromisoformat(flt.values[1])),
        )
    if flt.op in ("equals", "notEquals"):
        if len(lits) == 1:
            return _FILTER_OPS[flt.op](this=col, expression=lits[0])
        cond: exp.Expr = exp.In(this=col, expressions=lits)
        return cond if flt.op == "equals" else exp.Not(this=cond)
    return _FILTER_OPS[flt.op](this=col, expression=_value_lit(flt.values[0], numeric=True))


def _time_bounds(resolved: ResolvedTime, grain: Literal["day", "month"]) -> tuple[date, date]:
    """时间列上的区间。月粒度的列只有月初一个值，所以取区间覆盖到的每一个整月。"""
    if grain == "month":
        return resolved.start.replace(day=1), resolved.end
    return resolved.start, resolved.end


def compile_query(
    intent: QueryIntent,
    index: ContractIndex,
    security: SecurityContext,
    resolved: ResolvedTime,
) -> CompiledQuery | CompileError:
    """编译一份已通过校验的意图。失败时返回带分类的 CompileError，不抛异常。"""
    # 1. 名字
    measures: list[Measure] = []
    for name in intent.metrics:
        measure = index.measures.get(name)
        if measure is None or measure.line != intent.line:
            return _err(CompileErrorKind.NAME, f"度量 {name} 不属于 {intent.line}", name)
        measures.append(measure)
    dims: dict[str, Dimension] = {}
    for name in dict.fromkeys(
        [*intent.dimensions, *(f.member for f in intent.filters)]
        + [c.dimension for c in security.row_conditions if c.line == intent.line]
    ):
        dim = index.dimensions.get((intent.line, name))
        if dim is None:
            return _err(CompileErrorKind.NAME, f"维度 {name} 不属于 {intent.line}", name)
        dims[name] = dim

    # 2. 可见性。这是无权限，与「过滤后零行」是两种结果，必须在查数据之前失败
    if security.visible_measures is not None:
        hidden = [m.name for m in measures if m.name not in security.visible_measures]
        if hidden:
            return _err(CompileErrorKind.PERMISSION, f"无权查看指标：{'、'.join(hidden)}", *hidden)
    if security.visible_dimensions is not None:
        hidden = [
            n
            for n in [*intent.dimensions, *(f.member for f in intent.filters)]
            if (intent.line, n) not in security.visible_dimensions
        ]
        if hidden:
            return _err(CompileErrorKind.PERMISSION, f"无权使用维度：{'、'.join(hidden)}", *hidden)

    # 点名了行级范围之外的取值同样是无权限，不能靠行级条件把它悄悄过滤成空表
    for rc in security.row_conditions:
        if rc.line != intent.line:
            continue
        outside = [
            v
            for f in intent.filters
            if f.member == rc.dimension and f.op == "equals"
            for v in f.values
            if v not in rc.values
        ]
        if outside:
            return _err(
                CompileErrorKind.PERMISSION,
                f"无权查看 {dims[rc.dimension].title} 取值：{'、'.join(outside)}",
                rc.dimension,
            )

    # 3. 组合：同一张事实表、同一种时间语义、同一个时间列
    facts = {m.table for m in measures}
    if len(facts) != 1:
        return _err(CompileErrorKind.NAME, "指标不在同一张事实表上，不能放进一次查询")
    fact = next(iter(facts))
    if (
        len({m.time_semantics for m in measures}) != 1
        or len({m.time_dimension for m in measures}) != 1
    ):
        return _err(CompileErrorKind.NAME, "指标的时间语义或时间列不一致，不能放进一次查询")
    first = measures[0]

    # 4. 可达性：每个用到的维度在事实表上都有取法
    for name, dim in dims.items():
        if fact not in dim.columns:
            return _err(CompileErrorKind.NAME, f"维度 {name} 在事实表 {fact} 上不可达", name)

    # 5. 时间语义。编译要求意图已经过校验，所以连「可自动修正」的情形也视为未校验
    violations, _ = check_time_semantics(intent, resolved, measures, index)
    if violations:
        return _err(
            CompileErrorKind.TIME_SEMANTICS,
            violations[0].message,
            *violations[0].members,
        )

    grain = first.time_grain
    if (
        resolved.granularity is not None
        and GRANULARITY_RANK[resolved.granularity] < GRANULARITY_RANK[grain]
    ):
        return _err(CompileErrorKind.TIME_SEMANTICS, "分组粒度细于时间列粒度", first.name)

    b = _Builder(index, intent.line, fact)
    select: list[SelectColumn] = []
    select_exprs: list[exp.Expr] = []
    group_exprs: list[exp.Expr] = []

    # 分组维度
    for name in intent.dimensions:
        expr = b.dim_column(dims[name])
        select.append(SelectColumn(name, "dimension", name))
        select_exprs.append(exp.alias_(expr, name))
        group_exprs.append(expr)

    # 时间分组
    time_bucket: str | None = None
    time_col = b.fact_column(first.time_dimension)
    if resolved.granularity is not None:
        time_bucket = "time_bucket"
        if resolved.granularity == grain:
            bucket_expr: exp.Expr = time_col
        else:
            bucket_expr = exp.Cast(
                this=exp.DateTrunc(  # type: ignore[no-untyped-call]
                    this=exp.Cast(this=time_col, to=exp.DataType.build("timestamp")),
                    unit=exp.Literal.string(resolved.granularity),
                ),
                to=exp.DataType.build("date"),
            )
        select.append(SelectColumn(time_bucket, "time_bucket", resolved.granularity))
        select_exprs.append(exp.alias_(bucket_expr, time_bucket))
        group_exprs.append(bucket_expr)

    # 分量
    outputs: list[MeasureOutput] = []
    aggregate_alias: dict[str, str] = {}
    for m in measures:
        parts: dict[str, str] = {}
        for part, comp in _measure_parts(m):
            alias = m.name if m.type not in ("ratio", "function") else f"{m.name}__{part}"
            parts[part] = alias
            select.append(SelectColumn(alias, "component", m.name))
            select_exprs.append(exp.alias_(b.aggregate(comp), alias))
        if m.type in ("sum", "count", "count_distinct"):
            aggregate_alias[m.name] = m.name
        kind: Literal["value", "ratio", "function"]
        if m.type == "ratio":
            kind = "ratio"
        elif m.type == "function":
            kind = "function"
        else:
            kind = "value"
        additive = all(c.agg != "count_distinct" for _, c in _measure_parts(m))
        outputs.append(MeasureOutput(m.name, kind, parts, m.function, additive))

    # V09：主体计数，供最小聚合粒度判定
    count_name = first.subject_count_measure
    count = index.subject_counts[count_name]
    select.append(SelectColumn(count_name, "subject_count", count_name))
    select_exprs.append(
        exp.alias_(
            exp.Count(this=exp.Distinct(expressions=[b.fact_column(count.column)])), count_name
        )
    )

    # WHERE 三段。队列类度量的时间区间约束的是队列月份（它的 time_dimension）
    lo, hi = _time_bounds(resolved, grain)
    time_cond = exp.Between(this=time_col, low=_date_lit(lo), high=_date_lit(hi))
    user_conds = [_filter_condition(b, f, dims[f.member]) for f in intent.filters]
    security_conds: list[exp.Expr] = []
    for rc in security.row_conditions:
        if rc.line != intent.line:
            continue
        rc_dim = dims[rc.dimension]
        if fact not in rc_dim.columns:
            # 行级条件无法落到这张表上时必须拒绝，不能静默放行
            return _err(
                CompileErrorKind.PERMISSION,
                f"行级条件 {rc.dimension} 无法作用于 {fact}，拒绝执行",
                rc.dimension,
            )
        values = [exp.Literal.string(v) for v in rc.values]
        security_conds.append(exp.In(this=b.dim_column(rc_dim), expressions=values))

    # 排序与截断：SQL 里只有聚合分量，比率与函数的排序留给 Python
    order_by: list[exp.Expr] = []
    python_order: Order | None = None
    if intent.order is not None:
        member = intent.order.member
        desc = intent.order.direction == "desc"
        if member in intent.dimensions:
            order_by.append(exp.Ordered(this=exp.column(member), desc=desc))
        elif member in aggregate_alias:
            order_by.append(exp.Ordered(this=exp.column(aggregate_alias[member]), desc=desc))
        else:
            python_order = intent.order
    if not order_by:
        # 没有可在 SQL 里排的成员时，按分组键排序，保证截断与重放的确定性
        order_by = [exp.Ordered(this=g.copy(), desc=False) for g in group_exprs]
    sql_limit = FETCH_CAP if python_order is not None else intent.limit

    query = exp.select(*select_exprs).from_(fact)
    for js in b.used_joins.values():
        on = exp.EQ(
            this=exp.column(js.key, table=fact), expression=exp.column(js.to_key, table=js.to_table)
        )
        query = query.join(js.to_table, on=on)
    all_conds = [time_cond, *user_conds, *security_conds]
    query = query.where(_and(all_conds))
    if group_exprs:
        query = query.group_by(*group_exprs).order_by(*order_by).limit(sql_limit)

    def render(e: exp.Expr) -> str:
        return e.sql(dialect="postgres")

    # 辅助查询一：同条件、不带 LIMIT 的分组计数，用于判断截断。
    # 保持与主查询同一组表，只取分组键，不重复聚合
    count_sql: str | None = None
    if group_exprs:
        keys = exp.select(*[g.copy() for g in group_exprs]).from_(fact)
        for js in b.used_joins.values():
            keys = keys.join(
                js.to_table,
                on=exp.EQ(
                    this=exp.column(js.key, table=fact),
                    expression=exp.column(js.to_key, table=js.to_table),
                ),
            )
        keys = keys.where(_and(all_conds)).group_by(*[g.copy() for g in group_exprs])
        count_sql = render(
            exp.select(exp.alias_(exp.Count(this=exp.Star()), "total")).from_(keys.subquery("g"))
        )

    # 辅助查询二：数据截至时间。只受行级条件约束，不受本次的时间与过滤约束
    b_asof = _Builder(index, intent.line, fact)
    asof_conds = [
        exp.In(
            this=b_asof.dim_column(dims[rc.dimension]),
            expressions=[exp.Literal.string(v) for v in rc.values],
        )
        for rc in security.row_conditions
        if rc.line == intent.line
    ]
    asof = exp.select(
        exp.alias_(exp.Max(this=b_asof.fact_column(first.time_dimension)), "data_as_of")
    ).from_(fact)
    for js in b_asof.used_joins.values():
        asof = asof.join(
            js.to_table,
            on=exp.EQ(
                this=exp.column(js.key, table=fact),
                expression=exp.column(js.to_key, table=js.to_table),
            ),
        )
    asof_where = _and(asof_conds)
    if asof_where is not None:
        asof = asof.where(asof_where)

    compiled = CompiledQuery(
        line=intent.line,
        fact_table=fact,
        joins=tuple(b.used_joins.values()),
        select=tuple(select),
        where=WhereSegments(
            time=(render(time_cond),),
            user=tuple(render(c) for c in user_conds),
            security=tuple(render(c) for c in security_conds),
        ),
        group_by=tuple(render(g) for g in group_exprs),
        limit=sql_limit,
        sql=render(query),
        tables=frozenset({fact, *(j.to_table for j in b.used_joins.values())}),
        outputs=tuple(outputs),
        resolved=resolved,
        time_grain=grain,
        count_sql=count_sql,
        as_of_sql=render(asof),
        time_bucket=time_bucket,
        python_order=python_order,
        python_limit=intent.limit,
    )

    if intent.compare is None:
        return compiled

    # 对比：区间平移后编译同一条查询，增长率在 Python 里算
    shifted = shift_for_compare(resolved, intent.compare)
    shift_months: int | None = None
    if resolved.granularity is not None:
        if not (resolved.start.day == 1 and resolved.end == month_end(resolved.end)):
            return _err(CompileErrorKind.UNSUPPORTED, "带分组的对比只支持整月区间", first.name)
        shift_months = (resolved.start.year - shifted.start.year) * 12 + (
            resolved.start.month - shifted.start.month
        )
    other = compile_query(intent.model_copy(update={"compare": None}), index, security, shifted)
    if isinstance(other, CompileError):
        return other
    return replace(
        compiled,
        compare_kind=intent.compare,
        compare_query=other,
        compare_shift_months=shift_months,
    )
