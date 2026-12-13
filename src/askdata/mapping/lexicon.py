"""词典：把合同里的词条与它们指向的成员建成 Aho-Corasick 自动机。

依据 spec/modules/M2-术语理解.md。词条来自指标与维度的标题、别名，以及指标登记的跨线同名词；
维值词条由 `values.entries_from_values` 从维值字典（T11）生成，调用方拼接后一并建词典。
词典是合同的派生物，合同变更后必须重建。

匹配取最左最长：「M1+ 迁徙率」命中整词，而不是先切出「M1」。
"""

from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

import ahocorasick_rs

from askdata.contract.models import BusinessLine, Contract
from askdata.textnorm import normalize

MemberKind = Literal["measure", "dimension"]
# 词条来源：标题、别名、跨线同名词、维值
Via = Literal["title", "alias", "homonym", "value"]


@dataclass(frozen=True)
class MemberRef:
    kind: MemberKind
    line: BusinessLine
    name: str


@dataclass(frozen=True)
class LexiconEntry:
    # 归一化后的词条，自动机里实际匹配的字符串
    term: str
    # 合同里的原始写法，回答与留痕里展示用
    surface: str
    member: MemberRef
    via: Via
    # 维值词条指向的规范值；其余来源为空
    value: str | None = None


@dataclass(frozen=True)
class Hit:
    """问题里命中的一个词条。位置是归一化文本中的下标，左闭右开。"""

    start: int
    end: int
    term: str
    entries: tuple[LexiconEntry, ...]


def entries_from_contract(contract: Contract) -> list[LexiconEntry]:
    out: list[LexiconEntry] = []

    def add(surface: str, member: MemberRef, via: Via) -> None:
        out.append(LexiconEntry(normalize(surface), surface, member, via))

    for line in contract.lines:
        for m in line.measures:
            ref = MemberRef("measure", m.line, m.name)
            add(m.title, ref, "title")
            for alias in m.aliases:
                add(alias, ref, "alias")
            for word in m.cross_line_homonym:
                add(word, ref, "homonym")
        for d in line.dimensions:
            ref = MemberRef("dimension", d.line, d.name)
            add(d.title, ref, "title")
            for alias in d.aliases:
                add(alias, ref, "alias")
    return out


class Lexicon:
    def __init__(self, entries: list[LexiconEntry]) -> None:
        by_term: dict[str, list[LexiconEntry]] = defaultdict(list)
        for e in entries:
            by_term[e.term].append(e)
        self._by_term = {t: tuple(es) for t, es in by_term.items()}
        # 词条列表固定一次排序，自动机的模式下标才可复现
        self._terms = sorted(self._by_term)
        self._automaton = ahocorasick_rs.AhoCorasick(
            self._terms, matchkind=ahocorasick_rs.MatchKind.LeftmostLongest
        )

    @classmethod
    def from_contract(cls, contract: Contract) -> "Lexicon":
        return cls(entries_from_contract(contract))

    @property
    def terms(self) -> tuple[str, ...]:
        return tuple(self._terms)

    def entries_for(self, term: str) -> tuple[LexiconEntry, ...]:
        return self._by_term.get(term, ())

    def scan(self, text: str) -> list[Hit]:
        """扫描问题，返回最左最长、互不重叠的命中。"""
        normalized = normalize(text)
        hits: list[Hit] = []
        for idx, start, end in self._automaton.find_matches_as_indexes(normalized):
            term = self._terms[idx]
            hits.append(Hit(start, end, term, self._by_term[term]))
        return hits

    def shared_terms(self) -> dict[str, tuple[MemberRef, ...]]:
        """指向多个不同成员的词条。同线内的是易混指标，跨线的是跨线同名词，都要在映射阶段处理。"""
        out: dict[str, tuple[MemberRef, ...]] = {}
        for term, es in self._by_term.items():
            members = tuple(dict.fromkeys(e.member for e in es))
            if len(members) > 1:
                out[term] = members
        return out
