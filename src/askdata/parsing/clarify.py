"""澄清与拒答策略（T16），依据 spec/modules/M3-意图决策.md 的澄清优先级。

每次只问一个对结果有影响的点，按优先级取第一个：

1. 跨线同名词，且业务线没有被权限或明示收敛 -> business_line
2. 同线内多个指标候选（词指向多个，或分差在阈值内）-> metric
3. 一个取值指向同线多个维度 -> value
4. V04 返回的时间语义不匹配 -> time
5. 时间缺失且指标没有默认时间：合同要求每个指标登记 default_time，这一条在结构上不会发生
6. 模型主动返回 clarify -> 模型指定

1 到 3 只取决于候选集，不需要模型，在调用模型之前由代码给出。选项一律取自合同成员标题，
选项数不超过 4：候选更多时按分数取前 4，并在问题里说明还有其他候选。

用户的选择写回有两种形态：
- narrow：选择成为硬约束，写回候选集（保留所选、剔除同一歧义的其余成员），不重新召回，再重新决策。
- patch：选择直接改写已生成的意图（时间粒度或时间范围），之后重新校验。
"""

import calendar
from dataclasses import dataclass, replace
from datetime import date
from typing import Literal, cast

from askdata.contract.index import ContractIndex
from askdata.contract.models import BusinessLine, Measure
from askdata.intent.models import (
    AbsoluteRange,
    Clarification,
    ClarifyTarget,
    Decision,
    Granularity,
    QueryIntent,
    RefuseReason,
    RelativeRange,
    ResolvedTime,
    TimeSpec,
)
from askdata.intent.validate import Violation
from askdata.mapping.candidates import Ambiguity, CandidateSet, LineDecision, MatchSpan
from askdata.mapping.lexicon import MemberKind
from askdata.parsing.schema import SchemaScope

# 同一轮对话的澄清次数上限。第三次仍需澄清则拒答
MAX_CLARIFICATIONS = 2
MAX_OPTIONS = 4
# 用户澄清选定业务线后写进业务线判定的规则号，区别于 M2 的 1 到 5 条
LINE_RULE_CLARIFIED = 0

_GRAIN_ZH = {"day": "日", "month": "月"}


class ClarifyChoiceError(Exception):
    """用户的选择不在本次澄清的选项里。"""


@dataclass(frozen=True)
class MemberRef:
    kind: MemberKind
    line: BusinessLine
    name: str


@dataclass(frozen=True)
class ClarifyPlan:
    """一次澄清的完整信息：展示给用户的问题，以及选择如何写回。"""

    priority: int
    clarification: Clarification
    resume: Literal["narrow", "patch"]
    # narrow：与 option_members 一一对应的候选成员
    refs: tuple[MemberRef, ...] = ()
    # value 歧义里的取值词，剔除其余维度下同一个取值词的候选
    value_term: str | None = None
    # patch：发生问题的指标，写回时取它的时间粒度
    measure: str | None = None


# ---------------------------------------------------------------------------
# 拒答
# ---------------------------------------------------------------------------


def refuse(reason: RefuseReason) -> Decision:
    return Decision(kind="refuse", refuse_reason=reason)


def exhausted_detail(plan: ClarifyPlan) -> str:
    """第三次仍需澄清时告诉用户缺的是哪个口径。"""
    return f"同一问题已澄清{MAX_CLARIFICATIONS}次，仍无法确定：{plan.clarification.question}"


# ---------------------------------------------------------------------------
# 优先级 1-3：来自候选集
# ---------------------------------------------------------------------------


def _ref_of(qualified: str, index: ContractIndex) -> MemberRef:
    line, _, name = qualified.partition(".")
    kind: MemberKind = "measure" if name in index.measures else "dimension"
    return MemberRef(kind, cast("BusinessLine", line), name)


def choice_key(ref: MemberRef, target: ClarifyTarget) -> str:
    """选项的写回键。业务线澄清里两条线可能有同名成员（如两线都有 province），键带上业务线。"""
    return f"{ref.line}__{ref.name}" if target == "business_line" else ref.name


def _title(ref: MemberRef, index: ContractIndex) -> str:
    if ref.kind == "measure":
        return index.measures[ref.name].title
    return index.dimensions[(ref.line, ref.name)].title


def _scores(cs: CandidateSet) -> dict[tuple[str, str], float]:
    out = {("measure", f"{c.line}.{c.name}"): c.score for c in cs.metrics}
    out.update({("dimension", f"{c.line}.{c.name}"): c.score for c in cs.dimensions})
    return out


