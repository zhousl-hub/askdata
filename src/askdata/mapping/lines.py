"""业务线的明示说法与否定表达的检出。"""

import re
from dataclasses import dataclass

import ahocorasick_rs

from askdata.contract.models import BusinessLine, Contract
from askdata.textnorm import normalize

_NEGATION_WORDS = (
    "除了",
    "除去",
    "不含",
    "不包括",
    "不包含",
    "排除",
    "剔除",
    "去掉",
    "不要",
    "不算",
)
_NEGATION_AFTER = re.compile(r"^(以外|之外|除外|不算|不要)")
# 否定词与被否定的取值之间最多隔多少个字符，且中间不能有标点
_NEGATION_WINDOW = 8
_PUNCT = re.compile(r"[，,。；;！？!?、]")


@dataclass(frozen=True)
class LineCue:
    line: BusinessLine
    surface: str
    start: int
    end: int


class LineCues:
    """合同里声明的业务线说法（`aliases`）。取最左最长。"""

    def __init__(self, contract: Contract) -> None:
        self._patterns: list[tuple[str, BusinessLine, str]] = []
        for line in contract.lines:
            for alias in line.aliases:
                self._patterns.append((normalize(alias), line.line, alias))
        self._automaton = ahocorasick_rs.AhoCorasick(
            [p[0] for p in self._patterns], matchkind=ahocorasick_rs.MatchKind.LeftmostLongest
        )

    def find(self, text: str, covered: list[tuple[int, int]]) -> list[LineCue]:
        """text 是归一化后的问题。与精确命中重叠的说法不算，如「备件品类」里的「备件」。"""
        cues: list[LineCue] = []
        for idx, start, end in self._automaton.find_matches_as_indexes(text):
            if any(start < c_end and c_start < end for c_start, c_end in covered):
                continue
            _, line, surface = self._patterns[idx]
            cues.append(LineCue(line, surface, start, end))
        return cues


def negated_at(text: str, start: int, end: int) -> bool:
    """位置 [start, end) 的取值是否被否定：前面有否定词（同一子句内），或后面紧跟「以外」。"""
    before = text[max(0, start - _NEGATION_WINDOW) : start]
    clause = _PUNCT.split(before)[-1]
    if any(w in clause for w in _NEGATION_WORDS):
        return True
    return bool(_NEGATION_AFTER.match(text[end : end + 3]))


def negation_count(text: str) -> int:
    return sum(text.count(w) for w in _NEGATION_WORDS)
