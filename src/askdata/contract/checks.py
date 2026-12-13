"""合同一致性检查。

分两组：
- 离线检查（check_contract）：只看合同自身，是发布门禁的一部分。
- 数仓检查（check_warehouse）：合同里引用的表与列必须在数仓里真实存在且类型匹配。

每条检查是一个独立函数，返回问题列表；空列表即通过。检查编号稳定，评测与 CI 按编号引用。
"""

import re
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from askdata.contract.models import (
    NAMED_FUNCTIONS,
    BusinessLine,
    Component,
    Contract,
    Dimension,
    Join,
    LineContract,
    Measure,
    Table,
)

# 首版指标总预算与单线成员预算，见 spec/modules/M1 的「预算与停止条件」
MEASURE_BUDGET = 30
LINE_MEMBER_BUDGET = 60

# 列的类型大类。数仓检查把 information_schema 的类型归并成这三类
ColumnClass = str
WarehouseSchema = Mapping[str, Mapping[str, ColumnClass]]


@dataclass(frozen=True)
class Issue:
    where: str
    message: str


Check = Callable[[Contract], list[Issue]]


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


def _all_components(measure: Measure) -> list[tuple[str, Component]]:
    items: list[tuple[str, Component]] = []
    if measure.component:
        items.append(("component", measure.component))
    if measure.numerator:
        items.append(("numerator", measure.numerator))
    if measure.denominator:
        items.append(("denominator", measure.denominator))
    for name, comp in (measure.components or {}).items():
        items.append((f"components.{name}", comp))
    return items


def _table_index(contract: Contract) -> dict[str, Table]:
    return {t.name: t for t in contract.tables}


def _resolve_table(
    index: dict[str, Table], name: str, line: BusinessLine, where: str, issues: list[Issue]
) -> Table | None:
    """解析一个表引用；未声明与跨线引用分别报错。"""
    table = index.get(name)
    if table is None:
        issues.append(Issue(where, f"引用了未声明的表 {name}"))
        return None
    if table.line != line:
        issues.append(Issue(where, f"跨线引用：{line} 的成员引用了 {table.line} 的表 {name}"))
        return None
    return table


# ---------------------------------------------------------------------------
# 离线检查
# ---------------------------------------------------------------------------


def check_unique_names(contract: Contract) -> list[Issue]:
    """度量名、度量编号、表名全局唯一；维度名、关联名在业务线内唯一。"""
    issues: list[Issue] = []
    for label, names in (
        ("度量名", [m.name for m in contract.measures]),
        ("度量编号", [m.code for m in contract.measures]),
        ("表名", [t.name for t in contract.tables]),
    ):
        seen: set[str] = set()
        for name in names:
            if name in seen:
                issues.append(Issue(name, f"{label}重复"))
            seen.add(name)
    for line in contract.lines:
        for label, names in (
            ("维度名", [d.name for d in line.dimensions]),
            ("关联名", [j.name for j in line.joins]),
        ):
            seen = set()
            for name in names:
                if name in seen:
                    issues.append(Issue(f"{line.line}.{name}", f"{label}在业务线内重复"))
                seen.add(name)
    return issues


def check_measure_refs(contract: Contract) -> list[Issue]:
    """度量引用的表必须是同线事实表；主体计数度量必须存在且指向同一张表。"""
    issues: list[Issue] = []
    index = _table_index(contract)
    for line in contract.lines:
        counts = {s.name: s for s in line.subject_counts}
        for m in line.measures:
            table = _resolve_table(index, m.table, line.line, m.name, issues)
            if table is None:
                continue
            if table.kind != "fact":
                issues.append(Issue(m.name, f"度量只能建在事实表上，{m.table} 是维表"))
            count = counts.get(m.subject_count_measure)
            if count is None:
                issues.append(Issue(m.name, f"主体计数度量 {m.subject_count_measure} 不存在"))
            elif count.table != m.table:
                issues.append(
                    Issue(
                        m.name, f"主体计数度量 {count.name} 属于 {count.table}，与度量所在表不一致"
                    )
                )
    return issues


