"""召回候选 CandidateSet（03 第 2.4 节）及其组成部分。

每个候选保留来源与分数，排查「为什么选错指标」时先看这里。
"""

from dataclasses import dataclass
from typing import Literal

from askdata.contract.models import BusinessLine
from askdata.mapping.lexicon import MemberKind

AmbiguityKind = Literal[
    "cross_line",  # 词指向两条业务线的成员，且业务线没能判定，优先级最高
    "line_conflict",  # 问题里的确定性证据分属两条线（可能是跨线合并请求）
    "metric",  # 同一个词指向同线多个指标
    "metric_gap",  # 没有精确指标命中，前两名候选分差在阈值内：只是提示，交给模型结合语义判断
    "value",  # 同一个取值指向同线多个维度（「上海」是城市还是省份）
    "multi_negation",  # 多处否定表达，首版只支持单个否定
]


@dataclass(frozen=True)
class Candidate:
    """一个指标或维度候选。"""

    kind: MemberKind
    line: BusinessLine
    name: str
    score: float
    # 得分最高的来源，形如 alias:首逾率、title:放款金额、value:华东、fuzzy:放款额、vector:0.69
    via: str
    # 全部来源，用于看打分是怎么合并出来的
    sources: tuple[str, ...]

    @property
    def qualified(self) -> str:
        return f"{self.line}.{self.name}"


@dataclass(frozen=True)
class ValueCandidate:
    line: BusinessLine
    dimension: str
    # 规范值，过滤时用它而不是用户原文
    value: str
    surface: str
    score: float
    via: str
    # 前面有「除了」「不含」之类的否定表达
    negated: bool = False


@dataclass(frozen=True)
class Ambiguity:
    kind: AmbiguityKind
    term: str
    candidates: tuple[str, ...]


@dataclass(frozen=True)
class LineDecision:
    # 判定出的业务线；没判定出为 None
    line: BusinessLine | None
    # 命中的规则号（M2 业务线判定的五条），None 表示没有命中任何规则
    rule: int | None


@dataclass(frozen=True)
class SpanMember:
    """问题里一个命中片段指向的成员。via 是词条来源：title / alias / homonym / value。"""

    kind: MemberKind
    line: BusinessLine
    name: str
    via: str
    # 维值词条指向的规范值
    value: str | None = None


@dataclass(frozen=True)
class MatchSpan:
    """命中片段及其在归一化问题里的位置（左闭右开），规则解析按它判断覆盖了哪些字符。"""

    start: int
    end: int
    surface: str
    exact: bool
    # 已按可见性与业务线过滤。业务线说法的命中没有成员，只带 line
    members: tuple[SpanMember, ...] = ()
    line: BusinessLine | None = None


@dataclass(frozen=True)
class CandidateSet:
    # 归一化后的问题文本，spans 的位置以它为准
    text: str
    spans: tuple[MatchSpan, ...]
    lines: tuple[tuple[BusinessLine, float], ...]
    decision: LineDecision
    metrics: tuple[Candidate, ...]
    dimensions: tuple[Candidate, ...]
    values: tuple[ValueCandidate, ...]
    # 已验证示例的编号。示例库建好之前恒为空
    examples: tuple[str, ...]
    ambiguities: tuple[Ambiguity, ...]
    # 降级项，如 vector_timeout。非空时留痕必须标记
    degraded: tuple[str, ...]
    # 截断前的候选成员总数（指标加维度）。超过上限时只保留得分最高的前 max_members 个
    members_before_cap: int
    # 候选是否因超过上限被截断
    truncated: bool
    # 因当前用户不可见而被过滤掉的候选数，只进留痕，不进发给模型的载荷
    dropped_invisible: int
    # 精确命中、但全部成员对当前用户不可见的片段原文。非空说明用户明确点名了无权使用的成员，
    # 上游应拒答 no_permission，而不是让问题在剩下的候选上悄悄变成另一个问题
    denied_terms: tuple[str, ...]
    timings_ms: dict[str, float]
