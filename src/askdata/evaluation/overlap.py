"""评测题与已验证示例不得重叠。

已验证示例会随合同进入模型提示词，评测题一旦与示例重合，评测就退化成背题。
重叠有两种：问句相同（忽略空白与标点），或期望意图相同。两种都按题目编号报出。
"""

import re
from dataclasses import dataclass

from askdata.evaluation.cases import Case
from askdata.intent.models import QueryIntent

_NOISE = re.compile(r"[\s\u3000，。！？、；：,.!?;:\"'“”‘’（）()]+")


def normalize_question(text: str) -> str:
    return _NOISE.sub("", text).lower()


@dataclass(frozen=True)
class Overlap:
    case_id: str
    kind: str  # question | intent
    example_question: str


def find_overlaps(
    cases: list[Case], examples: list[tuple[str, QueryIntent | None]]
) -> list[Overlap]:
    by_question = {normalize_question(q): q for q, _ in examples}
    out: list[Overlap] = []
    for case in cases:
        for turn in case.turns:
            hit = by_question.get(normalize_question(turn.question))
            if hit is not None:
                out.append(Overlap(case.id, "question", hit))
            if turn.expect.intent is None:
                continue
            for question, intent in examples:
                if intent is not None and intent == turn.expect.intent:
                    out.append(Overlap(case.id, "intent", question))
    return out