def check_time_semantics(contract: Contract) -> list[Issue]:
    """时间语义与对比、队列维度、描述措辞相互一致（V04 / V05 的合同侧前提）。"""
    issues: list[Issue] = []
    for line in contract.lines:
        dims = {d.name: d for d in line.dimensions}
        for m in line.measures:
            if m.time_semantics == "cohort":
                if m.compare:
                    issues.append(Issue(m.name, "cohort 类度量的 compare 必须为空"))
                if m.cohort_variant is not None:
                    issues.append(Issue(m.name, "cohort 类度量不能再声明 cohort_variant"))
                if m.cohort_dimension is None:
                    issues.append(Issue(m.name, "cohort 类度量必须声明 cohort_dimension"))
                    continue
                pair = (("cohort", m.cohort_dimension.cohort), ("age", m.cohort_dimension.age))
                for role, dim_name in pair:
                    dim = dims.get(dim_name)
                    if dim is None or dim.role != role:
                        issues.append(Issue(m.name, f"{dim_name} 必须是 role={role} 的同线维度"))
                    elif m.table not in dim.columns:
                        issues.append(Issue(m.name, f"{dim_name} 在 {m.table} 上没有取法"))
                if m.time_dimension != m.cohort_dimension.cohort:
                    issues.append(Issue(m.name, "cohort 类度量的 time_dimension 必须是队列维度"))
            else:
                if m.cohort_dimension is not None:
                    issues.append(Issue(m.name, "只有 cohort 类度量才能声明 cohort_dimension"))
                if m.cohort_variant is not None:
                    target = next((x for x in line.measures if x.name == m.cohort_variant), None)
                    if target is None or target.time_semantics != "cohort":
                        issues.append(
                            Issue(
                                m.name,
                                f"cohort_variant {m.cohort_variant} 必须是同线的 cohort 类度量",
                            )
                        )
                if "pop" in m.compare and m.time_semantics != "period":
                    issues.append(Issue(m.name, "pop 对比只适用于 period 类度量"))
            if m.time_semantics == "point_in_time" and "跨期不可累加" not in m.description:
                issues.append(Issue(m.name, "时点类度量的 description 必须写明「跨期不可累加」"))
            if m.time_semantics != "point_in_time" and "跨期不可累加" in m.description:
                issues.append(Issue(m.name, "非时点类度量不应写「跨期不可累加」"))
    return issues


def check_ambiguity(contract: Contract) -> list[Issue]:
    """同线内共用别名的度量必须互相登记 ambiguous_with；登记必须对称、同线、存在。"""
    issues: list[Issue] = []
    for line in contract.lines:
        by_name = {m.name: m for m in line.measures}
        by_alias: dict[str, list[Measure]] = defaultdict(list)
        for m in line.measures:
            for alias in m.aliases:
                by_alias[_norm(alias)].append(m)
        for m in line.measures:
            for other_name in m.ambiguous_with:
                other = by_name.get(other_name)
                if other is None:
                    issues.append(Issue(m.name, f"ambiguous_with 指向的 {other_name} 不在本业务线"))
                elif other_name == m.name:
                    issues.append(Issue(m.name, "ambiguous_with 不能指向自己"))
                elif m.name not in other.ambiguous_with:
                    issues.append(Issue(m.name, f"ambiguous_with 与 {other_name} 不对称"))
        for alias, members in by_alias.items():
            issues.extend(
                Issue(a.name, f"与 {b.name} 共用别名「{alias}」但未登记 ambiguous_with")
                for a in members
                for b in members
                if a.name != b.name and b.name not in a.ambiguous_with
            )
    return issues


def check_homonyms(contract: Contract) -> list[Issue]:
    """跨线同名词必须两边都登记 cross_line_homonym，否则系统会默默选一条线。"""
    issues: list[Issue] = []
    alias_sets: dict[BusinessLine, set[str]] = {
        line.line: {_norm(a) for m in line.measures for a in m.aliases} for line in contract.lines
    }
    for line in contract.lines:
        other_aliases: set[str] = set()
        for other, aliases in alias_sets.items():
            if other != line.line:
                other_aliases |= aliases
        for m in line.measures:
            own = {_norm(a) for a in m.aliases}
            declared = {_norm(t) for t in m.cross_line_homonym}
            issues.extend(
                Issue(m.name, f"别名「{alias}」在另一条业务线也出现，未登记 cross_line_homonym")
                for alias in sorted((own & other_aliases) - declared)
            )
            for term in m.cross_line_homonym:
                key = _norm(term)
                if key not in own:
                    issues.append(Issue(m.name, f"cross_line_homonym「{term}」不在自身别名里"))
                elif key not in other_aliases:
                    issues.append(
                        Issue(m.name, f"cross_line_homonym「{term}」在另一条业务线没有对应成员")
                    )
    return issues