def _plan_from_ambiguity(
    a: Ambiguity,
    priority: int,
    target: ClarifyTarget,
    question: str,
    cs: CandidateSet,
    index: ContractIndex,
) -> ClarifyPlan:
    scores = _scores(cs)
    refs = [_ref_of(q, index) for q in a.candidates]
    refs.sort(key=lambda r: -scores.get((r.kind, f"{r.line}.{r.name}"), 0.0))
    extra = len(refs) - MAX_OPTIONS
    refs = refs[:MAX_OPTIONS]
    if extra > 0:
        question += f"（另有 {extra} 个候选未列出，可以换个说法重新提问）"
    clar = Clarification(
        target=target,
        question=question,
        options=[_title(r, index) for r in refs],
        option_members=[choice_key(r, target) for r in refs],
    )
    return ClarifyPlan(
        priority=priority,
        clarification=clar,
        resume="narrow",
        refs=tuple(refs),
        value_term=a.term if target == "value" else None,
    )


def from_candidates(cs: CandidateSet, index: ContractIndex) -> ClarifyPlan | None:
    """优先级 1 到 3。没有需要澄清的歧义时返回 None。"""
    by_kind = {
        k: [a for a in cs.ambiguities if a.kind == k] for k in ("cross_line", "metric", "value")
    }
    if by_kind["cross_line"]:
        a = by_kind["cross_line"][0]
        lines = "、".join(
            dict.fromkeys(index.contract.line(_ref_of(q, index).line).title for q in a.candidates)
        )
        return _plan_from_ambiguity(
            a, 1, "business_line", f"「{a.term}」在{lines}里都有，您想看哪一个？", cs, index
        )
    if by_kind["metric"]:
        a = by_kind["metric"][0]
        return _plan_from_ambiguity(a, 2, "metric", f"「{a.term}」可能指下面哪个指标？", cs, index)
    if by_kind["value"]:
        a = by_kind["value"][0]
        return _plan_from_ambiguity(a, 3, "value", f"「{a.term}」是下面哪个维度的取值？", cs, index)
    return None


# ---------------------------------------------------------------------------
# 优先级 6：模型主动澄清
# ---------------------------------------------------------------------------


def from_model(decision: Decision, scope: SchemaScope, index: ContractIndex) -> ClarifyPlan:
    clar = decision.clarification
    if clar is None:
        raise ValueError("decision 不是 clarify")
    if len(scope.lines) != 1:
        raise ValueError("模型澄清时业务线必须已确定")
    line = scope.lines[0]
    refs = tuple(
        MemberRef("measure" if m in scope.metrics else "dimension", line, m)
        for m in clar.option_members
    )
    return ClarifyPlan(priority=6, clarification=clar, resume="narrow", refs=refs)


# ---------------------------------------------------------------------------
# 优先级 4：V04 时间语义
# ---------------------------------------------------------------------------

TIME_CODES = ("grain_too_fine", "point_grain_mismatch", "point_cross_period")


def from_violation(v: Violation, index: ContractIndex) -> ClarifyPlan:
    """V04 的澄清。选项的写回键：by_{粒度}、no_split、period_end。"""
    if v.rule != "V04" or v.code not in TIME_CODES or not v.members:
        raise ValueError(f"不是可澄清的 V04 违规：{v.rule} {v.code}")
    m = index.measures[v.members[0]]
    zh = _GRAIN_ZH[m.time_grain]
    second = (
        (f"只看区间最后一个{zh}末的数", "period_end")
        if m.time_semantics == "point_in_time"
        else ("不分时间，看区间合计", "no_split")
    )
    clar = Clarification(
        target="time",
        question=f"{v.message}，您想怎么看？",
        options=[f"按{zh}看趋势", second[0]],
        option_members=[f"by_{m.time_grain}", second[1]],
    )
    return ClarifyPlan(priority=4, clarification=clar, resume="patch", measure=m.name)


# ---------------------------------------------------------------------------
# 写回：narrow
# ---------------------------------------------------------------------------


def _choose(plan: ClarifyPlan, choice: str) -> tuple[MemberRef, set[MemberRef]]:
    members = plan.clarification.option_members
    if choice not in members:
        raise ClarifyChoiceError(f"{choice} 不在选项 {members} 内")
    keep = plan.refs[members.index(choice)]
    return keep, set(plan.refs) - {keep}


