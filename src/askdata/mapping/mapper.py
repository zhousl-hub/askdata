"""映射与打分：把中文问题映射成 CandidateSet。

流程依据 spec/modules/M2-术语理解.md：精确匹配、分词模糊匹配、向量召回、打分合并、
可见性过滤、业务线判定、歧义标记。本模块只产出候选，不决定最终用哪个成员（M3）。

打分规则：
- 精确命中记 1.0，向量与模糊分都不参与排序，所以精确命中的成员一定排在所有非精确成员之前。
- 没有精确命中的成员：模糊分 f（相似度乘 0.9）与向量分 v 同时有时取 0.6f + 0.4v；
  只有模糊分取 f；只有向量分取 0.9v。
- 向量召回只在问题里没有精确命中的指标时才发起（含数字的风控术语在向量空间里太近，
  有精确命中时向量只会引入干扰），维度的向量召回还要求问题里有分组语气词。
"""

import asyncio
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace

import psycopg
from psycopg_pool import AsyncConnectionPool

from askdata.contract.index import ContractIndex
from askdata.contract.models import BusinessLine, Contract
from askdata.mapping.candidates import (
    Ambiguity,
    Candidate,
    CandidateSet,
    LineDecision,
    MatchSpan,
    SpanMember,
    ValueCandidate,
)
from askdata.mapping.embedding import EmbeddingClient, EmbeddingError
from askdata.mapping.fuzzy import FuzzyHit, FuzzyMatcher
from askdata.mapping.lexicon import (
    Hit,
    Lexicon,
    LexiconEntry,
    MemberKind,
    MemberRef,
    entries_from_contract,
)
from askdata.mapping.lines import LineCue, LineCues, negated_at, negation_count
from askdata.mapping.values import ValueDictionary, entries_from_values
from askdata.mapping.vector_search import VectorHit, search
from askdata.parsing.timewords import find_time_words
from askdata.security.context import SecurityContext
from askdata.textnorm import normalize

_GROUP_CUE = re.compile(r"按|分|各|每|哪个|哪些|分别|维度|拆|对比|排名|排行|top|前\d+")
# 紧挨在维度词前面的分组词：「按经销商」「各大区」。个体粒度维度要这种紧挨的分组词，
# 或者名单、排名一类的取用语气，才算用户真的要按它分组
_ATTACHED_CUE = re.compile(r"(按不同|按各|按|各个|各|每个|每|分别按|分)$")
_LIST_CUE = re.compile(
    r"名单|明细|清单|列出|列表|导出|哪家|哪几家|哪些|最高|最低|最多|最少|排名|排行|top|前\d+|逐个|每家"
)


@dataclass(frozen=True)
class MapperConfig:
    # 向量召回取的成员数与候选门槛
    vector_top_k: int = 10
    vector_min_score: float = 0.6
    # 向量召回的等待上限。超时只降级：已得候选照常使用，留痕标记
    vector_timeout_s: float = 1.5
    # 候选输出上限，与 M3 的枚举上限一致
    max_members: int = 40
    # 非精确候选里，前两名分差小于它就标歧义
    gap_threshold: float = 0.05
    fuzzy_weight: float = 0.6
    vector_weight: float = 0.4
    vector_alone_discount: float = 0.9


@dataclass
class _Acc:
    """一个成员或取值累计到的各来源得分。"""

    exact: bool = False
    fuzzy: float = 0.0
    vector: float = 0.0
    sources: list[str] = field(default_factory=list)
    # 得分最高来源的描述
    best_via: str = ""
    best_rank: float = -1.0

    def note(self, via: str, rank: float) -> None:
        self.sources.append(via)
        if rank > self.best_rank:
            self.best_rank, self.best_via = rank, via


@dataclass(frozen=True)
class _Term:
    """问题里的一个词：精确命中或模糊片段，已按可见性过滤后的成员集合。"""

    surface: str
    exact: bool
    start: int
    end: int
    entries: tuple[LexiconEntry, ...]
    # 精确命中为 1，模糊片段为与词条的相似度
    similarity: float = 1.0

    @property
    def lines(self) -> set[BusinessLine]:
        return {e.member.line for e in self.entries}