def check_structure(contract: Contract) -> list[Issue]:
    """关联、维度、值词典来源的引用都在同一条业务线内，且至多一跳。"""
    issues: list[Issue] = []
    index = _table_index(contract)
    for line in contract.lines:
        joins = {j.name: j for j in line.joins}
        for j in line.joins:
            for fact in j.fact_tables:
                t = _resolve_table(index, fact, line.line, f"join.{j.name}", issues)
                if t is not None and t.kind != "fact":
                    issues.append(
                        Issue(f"join.{j.name}", f"{fact} 不是事实表，关联只能从事实表出发")
                    )
            target = _resolve_table(index, j.to_table, line.line, f"join.{j.name}", issues)
            if target is not None:
                if target.kind != "dim":
                    issues.append(Issue(f"join.{j.name}", f"{j.to_table} 不是维表，不允许多跳"))
                elif target.key != j.to_key:
                    issues.append(Issue(f"join.{j.name}", f"to_key 应为维表主键 {target.key}"))
        for d in line.dimensions:
            for fact, col in d.columns.items():
                where = f"dimension.{d.name}"
                t = _resolve_table(index, fact, line.line, where, issues)
                if t is not None and t.kind != "fact":
                    issues.append(Issue(where, f"{fact} 不是事实表"))
                if col.join is not None:
                    used = joins.get(col.join)
                    if used is None:
                        issues.append(Issue(where, f"引用了未声明的关联 {col.join}"))
                    elif fact not in used.fact_tables:
                        issues.append(Issue(where, f"关联 {col.join} 不覆盖事实表 {fact}"))
            if d.value_source is not None:
                _resolve_table(
                    index, d.value_source.table, line.line, f"dimension.{d.name}", issues
                )
    return issues


def check_functions(contract: Contract) -> list[Issue]:
    """具名函数必须是已登记的函数，且分量名与登记一致。"""
    issues: list[Issue] = []
    for m in contract.measures:
        if m.type != "function":
            continue
        required = NAMED_FUNCTIONS.get(m.function or "")
        if required is None:
            issues.append(Issue(m.name, f"函数 {m.function} 未登记"))
        elif set(required) != set(m.components or {}):
            issues.append(Issue(m.name, f"函数 {m.function} 需要分量 {list(required)}"))
    return issues


# 公式特征：函数调用、语句分隔、注释、引号、SQL 关键字。合同的自由文本也不允许出现
_SQL_PATTERN = re.compile(
    r"[A-Za-z_]\w*\s*\(|[;`'\"]|--|/\*|\b(select|from|where|case|when|join|union)\b",
    re.IGNORECASE,
)


def check_no_sql(contract: Contract) -> list[Issue]:
    """合同任何字段都不允许出现 SQL 公式或片段。结构字段由类型兜底，这里再扫一遍全部文本字段。"""
    issues: list[Issue] = []
    members = [(m.name, m.model_dump(mode="json")) for m in contract.measures]
    members += [(f"dimension.{d.name}", d.model_dump(mode="json")) for d in contract.dimensions]

    def walk(where: str, value: object) -> None:
        if isinstance(value, str):
            hit = _SQL_PATTERN.search(value)
            if hit:
                issues.append(Issue(where, f"疑似 SQL 片段「{hit.group(0)}」：{value[:40]}"))
        elif isinstance(value, dict):
            for k, v in value.items():
                walk(f"{where}.{k}", v)
        elif isinstance(value, list):
            for item in value:
                walk(where, item)

    for where, dump in members:
        walk(where, dump)
    return issues