def apply_choice_to_candidates(cs: CandidateSet, plan: ClarifyPlan, choice: str) -> CandidateSet:
    """保留所选成员、剔除同一歧义里的其余成员；跨线歧义同时把业务线收敛到所选成员的业务线。"""
    keep, drop = _choose(plan, choice)

    def alive(kind: MemberKind, line: BusinessLine, name: str) -> bool:
        return MemberRef(kind, line, name) not in drop

    line_scope: BusinessLine | None = keep.line if plan.priority == 1 else cs.decision.line

    def in_scope(line: BusinessLine) -> bool:
        return line_scope is None or line == line_scope

    metrics = tuple(c for c in cs.metrics if alive(c.kind, c.line, c.name) and in_scope(c.line))
    dims = tuple(c for c in cs.dimensions if alive(c.kind, c.line, c.name) and in_scope(c.line))
    values = tuple(
        v
        for v in cs.values
        if in_scope(v.line)
        and not (
            plan.value_term is not None
            and v.surface == plan.value_term
            and MemberRef("dimension", v.line, v.dimension) in drop
        )
    )
    spans = tuple(
        replace(
            s,
            members=tuple(
                m for m in s.members if alive(m.kind, m.line, m.name) and in_scope(m.line)
            ),
        )
        for s in cs.spans
    )
    if plan.priority == 1:
        # 业务线已由用户确定：所有跨线歧义随之解除，同线内的指标、取值歧义按剩下的候选重新判定
        ambiguities = tuple(
            a for a in cs.ambiguities if a.kind not in ("cross_line", "line_conflict")
        ) + _same_line_ambiguities(spans)
    else:
        # 被选中的歧义解除；其余歧义原样保留，留给下一次澄清或模型
        ambiguities = tuple(a for a in cs.ambiguities if not _resolved_by(a, plan))
    decision = LineDecision(keep.line, LINE_RULE_CLARIFIED) if plan.priority == 1 else cs.decision
    lines = ((keep.line, 1.0),) if plan.priority == 1 else cs.lines
    return replace(
        cs,
        lines=lines,
        spans=spans,
        decision=decision,
        metrics=metrics,
        dimensions=dims,
        values=values,
        ambiguities=ambiguities,
    )


def _same_line_ambiguities(spans: tuple[MatchSpan, ...]) -> tuple[Ambiguity, ...]:
    """业务线确定后，按精确命中的片段重新判定同线内的指标歧义与取值歧义。"""
    out: list[Ambiguity] = []
    for span in spans:
        if not span.exact:
            continue
        measures = dict.fromkeys(f"{m.line}.{m.name}" for m in span.members if m.kind == "measure")
        dims = dict.fromkeys(
            f"{m.line}.{m.name}" for m in span.members if m.kind == "dimension" and m.via == "value"
        )
        if len(measures) > 1:
            out.append(Ambiguity("metric", span.surface, tuple(measures)))
        if len(dims) > 1:
            out.append(Ambiguity("value", span.surface, tuple(dims)))
    return tuple(out)


def _resolved_by(a: Ambiguity, plan: ClarifyPlan) -> bool:
    """本次澄清的选项覆盖了这条歧义的候选（选项最多 4 个，候选可能更多），就视为已解除。"""
    kind = {2: "metric", 3: "value"}.get(plan.priority)
    refs = {f"{r.line}.{r.name}" for r in plan.refs}
    if kind is None:
        # 模型澄清：选项成员涉及的指标、取值歧义一并解除
        return a.kind in ("metric", "metric_gap", "value") and bool(refs & set(a.candidates))
    return a.kind == kind and refs <= set(a.candidates)


# ---------------------------------------------------------------------------
# 写回：patch
# ---------------------------------------------------------------------------


def _period_of(end: date, grain: Granularity) -> tuple[date, date]:
    if grain == "month":
        return end.replace(day=1), end.replace(day=calendar.monthrange(end.year, end.month)[1])
    return end, end


def apply_choice_to_intent(
    intent: QueryIntent,
    plan: ClarifyPlan,
    choice: str,
    resolved: ResolvedTime,
    index: ContractIndex,
) -> QueryIntent:
    """把时间澄清的选择写回意图。没有显式时间时先把合同默认时间落成显式的相对范围。"""
    members = plan.clarification.option_members
    if choice not in members or plan.measure is None:
        raise ClarifyChoiceError(f"{choice} 不在选项 {members} 内")
    m: Measure = index.measures[plan.measure]
    spec = intent.time
    if spec is None:
        dt = m.default_time
        spec = TimeSpec(range=RelativeRange(token=dt.token, n=dt.n))
    if choice == f"by_{m.time_grain}":
        spec = spec.model_copy(update={"granularity": m.time_grain})
    elif choice == "no_split":
        spec = spec.model_copy(update={"granularity": None})
    elif choice == "period_end":
        start, end = _period_of(resolved.end, m.time_grain)
        spec = TimeSpec(range=AbsoluteRange(start=start, end=end), granularity=None)
    else:
        raise ClarifyChoiceError(f"未知的写回键 {choice}")
    return intent.model_copy(update={"time": spec})
