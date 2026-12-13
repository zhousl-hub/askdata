"""规则解析器：高频固定问法直接产出 Decision，不调用模型。

依据 spec/modules/M3-意图决策.md 的规则覆盖判定。全部满足才命中，任一不满足即交给模型：

1. 候选中恰好一个指标，且无任何歧义标记（含 cross_line）。
2. 业务线已由 M2 的规则确定。
3. 识别出的片段（指标与取值的精确命中、业务线说法、时间、粒度、对比、分组语气词）之外，
   其余片段只包含规则表里的虚词。

M3 原有的「字符覆盖率不低于阈值」一条已被第 3 条吸收：识别片段加虚词之外没有剩余字符，
覆盖率就是 1。保留阈值只会把「请问上个月的放款金额是多少」这类带客套话的问法误挡在外面。

另外「宁可少命中，不可答错」：只接受精确命中，模糊命中的片段一律交给模型。
规则表映射的固定形状：指标 + 时间、指标 + 维值、指标 + 按 + 维度、指标 + 时间 + 对比词，
可以任意组合，模板编号由实际出现的部分拼成，如 `metric+time+compare`。
"""

import re
from dataclasses import dataclass

from pydantic import ValidationError

from askdata.contract.index import ContractIndex
from askdata.contract.models import CompareKind
from askdata.intent.models import (
    AbsoluteRange,
    Decision,
    Filter,
    Granularity,
    IntentFilterOp,
    QueryIntent,
    RelativeRange,
    TimeSpec,
)
from askdata.mapping.candidates import CandidateSet, MatchSpan, ValueCandidate
from askdata.parsing.timewords import TimeWord, find_time_words

# 维度前的分组语气词。要紧贴在维度词前面
_GROUP_CUE = re.compile(r"(按不同|按各|按|各个|各|每个|每|分)$")
# 规则表里的虚词：疑问、礼貌、连接、否定的衬词。其余任何内容都说明问题超出了固定形状
_VIRTUAL = (
    "是多少",
    "是什么",
    "怎么样",
    "有多少",
    "多少",
    "帮我",
    "请问",
    "查询",
    "统计",
    "查一下",
    "看一下",
    "看看",
    "一下",
    "情况",
    "数据",
    "以及",
    "除了",
    "以外",
    "之外",
    "不含",
    "排除",
    "的话",
    "呢",
    "吗",
    "的",
    "是",
    "和",
    "与",
    "及",
    "跟",
    "看",
    "查",
)
_PUNCT = re.compile(r"[，,。；;！？!?、：:\s]")
_MAX_DIMENSIONS = 2


@dataclass(frozen=True)
class RuleHit:
    decision: Decision
    # 规则模板编号，如 metric+time+compare，进留痕
    template: str


@dataclass(frozen=True)
class RuleMiss:
    # 没命中的原因，进留痕，是调规则表的主要依据
    reason: str