def check_budgets(contract: Contract) -> list[Issue]:
    issues: list[Issue] = []
    if len(contract.measures) > MEASURE_BUDGET:
        issues.append(
            Issue("contract", f"度量 {len(contract.measures)} 个，超过总预算 {MEASURE_BUDGET}")
        )
    for line in contract.lines:
        count = len(line.measures) + len(line.dimensions)
        if count > LINE_MEMBER_BUDGET:
            issues.append(Issue(line.line, f"成员 {count} 个，超过单线预算 {LINE_MEMBER_BUDGET}"))
    return issues


def check_policy(contract: Contract) -> list[Issue]:
    """权限策略引用的业务线、度量、维度存在；行级范围必须能落到该组可见的每张事实表上。"""
    issues: list[Issue] = []
    measures = {m.name: m for m in contract.measures}
    dims = {(d.line, d.name): d for d in contract.dimensions}
    for g in contract.policy.groups:
        where = f"policy.{g.name}"
        for name in g.deny_measures:
            m = measures.get(name)
            if m is None:
                issues.append(Issue(where, f"deny_measures 引用了不存在的度量 {name}"))
            elif m.line not in g.lines:
                issues.append(Issue(where, f"deny_measures 的 {name} 不在该组可访问的业务线内"))
        for ref in g.deny_dimensions:
            line, _, name = ref.partition(".")
            if (line, name) not in dims:
                issues.append(Issue(where, f"deny_dimensions 引用了不存在的维度 {ref}"))
            elif line not in g.lines:
                issues.append(Issue(where, f"deny_dimensions 的 {ref} 不在该组可访问的业务线内"))
        seen: set[tuple[str, str]] = set()
        for rs in g.row_scope:
            key = (rs.line, rs.dimension)
            if key in seen:
                issues.append(Issue(where, f"row_scope 在 {rs.line}.{rs.dimension} 上重复"))
            seen.add(key)
            if rs.line not in g.lines:
                issues.append(
                    Issue(where, f"row_scope 的业务线 {rs.line} 不在该组可访问的业务线内")
                )
                continue
            dim = dims.get(key)
            if dim is None:
                issues.append(
                    Issue(where, f"row_scope 引用了不存在的维度 {rs.line}.{rs.dimension}")
                )
                continue
            if dim.grain == "individual":
                issues.append(Issue(where, f"row_scope 不能用个体粒度维度 {rs.dimension}"))
            denied = set(g.deny_measures)
            # 行级条件落不到这张事实表上，编译会拒绝，必须在合同里显式拒绝这些度量
            issues.extend(
                Issue(where, f"度量 {m.name} 的事实表 {m.table} 上没有行级维度 {rs.dimension}")
                for m in measures.values()
                if m.line == rs.line and m.name not in denied and m.table not in dim.columns
            )
    return issues


CHECKS: tuple[tuple[str, str, Check], ...] = (
    ("C01", "名字与编号唯一", check_unique_names),
    ("C02", "度量引用同线事实表，主体计数度量存在", check_measure_refs),
    ("C03", "时间语义、对比、队列维度、时点描述一致", check_time_semantics),
    ("C04", "同线共用别名的度量互相登记 ambiguous_with", check_ambiguity),
    ("C05", "跨线同名词两边都登记 cross_line_homonym", check_homonyms),
    ("C06", "关联至多一跳，维度与值词典引用不跨线", check_structure),
    ("C07", "具名函数已登记且分量匹配", check_functions),
    ("C08", "合同内无 SQL 公式或片段", check_no_sql),
    ("C09", "成员数在预算内", check_budgets),
    ("C10", "权限策略引用存在，行级范围能落到可见度量的事实表上", check_policy),
)


def check_contract(contract: Contract) -> dict[str, list[Issue]]:
    """运行全部离线检查，返回「检查编号 -> 问题列表」。"""
    return {code: fn(contract) for code, _, fn in CHECKS}


# ---------------------------------------------------------------------------
# 数仓检查
# ---------------------------------------------------------------------------


def _column_class(
    schema: WarehouseSchema, table: str, column: str, where: str, issues: list[Issue]
) -> str | None:
    cols = schema.get(table)
    if cols is None:
        issues.append(Issue(where, f"数仓里没有表 {table}"))
        return None
    klass = cols.get(column)
    if klass is None:
        issues.append(Issue(where, f"{table} 没有列 {column}"))
    return klass


