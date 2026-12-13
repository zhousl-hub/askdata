"""意图校验 V01-V10，依据 spec/03-contracts.md 第三章。

全部由代码完成，在意图生成后、编译前执行。校验不连数据库，也不改变意图的业务含义：
能由代码确定地修正的（V07 规范值、V08 排序、V04 补队列维度）直接修正并留痕，
其余按规则给出下一步动作（交回模型重生成、澄清、拒答），由上层状态机执行。

执行分两段：
1. 名字与可达性（V01、V02、V03、V10）。名字不对，后面的规则没有意义，先返回。
2. 组合与语义（V03b、V05、V06、V04、V07、V08、V09）。互相独立，一次全部报出。
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from enum import StrEnum

from askdata.contract.index import ContractIndex
from askdata.contract.models import BusinessLine, Dimension, Measure
from askdata.intent.models import (
    GRANULARITY_RANK,
    ClarifyTarget,
    Filter,
    QueryIntent,
    RefuseReason,
    ResolvedTime,
)
from askdata.intent.values import ValueResolver, canonical_value

MAX_DIMENSIONS = 2  # 与 QueryIntent.dimensions 的上限一致
_GRAIN_ZH = {"day": "日", "week": "周", "month": "月", "quarter": "季度", "year": "年"}


class Action(StrEnum):
    FIXED = "fixed"  # 代码已确定性地修正，意图已更新，无需外部动作
    REGENERATE = "regenerate"  # 模型的结构性错误，交回模型重生成一次
    CLARIFY = "clarify"  # 缺信息，向用户澄清
    REFUSE = "refuse"  # 超出能力，拒答并说明


@dataclass(frozen=True)
class Violation:
    rule: str
    action: Action
    message: str
    members: tuple[str, ...] = ()
    clarify_target: ClarifyTarget | None = None
    refuse_reason: RefuseReason | None = None
    # 机器可读的子类别，澄清选项的生成与写回依据它，不解析 message 文本
    code: str = ""


@dataclass(frozen=True)
class Whitelist:
    """本轮召回得到的候选成员，元素为 (业务线, 成员名)。"""

    metrics: frozenset[tuple[BusinessLine, str]]
    dimensions: frozenset[tuple[BusinessLine, str]]


@dataclass(frozen=True)
class Outcome:
    # 应用了全部 FIXED 修正之后的意图；存在非 FIXED 违规时仅供留痕，不得继续执行
    intent: QueryIntent
    violations: tuple[Violation, ...] = ()
    # V09：编译器必须自动补入查询的主体计数度量
    subject_counts: tuple[str, ...] = ()

    @property
    def blocking(self) -> tuple[Violation, ...]:
        return tuple(v for v in self.violations if v.action is not Action.FIXED)

    @property
    def ok(self) -> bool:
        return not self.blocking


def _viol(
    rule: str,
    action: Action,
    message: str,
    *members: str,
    target: ClarifyTarget | None = None,
    reason: RefuseReason | None = None,
    code: str = "",
) -> Violation:
    return Violation(rule, action, message, members, target, reason, code)


# ---------------------------------------------------------------------------
# 第一段：名字与可达性
# ---------------------------------------------------------------------------


def _check_names(
    intent: QueryIntent, index: ContractIndex, whitelist: Whitelist
) -> list[Violation]:
    """V01 名字在白名单内，V02 所有成员同属 intent.line。"""
    out: list[Violation] = []
    line = intent.line

    for name in intent.metrics:
        measure = index.measures.get(name)
        listed = [ln for (ln, n) in whitelist.metrics if n == name]
        if measure is None or not listed:
            out.append(
                _viol(
                    "V01", Action.REGENERATE, f"度量 {name} 不在本轮白名单内", name, code="metric"
                )
            )
        elif measure.line != line:
            out.append(
                _viol(
                    "V02", Action.REGENERATE, f"度量 {name} 属于 {measure.line}，不是 {line}", name
                )
            )

    dim_names = list(intent.dimensions) + [f.member for f in intent.filters]
    for name in dict.fromkeys(dim_names):
        if (line, name) in whitelist.dimensions and (line, name) in index.dimensions:
            continue
        other = [
            ln for (ln, n) in whitelist.dimensions if n == name and (ln, n) in index.dimensions
        ]
        if other:
            out.append(
                _viol("V02", Action.REGENERATE, f"维度 {name} 属于 {other[0]}，不是 {line}", name)
            )
        else:
            out.append(
                _viol(
                    "V01",
                    Action.REGENERATE,
                    f"维度 {name} 不在本轮白名单内",
                    name,
                    code="dimension",
                )
            )
    return out


def _check_reachability(intent: QueryIntent, index: ContractIndex) -> list[Violation]:
    """V03 维度可达，V10 不得按个体粒度维度分组或过滤。"""
    out: list[Violation] = []
    line = intent.line
    tables = {index.measures[m].table for m in intent.metrics}
    for name in dict.fromkeys(list(intent.dimensions) + [f.member for f in intent.filters]):
        dim = index.dimensions[(line, name)]
        if dim.grain == "individual":
            out.append(
                _viol(
                    "V10",
                    Action.REFUSE,
                    f"维度 {name} 是个体粒度，分组或过滤等同于明细名单",
                    name,
                    reason="detail_export",
                )
            )
            continue
        out.extend(
            _viol(
                "V03",
                Action.REGENERATE,
                f"维度 {name} 在事实表 {table} 上不可达（既不是其列，也没有声明的关联）",
                name,
            )
            for table in sorted(tables)
            if table not in dim.columns
        )
    return out


# ---------------------------------------------------------------------------
# 第二段：组合与语义
# ---------------------------------------------------------------------------


def _check_combinable(measures: list[Measure]) -> list[Violation]:
    """V03b 同一次查询的指标必须同属一张事实表，并且时间语义一致。"""
    tables = sorted({m.table for m in measures})
    if len(tables) > 1:
        detail = "；".join(f"{m.title}（{m.table}）" for m in measures)
        return [
            _viol(
                "V03b",
                Action.REFUSE,
                f"这些指标属于不同的事实表，不能放在一次查询里看：{detail}",
                *(m.name for m in measures),
                reason="metrics_not_combinable",
            )
        ]
    semantics = sorted({m.time_semantics for m in measures})
    if len(semantics) > 1:
        detail = "；".join(f"{m.title}（{m.time_semantics}）" for m in measures)
        return [
            _viol(
                "V03b",
                Action.REFUSE,
                f"这些指标的时间语义不同，不能放在一次查询里看：{detail}",
                *(m.name for m in measures),
                reason="metrics_not_combinable",
            )
        ]
    return []


def _check_compare(intent: QueryIntent, measures: list[Measure]) -> list[Violation]:
    """V05 compare 必须在度量登记的对比类型里。"""
    if intent.compare is None:
        return []
    return [
        _viol(
            "V05",
            Action.REFUSE,
            f"{m.title} 没有登记{intent.compare}对比",
            m.name,
            reason="compare_not_supported",
        )
        for m in measures
        if intent.compare not in m.compare
    ]


def _check_range(resolved: ResolvedTime, measures: list[Measure]) -> list[Violation]:
    """V06 时间跨度不超过度量登记的上限。"""
    days = (resolved.end - resolved.start).days + 1
    return [
        _viol(
            "V06",
            Action.REFUSE,
            f"{m.title} 最长可查 {m.max_range_days} 天，本次为 {days} 天",
            m.name,
            reason="range_too_long",
        )
        for m in measures
        if days > m.max_range_days
    ]


def _same_point(start: date, end: date, grain: str) -> bool:
    if grain == "month":
        return (start.year, start.month) == (end.year, end.month)
    return start == end


def check_time_semantics(
    intent: QueryIntent, resolved: ResolvedTime, measures: list[Measure], index: ContractIndex
) -> tuple[list[Violation], QueryIntent]:
    """V04 时间语义匹配。可补全的补全，其余给出澄清。"""
    out: list[Violation] = []
    g = resolved.granularity
    for m in measures:
        if g is not None and GRANULARITY_RANK[g] < GRANULARITY_RANK[m.time_grain]:
            out.append(
                _viol(
                    "V04",
                    Action.CLARIFY,
                    f"{m.title} 的时间列最细到{_GRAIN_ZH[m.time_grain]}，不能按{_GRAIN_ZH[g]}分组",
                    m.name,
                    target="time",
                    code="grain_too_fine",
                )
            )
            continue
        if m.time_semantics == "point_in_time":
            if g is not None and g != m.time_grain:
                out.append(
                    _viol(
                        "V04",
                        Action.CLARIFY,
                        f"{m.title} 是时点值，只能按{_GRAIN_ZH[m.time_grain]}分组，"
                        f"按{_GRAIN_ZH[g]}分组会把多个时点相加",
                        m.name,
                        target="time",
                        code="point_grain_mismatch",
                    )
                )
            elif g is None and not _same_point(resolved.start, resolved.end, m.time_grain):
                zh = _GRAIN_ZH[m.time_grain]
                out.append(
                    _viol(
                        "V04",
                        Action.CLARIFY,
                        f"{m.title} 是时点值，跨期不能相加：要看哪个{zh}末的数，还是按{zh}看趋势",
                        m.name,
                        target="time",
                        code="point_cross_period",
                    )
                )
    cohort_measures = [m for m in measures if m.time_semantics == "cohort"]
    if cohort_measures:
        # 同一次查询的度量时间语义一致（V03b），所以只会有同一对队列与账龄维度
        pair = cohort_measures[0].cohort_dimension
        if pair is None:
            raise RuntimeError("cohort 类度量缺少 cohort_dimension，合同检查 C03 应已拦截")
        # 队列类指标的分组轴固定是队列与账龄。同一维度既在过滤里又被当成分组（「除快易车以外渠道的
        # vintage」），用户要的是限定范围，分组去掉，过滤条件保留
        filtered = {f.member for f in intent.filters}
        axes = {pair.cohort, pair.age}
        stray = [d for d in intent.dimensions if d not in axes and d in filtered]
        if stray:
            intent = intent.model_copy(
                update={"dimensions": [d for d in intent.dimensions if d not in stray]}
            )
            out.append(
                _viol(
                    "V04",
                    Action.FIXED,
                    "队列类指标不能再叠加分组，已有过滤条件的维度不作分组：" + "、".join(stray),
                    *stray,
                    code="cohort_filter_dim_dropped",
                )
            )
        # 队列与账龄两个轴即使只取一个单点，也作为结果列保留，结果表的形状不随模型是否冗余加过滤而变
        present = set(intent.dimensions)
        missing = [name for name in (pair.cohort, pair.age) if name not in present]
        if missing:
            if len(intent.dimensions) + len(missing) > MAX_DIMENSIONS:
                out.append(
                    _viol(
                        "V04",
                        Action.REFUSE,
                        "vintage 类指标需要队列与账龄两个分组维度，不能再叠加其他分组",
                        *missing,
                        reason="out_of_scope",
                        code="vintage_dims_full",
                    )
                )
            else:
                # 没说账龄就逐期展示：账龄是这类指标的观察轴，没有可枚举的单点取值可供澄清
                # 队列维度放前、账龄维度放后，结果表按「队列 × 账龄」读
                dims = [
                    *(n for n in missing if n == pair.cohort),
                    *intent.dimensions,
                    *(n for n in missing if n == pair.age),
                ]
                intent = intent.model_copy(update={"dimensions": dims})
                out.append(
                    _viol(
                        "V04",
                        Action.FIXED,
                        "vintage 类指标补入维度 " + "、".join(missing),
                        *missing,
                        code="vintage_axes_added",
                    )
                )
    return out, intent


def _check_filter(
    flt: Filter, dim: Dimension, resolver: ValueResolver
) -> tuple[Filter, Violation | None]:
    """V07 单条过滤的值必须是规范值。返回修正后的过滤与违规（若有）。"""
    name = dim.name
    if flt.op == "inDateRange":
        values = [canonical_value(dim, v, resolver) for v in flt.values]
        if dim.role != "cohort" or len(values) != 2 or None in values:
            return flt, _viol(
                "V07",
                Action.REGENERATE,
                f"inDateRange 只能用于队列维度，且给出两个月初日期：{name}",
                name,
            )
        start, end = values
        if start is None or end is None or start > end:
            return flt, _viol("V07", Action.REGENERATE, f"inDateRange 起止颠倒：{name}", name)
        return flt.model_copy(update={"values": [start, end]}), None

    if flt.op in ("gt", "gte", "lt", "lte"):
        if len(flt.values) != 1:
            return flt, _viol("V07", Action.REGENERATE, f"{flt.op} 只能给一个值：{name}", name)
        raw = flt.values[0]
        value = canonical_value(dim, raw, resolver) if dim.role else raw
        try:
            Decimal(value or "")
        except InvalidOperation:
            return flt, _viol(
                "V07", Action.REGENERATE, f"{flt.op} 的值必须是数字：{name}={raw}", name
            )
        return flt.model_copy(update={"values": [value]}), None

    resolved: list[str] = []
    for raw in flt.values:
        value = canonical_value(dim, raw, resolver)
        if value is None and dim.value_labels:
            # 取值是合同里登记的有限集合：把可选值告诉模型，交回重生成
            labels = "、".join(dim.value_labels.values())
            return flt, _viol(
                "V07",
                Action.REGENERATE,
                f"维度 {dim.title} 里没有「{raw}」，可选值：{labels}",
                name,
            )
        if value is None:
            return flt, _viol(
                "V07",
                Action.CLARIFY,
                f"维度 {dim.title} 里没有「{raw}」，请确认是指哪个值",
                name,
                target="value",
            )
        resolved.append(value)
    return flt.model_copy(update={"values": list(dict.fromkeys(resolved))}), None


def validate(
    intent: QueryIntent,
    index: ContractIndex,
    whitelist: Whitelist,
    resolved: ResolvedTime,
    resolver: ValueResolver,
) -> Outcome:
    """对一份意图运行 V01-V10。`resolved` 是时间解析器对该意图的输出。"""
    stage1 = _check_names(intent, index, whitelist)
    if stage1:
        return Outcome(intent, tuple(stage1))
    stage2 = _check_reachability(intent, index)
    if stage2:
        return Outcome(intent, tuple(stage2))

    measures = [index.measures[m] for m in intent.metrics]
    found: list[Violation] = []
    found += _check_combinable(measures)
    found += _check_compare(intent, measures)
    found += _check_range(resolved, measures)

    # 只有指标可以同查询时，时间语义与队列检查才有意义
    if not any(v.rule == "V03b" for v in found):
        time_violations, intent = check_time_semantics(intent, resolved, measures, index)
        found += time_violations

    new_filters: list[Filter] = []
    for flt in intent.filters:
        fixed, violation = _check_filter(flt, index.dimensions[(intent.line, flt.member)], resolver)
        new_filters.append(fixed)
        if violation is not None:
            found.append(violation)
        elif fixed != flt:
            found.append(
                _viol("V07", Action.FIXED, f"过滤值已替换为规范值：{flt.member}", flt.member)
            )
    intent = intent.model_copy(update={"filters": new_filters})

    if intent.order is not None and intent.order.member not in (
        set(intent.metrics) | set(intent.dimensions)
    ):
        found.append(
            _viol(
                "V08",
                Action.FIXED,
                f"排序成员 {intent.order.member} 不在本次查询中，已剔除",
                intent.order.member,
            )
        )
        intent = intent.model_copy(update={"order": None})

    subject_counts = tuple(sorted({m.subject_count_measure for m in measures}))
    return Outcome(intent, tuple(found), subject_counts)