def _overlaps(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def parse_by_rules(cs: CandidateSet, index: ContractIndex) -> RuleHit | RuleMiss:
    kinds = sorted({a.kind for a in cs.ambiguities if a.kind != "value"})
    if kinds:
        return RuleMiss("ambiguity:" + "+".join(kinds))
    line = cs.decision.line
    if line is None:
        return RuleMiss("line_undecided")
    if len(cs.metrics) != 1:
        return RuleMiss(f"metric_count:{len(cs.metrics)}")
    metric = cs.metrics[0]
    if metric.score < 1.0:
        return RuleMiss("metric_not_exact")
    if any(not s.exact for s in cs.spans):
        return RuleMiss("fuzzy_span")
    # 同一个取值指向同线多个维度时，先按指标所在事实表能取到的维度收窄；收窄后仍不唯一才算歧义
    narrowed = _narrow_value_dimensions(cs, index, metric.name)
    if isinstance(narrowed, RuleMiss):
        return narrowed

    used: list[tuple[int, int]] = []
    group_dims: list[str] = []
    filters = _build_filters(tuple(v for v in cs.values if v.dimension in narrowed))

    value_spans = [s for s in cs.spans if any(m.via == "value" for m in s.members)]
    for span in cs.spans:
        used.append((span.start, span.end))
        miss = _check_span(span, cs, value_spans, group_dims, used)
        if miss is not None:
            return miss
    if len(group_dims) > _MAX_DIMENSIONS:
        return RuleMiss("too_many_dimensions")

    words = [
        w for w in find_time_words(cs.text) if not any(_overlaps((w.start, w.end), u) for u in used)
    ]
    parts = _time_parts(words)
    if isinstance(parts, RuleMiss):
        return parts
    used += [(w.start, w.end) for w in words]

    leftover = _leftover(cs.text, used)
    if leftover:
        return RuleMiss(f"leftover:{leftover}")
    time_spec = _time_spec(index, metric.name, parts)
    try:
        intent = QueryIntent(
            line=line,
            metrics=[metric.name],
            dimensions=group_dims,
            time=time_spec,
            filters=filters,
            compare=parts.compare,
        )
    except ValidationError as exc:
        return RuleMiss(f"intent_invalid:{exc.errors()[0]['type']}")
    template = "metric" + "".join(
        part
        for part, present in (
            ("+time", parts.range_ is not None),
            ("+granularity", parts.granularity is not None),
            ("+compare", parts.compare is not None),
            ("+dimension", bool(group_dims)),
            ("+value", bool(filters)),
        )
        if present
    )
    return RuleHit(Decision(kind="answer", intent=intent), template)


def _check_span(
    span: MatchSpan,
    cs: CandidateSet,
    value_spans: list[MatchSpan],
    group_dims: list[str],
    used: list[tuple[int, int]],
) -> RuleMiss | None:
    """逐个命中片段检查它在规则里的角色。返回 RuleMiss 表示这个片段让规则无法确定。"""
    plain_dims = [m for m in span.members if m.kind == "dimension" and m.via != "value"]
    for m in plain_dims:
        before = cs.text[: span.start]
        cue = _GROUP_CUE.search(before)
        if cue is not None:
            used.append((cue.start(), cue.end()))
            if m.name not in group_dims:
                group_dims.append(m.name)
            continue
        # 「华东大区」里的「大区」只是对前面取值的描述，没有分组含义
        if any(v.end == span.start and _same_dimension(v, m.name) for v in value_spans):
            continue
        return RuleMiss(f"dimension_without_cue:{span.surface}")
    return None


def _narrow_value_dimensions(
    cs: CandidateSet, index: ContractIndex, metric: str
) -> RuleMiss | set[str]:
    """取值命中的维度里，指标所在事实表上取得到的那些；每个取值片段必须恰好剩一个。"""
    table = index.measures[metric].table
    line = cs.decision.line
    allowed: set[str] = set()
    for span in cs.spans:
        dims = {m.name for m in span.members if m.via == "value"}
        if not dims:
            continue
        reachable = {
            d for d in dims if line is not None and table in index.dimensions[(line, d)].columns
        }
        if len(reachable) != 1:
            return RuleMiss(f"value_dimension:{span.surface}:{len(reachable)}")
        allowed |= reachable
    return allowed


def _same_dimension(value_span: MatchSpan, dimension: str) -> bool:
    return any(m.via == "value" and m.name == dimension for m in value_span.members)


def _build_filters(values: tuple[ValueCandidate, ...]) -> list[Filter]:
    grouped: dict[tuple[str, IntentFilterOp], list[str]] = {}
    for v in values:
        op: IntentFilterOp = "notEquals" if v.negated else "equals"
        bucket = grouped.setdefault((v.dimension, op), [])
        if v.value not in bucket:
            bucket.append(v.value)
    return [Filter(member=dim, op=op, values=vals) for (dim, op), vals in grouped.items()]


@dataclass(frozen=True)
class _TimeParts:
    range_: RelativeRange | AbsoluteRange | None
    granularity: Granularity | None
    compare: CompareKind | None


def _time_parts(words: list[TimeWord]) -> RuleMiss | _TimeParts:
    ranges = [w for w in words if w.kind == "range"]
    grains = [w for w in words if w.kind == "granularity"]
    compares = [w for w in words if w.kind == "compare"]
    if len(ranges) > 1 or len(grains) > 1 or len(compares) > 1:
        return RuleMiss("multiple_time_words")
    return _TimeParts(
        ranges[0].range_ if ranges else None,
        grains[0].granularity if grains else None,
        compares[0].compare if compares else None,
    )


def _time_spec(index: ContractIndex, metric: str, parts: _TimeParts) -> TimeSpec | None:
    if parts.range_ is None and parts.granularity is None:
        return None
    time_range = parts.range_
    if time_range is None:
        # 只说了「按月」没说时间：时间取合同默认，粒度用用户说的
        dt = index.measures[metric].default_time
        time_range = RelativeRange(token=dt.token, n=dt.n)
    return TimeSpec(range=time_range, granularity=parts.granularity)


def _leftover(text: str, used: list[tuple[int, int]]) -> str:
    """去掉已识别的片段、标点与虚词之后剩下的字符。"""
    mask = [True] * len(text)
    for start, end in used:
        for i in range(start, end):
            mask[i] = False
    rest = "".join(ch if keep else "\0" for ch, keep in zip(text, mask, strict=True))
    for word in sorted(_VIRTUAL, key=len, reverse=True):
        rest = rest.replace(word, "\0" * len(word))
    return _PUNCT.sub("", rest.replace("\0", ""))