def _check_component(
    schema: WarehouseSchema, table: str, label: str, comp: Component, issues: list[Issue]
) -> None:
    where = f"{label}"
    if comp.column is not None:
        klass = _column_class(schema, table, comp.column, where, issues)
        if klass is not None and comp.agg == "sum" and klass != "number":
            issues.append(Issue(where, f"sum 只能作用于数值列，{comp.column} 是 {klass}"))
    for f in comp.filters:
        klass = _column_class(schema, table, f.column, f"{where}.filter", issues)
        if klass is None:
            continue
        is_number = isinstance(f.value, int | float)
        if klass == "date":
            issues.append(Issue(f"{where}.filter", f"日期列 {f.column} 不允许做固定过滤"))
        elif klass == "number" and not is_number:
            issues.append(
                Issue(f"{where}.filter", f"数值列 {f.column} 的字面量 {f.value!r} 不是数字")
            )
        elif klass == "string" and is_number:
            issues.append(
                Issue(f"{where}.filter", f"文本列 {f.column} 的字面量 {f.value!r} 不是文本")
            )


def _check_line_warehouse(line: LineContract, schema: WarehouseSchema, issues: list[Issue]) -> None:
    tables = {t.name: t for t in line.tables}
    joins = {j.name: j for j in line.joins}

    for t in line.tables:
        if t.name not in schema:
            issues.append(Issue(t.name, "数仓里没有这张表"))
            continue
        if t.key:
            _column_class(schema, t.name, t.key, f"table.{t.name}", issues)
        if t.subject_column:
            _column_class(schema, t.name, t.subject_column, f"table.{t.name}", issues)

    for m in line.measures:
        if m.table not in schema:
            continue
        for part, comp in _all_components(m):
            _check_component(schema, m.table, f"{m.name}.{part}", comp, issues)
        klass = _column_class(schema, m.table, m.time_dimension, f"{m.name}.time_dimension", issues)
        if klass is not None and klass != "date":
            issues.append(
                Issue(m.name, f"time_dimension {m.time_dimension} 必须是日期列，实际 {klass}")
            )

    for j in line.joins:
        for fact in j.fact_tables:
            left = _column_class(schema, fact, j.key, f"join.{j.name}", issues)
            right = _column_class(schema, j.to_table, j.to_key, f"join.{j.name}", issues)
            if left and right and left != right:
                issues.append(
                    Issue(f"join.{j.name}", f"{fact}.{j.key} 与 {j.to_table}.{j.to_key} 类型不一致")
                )

    for d in line.dimensions:
        _check_dimension_warehouse(d, tables, joins, schema, issues)


def _check_dimension_warehouse(
    d: Dimension,
    tables: dict[str, Table],
    joins: dict[str, Join],
    schema: WarehouseSchema,
    issues: list[Issue],
) -> None:
    where = f"dimension.{d.name}"
    for fact, col in d.columns.items():
        if fact not in tables:
            continue
        if col.join is None:
            klass = _column_class(schema, fact, col.column, where, issues)
        else:
            join = joins[col.join]
            klass = _column_class(schema, join.to_table, col.column, where, issues)
        if klass is not None and d.role == "cohort" and klass != "date":
            issues.append(Issue(where, "cohort 维度必须是日期列"))
        if klass is not None and d.role == "age" and klass != "number":
            issues.append(Issue(where, "age 维度必须是数值列"))
    if d.value_source is not None:
        _column_class(schema, d.value_source.table, d.value_source.column, where, issues)


def check_warehouse(contract: Contract, schema: WarehouseSchema) -> dict[str, list[Issue]]:
    """合同引用的表与列必须在数仓存在且类型匹配；数仓里的表也必须都在合同里声明。"""
    issues: list[Issue] = []
    for line in contract.lines:
        _check_line_warehouse(line, schema, issues)
    declared = {t.name for t in contract.tables}
    issues.extend(Issue(t, "数仓里有这张表，合同未声明") for t in sorted(set(schema) - declared))
    return {"W01": issues}