def _qualified(m: MemberRef) -> str:
    return f"{m.line}.{m.name}"


class Mapper:
    def __init__(
        self,
        contract: Contract,
        dictionary: ValueDictionary,
        embedder: EmbeddingClient,
        pool: AsyncConnectionPool,
        config: MapperConfig | None = None,
    ) -> None:
        self._index = ContractIndex.build(contract)
        self._contract = contract
        self._lexicon = Lexicon(self._entries(contract, dictionary))
        self._fuzzy = FuzzyMatcher(self._lexicon)
        self._cues = LineCues(contract)
        self._embedder = embedder
        self._pool = pool
        self._cfg = config or MapperConfig()
        self._all_lines = tuple(line.line for line in contract.lines)

    @property
    def embed_model(self) -> str:
        return self._embedder.model

    @staticmethod
    def _entries(contract: Contract, dictionary: ValueDictionary) -> list[LexiconEntry]:
        return entries_from_contract(contract) + entries_from_values(contract, dictionary)

    # ------------------------------------------------------------ 入口

    async def map_question(
        self,
        question: str,
        security: SecurityContext,
        previous_line: BusinessLine | None = None,
        context_metrics: tuple[str, ...] = (),
    ) -> CandidateSet:
        timings: dict[str, float] = {}
        text = normalize(question)

        t = time.perf_counter()
        # 时间表达里夹着的取值写法不算命中：「近30天」里的「30天」不是账期取值
        time_spans = [(w.start, w.end) for w in find_time_words(text)]
        hits = [
            h
            for h in self._lexicon.scan(question)
            if not any(t_start <= h.start and h.end <= t_end for t_start, t_end in time_spans)
        ]
        covered = [(h.start, h.end) for h in hits] + time_spans
        cues = self._cues.find(text, covered)
        timings["exact"] = _ms(t)

        t = time.perf_counter()
        fuzzy_hits = self._fuzzy.match(text, covered + [(c.start, c.end) for c in cues])
        timings["fuzzy"] = _ms(t)

        # 精确与模糊的词先按可见性过滤，业务线判定与歧义只基于用户看得到的成员
        dropped = [0]
        denied: list[str] = []
        terms = self._terms(hits, fuzzy_hits, security, dropped, denied)

        degraded: list[str] = []
        vector_hits: list[VectorHit] = []
        if self._need_vector(terms):
            t = time.perf_counter()
            vector_hits, reason = await self._vector(question)
            if reason:
                degraded.append(reason)
            timings["vector"] = _ms(t)

        t = time.perf_counter()
        members, values = self._score(terms, vector_hits, text, security, dropped, question)
        decision = self._decide_line(cues, security, terms, members, previous_line)
        members, values = self._restrict(members, values, decision.line)
        metrics, dims, truncated = self._split(members)
        dims = self._gate_dimensions(dims, values, terms, text)
        metrics = self._prefer_cohort_metrics(metrics, dims, security)
        members_before_cap = len(members)
        # 指标的事实表上够不着的维度，其取值既不构成歧义，也不交给模型去选
        tables = self._tables(metrics, decision.line, context_metrics)
        values = [v for v in values if self._reachable(v.line, v.dimension, tables)]
        ambiguities = self._ambiguities(terms, metrics, values, decision, text, cues, tables)
        timings["score"] = _ms(t)
        timings["total"] = sum(v for k, v in timings.items() if k != "total")

        return CandidateSet(
            text=text,
            spans=self._spans(terms, cues, decision.line),
            lines=self._line_scores(decision, metrics, dims, values),
            decision=decision,
            metrics=tuple(metrics),
            dimensions=tuple(dims),
            values=tuple(values),
            examples=(),
            ambiguities=tuple(ambiguities),
            degraded=tuple(degraded),
            members_before_cap=members_before_cap,
            truncated=truncated,
            dropped_invisible=dropped[0],
            denied_terms=tuple(dict.fromkeys(denied)),
            timings_ms={k: round(v, 1) for k, v in timings.items()},
        )

    @staticmethod
    def _spans(
        terms: list[_Term], cues: list[LineCue], line: BusinessLine | None
    ) -> tuple[MatchSpan, ...]:
        """命中片段按位置排序；业务线已定时只保留该线的成员。"""
        spans: list[MatchSpan] = []
        for t in terms:
            members = tuple(
                SpanMember(e.member.kind, e.member.line, e.member.name, e.via, e.value)
                for e in t.entries
                if line is None or e.member.line == line
            )
            if members:
                spans.append(MatchSpan(t.start, t.end, t.surface, t.exact, members))
        spans += [MatchSpan(c.start, c.end, c.surface, True, (), c.line) for c in cues]
        return tuple(sorted(spans, key=lambda s: (s.start, s.end)))

    # ------------------------------------------------------------ 可见性

    def _visible(self, member: MemberRef, security: SecurityContext) -> bool:
        if member.kind == "measure":
            vm = security.visible_measures
            return vm is None or member.name in vm
        vd = security.visible_dimensions
        return vd is None or (member.line, member.name) in vd

    def _terms(
        self,
        hits: list[Hit],
        fuzzy_hits: list[FuzzyHit],
        security: SecurityContext,
        dropped: list[int],
        denied: list[str],
    ) -> list[_Term]:
        out: list[_Term] = []
        raw: list[_Term] = [_Term(h.term, True, h.start, h.end, h.entries) for h in hits]
        raw += [_Term(f.token, False, f.start, f.end, f.entries, f.similarity) for f in fuzzy_hits]
        for term in raw:
            visible = tuple(e for e in term.entries if self._visible(e.member, security))
            dropped[0] += len(term.entries) - len(visible)
            if visible:
                out.append(replace(term, entries=visible))
            elif term.exact and term.entries:
                denied.append(term.surface)
        return out

    # ------------------------------------------------------------ 向量

    def _need_vector(self, terms: list[_Term]) -> bool:
        return not any(t.exact and e.member.kind == "measure" for t in terms for e in t.entries)

    async def _vector(self, question: str) -> tuple[list[VectorHit], str | None]:
        """失败只降级：向量召回是增强项，已得的精确与模糊候选照常使用，留痕里写明原因。"""
        try:
            async with asyncio.timeout(self._cfg.vector_timeout_s):
                (vec,) = await self._embedder.embed([question])
                hits = await search(self._pool, vec, self._embedder.model, self._cfg.vector_top_k)
        except TimeoutError:
            return [], "vector_timeout"
        except (EmbeddingError, psycopg.Error, OSError) as exc:
            return [], f"vector_error:{type(exc).__name__}"
        return [h for h in hits if h.score >= self._cfg.vector_min_score], None

    # ------------------------------------------------------------ 打分

    def _score(
        self,
        terms: list[_Term],
        vector_hits: list[VectorHit],
        text: str,
        security: SecurityContext,
        dropped: list[int],
        question: str,
    ) -> tuple[dict[tuple[MemberKind, BusinessLine, str], Candidate], list[ValueCandidate]]:
        acc: dict[tuple[MemberKind, BusinessLine, str], _Acc] = defaultdict(_Acc)
        val_acc: dict[tuple[BusinessLine, str, str], _Acc] = {}
        val_meta: dict[tuple[BusinessLine, str, str], tuple[str, bool]] = {}

        for term in terms:
            for e in term.entries:
                if e.via == "value" and e.value is not None:
                    key = (e.member.line, e.member.name, e.value)
                    a = val_acc.setdefault(key, _Acc())
                    fz = self._fuzzy_score(term)
                    via = f"value:{e.surface}" if term.exact else f"fuzzy:{term.surface}"
                    self._note(a, term.exact, fz, via)
                    val_meta[key] = (e.surface, negated_at(text, term.start, term.end))
                    # 取值命中同时说明问题涉及这个维度
                    self._note(
                        acc[("dimension", e.member.line, e.member.name)], term.exact, fz, via
                    )
                else:
                    a = acc[(e.member.kind, e.member.line, e.member.name)]
                    via = f"{e.via}:{e.surface}" if term.exact else f"fuzzy:{term.surface}"
                    self._note(a, term.exact, self._fuzzy_score(term), via)

        want_dim_vector = bool(_GROUP_CUE.search(question.lower())) and not any(
            t.exact and e.member.kind == "dimension" for t in terms for e in t.entries
        )
        for vh in vector_hits:
            if vh.kind == "dimension" and not want_dim_vector:
                continue
            member = MemberRef(vh.kind, vh.line, vh.name)
            if not self._visible(member, security):
                dropped[0] += 1
                continue
            a = acc[(vh.kind, vh.line, vh.name)]
            a.vector = max(a.vector, vh.score)
            a.note(f"vector:{vh.score:.2f}", vh.score * 0.5)

        members = {k: self._finalize_member(k, a) for k, a in acc.items() if self._keep(a)}
        values = [
            ValueCandidate(
                line=k[0],
                dimension=k[1],
                value=k[2],
                surface=val_meta[k][0],
                score=self._final(a),
                via=a.best_via,
                negated=val_meta[k][1],
            )
            for k, a in val_acc.items()
        ]
        values.sort(key=lambda v: (-v.score, v.line, v.dimension, v.value))
        return members, values

    @staticmethod
    def _fuzzy_score(term: _Term) -> float:
        return 1.0 if term.exact else round(0.9 * term.similarity, 3)

    @staticmethod
    def _note(a: _Acc, exact: bool, score: float, via: str) -> None:
        if exact:
            a.exact = True
            a.note(via, 1.0)
        else:
            a.fuzzy = max(a.fuzzy, score)
            a.note(via, score)

    def _final(self, a: _Acc) -> float:
        if a.exact:
            return 1.0
        c = self._cfg
        if a.fuzzy and a.vector:
            return round(c.fuzzy_weight * a.fuzzy + c.vector_weight * a.vector, 3)
        if a.fuzzy:
            return round(a.fuzzy, 3)
        return round(c.vector_alone_discount * a.vector, 3)

    @staticmethod
    def _keep(a: _Acc) -> bool:
        return a.exact or a.fuzzy > 0 or a.vector > 0

    def _finalize_member(self, key: tuple[MemberKind, BusinessLine, str], a: _Acc) -> Candidate:
        kind, line, name = key
        return Candidate(
            kind=kind,
            line=line,
            name=name,
            score=self._final(a),
            via=a.best_via,
            sources=tuple(dict.fromkeys(a.sources)),
        )

    # ------------------------------------------------------------ 业务线

    def _decide_line(
        self,
        cues: list[LineCue],
        security: SecurityContext,
        terms: list[_Term],
        members: dict[tuple[MemberKind, BusinessLine, str], Candidate],
        previous_line: BusinessLine | None,
    ) -> LineDecision:
        # 1 用户明示
        named = {c.line for c in cues}
        if len(named) == 1:
            return LineDecision(next(iter(named)), 1)
        if len(named) > 1:
            return LineDecision(None, 1)
        # 2 权限收敛：该用户只对一条线有可见成员。这是事实不是猜测
        reachable = self._reachable_lines(security)
        if len(reachable) == 1:
            return LineDecision(next(iter(reachable)), 2)
        # 3 候选投票：确定性证据都落在同一条线
        decisive = {next(iter(t.lines)) for t in terms if len(t.lines) == 1}
        decisive |= self._vector_decisive(members)
        if len(decisive) == 1:
            return LineDecision(next(iter(decisive)), 3)
        if len(decisive) > 1:
            return LineDecision(None, None)
        # 4 上一轮延续
        if previous_line is not None and previous_line in reachable:
            return LineDecision(previous_line, 4)
        return LineDecision(None, None)

    @staticmethod
    def _vector_decisive(
        members: dict[tuple[MemberKind, BusinessLine, str], Candidate],
    ) -> set[BusinessLine]:
        """只有向量证据的指标候选，全部落在同一条线时才算确定性证据。"""
        lines = {
            c.line
            for c in members.values()
            if c.kind == "measure" and all(s.startswith("vector:") for s in c.sources)
        }
        return lines if len(lines) == 1 else set()

    def _reachable_lines(self, security: SecurityContext) -> set[BusinessLine]:
        out: set[BusinessLine] = set()
        for line in self._contract.lines:
            vm = security.visible_measures
            if any(vm is None or m.name in vm for m in line.measures):
                out.add(line.line)
        return out

    def _restrict(
        self,
        members: dict[tuple[MemberKind, BusinessLine, str], Candidate],
        values: list[ValueCandidate],
        line: BusinessLine | None,
    ) -> tuple[dict[tuple[MemberKind, BusinessLine, str], Candidate], list[ValueCandidate]]:
        if line is None:
            return members, values
        return (
            {k: c for k, c in members.items() if c.line == line},
            [v for v in values if v.line == line],
        )

    def _split(
        self, members: dict[tuple[MemberKind, BusinessLine, str], Candidate]
    ) -> tuple[list[Candidate], list[Candidate], bool]:
        ranked = sorted(members.values(), key=lambda c: (-c.score, c.line, c.name))
        truncated = len(ranked) > self._cfg.max_members
        ranked = ranked[: self._cfg.max_members]
        return (
            [c for c in ranked if c.kind == "measure"],
            [c for c in ranked if c.kind == "dimension"],
            truncated,
        )

    def _gate_dimensions(
        self,
        dims: list[Candidate],
        values: list[ValueCandidate],
        terms: list[_Term],
        text: str,
    ) -> list[Candidate]:
        """没有分组语气的问题，不把维度词当成分组候选交给模型。

        「我们渠道的申请件数」里的「渠道」是对范围的描述，不是分组；个体粒度的维度（经销商名称）
        要紧挨着分组词或带名单、排名的语气才保留，否则「我辖区经销商的回款率」会被当成名单导出。
        队列与账龄两个轴、取值要过滤的维度不受影响（过滤的白名单要用它）。
        向量与模糊来源的候选没有命中位置，原样保留。
        """
        has_cue = bool(_GROUP_CUE.search(text) or _LIST_CUE.search(text))
        filtered = {(v.line, v.dimension) for v in values}
        out: list[Candidate] = []
        for c in dims:
            dim = self._index.dimensions[(c.line, c.name)]
            via = {
                id(t): {
                    e.via
                    for e in t.entries
                    if e.member.kind == "dimension"
                    and (e.member.line, e.member.name) == (c.line, c.name)
                    and e.via != "value"
                }
                for t in terms
            }
            hits = [t for t in terms if via[id(t)]]
            if dim.role is not None or not hits or (c.line, c.name) in filtered:
                out.append(c)
            elif dim.grain == "individual":
                attached = any(_ATTACHED_CUE.search(text[: t.start]) for t in hits)
                if attached or _LIST_CUE.search(text):
                    out.append(c)
            elif has_cue or any("title" not in v for v in via.values() if v):
                # 别名里常写着取值的说法（「A级」），不是维度的名称词，不据此判断是否分组
                out.append(c)
        return out

    def _prefer_cohort_metrics(
        self, metrics: list[Candidate], dims: list[Candidate], security: SecurityContext
    ) -> list[Candidate]:
        """同时点名队列轴与账龄轴，且指标有登记的队列版本时，按队列版本理解。

        「M3+ 在 MOB4 是多少」问的是某个队列在某个账龄上的表现；M3+ 逾期率是时点余额口径，
        没有队列与账龄两个轴。队列版本与两个轴的名字都取自合同，不在代码里写死。
        """
        exact = {(c.line, c.name) for c in dims if c.score >= 1.0}
        taken = {(c.line, c.name) for c in metrics}
        out: list[Candidate] = []
        for c in metrics:
            sibling = self._cohort_sibling(c, exact, security) if c.score >= 1.0 else None
            if sibling is None:
                out.append(c)
            elif (c.line, sibling) not in taken:
                taken.add((c.line, sibling))
                via = f"axes:{c.name}"
                out.append(Candidate("measure", c.line, sibling, c.score, via, (via,)))
        return out

    def _cohort_sibling(
        self, c: Candidate, exact_dims: set[tuple[BusinessLine, str]], security: SecurityContext
    ) -> str | None:
        name = self._index.measures[c.name].cohort_variant
        axes = self._index.measures[name].cohort_dimension if name else None
        if (
            name is not None
            and axes is not None
            and (c.line, axes.cohort) in exact_dims
            and (c.line, axes.age) in exact_dims
            and self._visible(MemberRef("measure", c.line, name), security)
        ):
            return name
        return None

    def _line_scores(
        self,
        decision: LineDecision,
        metrics: list[Candidate],
        dims: list[Candidate],
        values: list[ValueCandidate],
    ) -> tuple[tuple[BusinessLine, float], ...]:
        if decision.line is not None:
            return ((decision.line, 1.0),)
        best: dict[BusinessLine, float] = {}
        for c in [*metrics, *dims]:
            best[c.line] = max(best.get(c.line, 0.0), c.score)
        for v in values:
            best[v.line] = max(best.get(v.line, 0.0), v.score)
        return tuple(sorted(best.items(), key=lambda kv: (-kv[1], kv[0])))

    # ------------------------------------------------------------ 歧义

    def _ambiguities(
        self,
        terms: list[_Term],
        metrics: list[Candidate],
        values: list[ValueCandidate],
        decision: LineDecision,
        text: str,
        cues: list[LineCue],
        tables: set[str],
    ) -> list[Ambiguity]:
        out: list[Ambiguity] = []
        named = sorted({c.line for c in cues})
        if len(named) > 1:
            out.append(Ambiguity("line_conflict", "明示多条业务线", tuple(named)))
        elif decision.line is None:
            out += self._cross_line(terms, decision)
        else:
            out += self._same_line(terms, decision.line, metrics, values, tables)
        if negation_count(text) > 1:
            out.append(Ambiguity("multi_negation", "否定", ()))
        return out

    def _tables(
        self,
        metrics: list[Candidate],
        line: BusinessLine | None,
        context_metrics: tuple[str, ...],
    ) -> set[str]:
        """本次查询可能用到的事实表：候选指标的表，加上追问时沿用的上一轮指标的表。"""
        names = (*(c.name for c in metrics if line is None or c.line == line), *context_metrics)
        return {self._index.measures[n].table for n in names if n in self._index.measures}

    def _reachable(self, line: BusinessLine, dimension: str, tables: set[str]) -> bool:
        """维度在任一候选指标的事实表上可达；没有指标可参照时不限制。"""
        dim = self._index.dimensions.get((line, dimension))
        return not tables or dim is None or any(t in dim.columns for t in tables)

    def _cross_line(self, terms: list[_Term], decision: LineDecision) -> list[Ambiguity]:
        multi = [t for t in terms if t.exact and len(t.lines) > 1]
        # 指标词放前面：它最影响口径
        multi.sort(key=lambda t: (not any(e.member.kind == "measure" for e in t.entries), t.start))
        out = [
            Ambiguity(
                "cross_line",
                t.surface,
                tuple(dict.fromkeys(_qualified(e.member) for e in t.entries)),
            )
            for t in multi
        ]
        conflict = {next(iter(t.lines)) for t in terms if len(t.lines) == 1}
        if len(conflict) > 1:
            out.append(Ambiguity("line_conflict", "", tuple(sorted(conflict))))
        return out

    def _same_line(
        self,
        terms: list[_Term],
        line: BusinessLine,
        metrics: list[Candidate],
        values: list[ValueCandidate],
        tables: set[str],
    ) -> list[Ambiguity]:
        out: list[Ambiguity] = []
        for t in terms:
            if not t.exact:
                continue
            ms = tuple(
                dict.fromkeys(
                    _qualified(e.member)
                    for e in t.entries
                    if e.member.kind == "measure" and e.member.line == line
                )
            )
            if len(ms) > 1:
                out.append(Ambiguity("metric", t.surface, ms))
            dims = tuple(
                dict.fromkeys(
                    _qualified(e.member)
                    for e in t.entries
                    if e.via == "value"
                    and e.member.line == line
                    and self._reachable(line, e.member.name, tables)
                )
            )
            if len(dims) > 1:
                out.append(Ambiguity("value", t.surface, dims))
        # 没有精确指标命中时，第一名与第二名分差过小也要标出
        if metrics and metrics[0].score < 1.0 and len(metrics) > 1:
            gap = metrics[0].score - metrics[1].score
            if gap < self._cfg.gap_threshold:
                out.append(
                    Ambiguity("metric_gap", "分差", (metrics[0].qualified, metrics[1].qualified))
                )
        return out


def _ms(start: float) -> float:
    return (time.perf_counter() - start) * 1000
