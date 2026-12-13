"""分词模糊匹配：对精确匹配没有覆盖的片段，用编辑距离与包含关系找近似词条。

jieba 加载合同词典作为用户词典，含数字与符号的术语不会被切坏；
精确命中与业务线说法占掉的位置不再交给 jieba。
"""

import re
from dataclasses import dataclass

import jieba
from rapidfuzz import process
from rapidfuzz.distance import Levenshtein

from askdata.mapping.lexicon import Lexicon, LexiconEntry

# 不参与模糊匹配的功能词与问法套话
_STOP = frozenset(
    {
        *("的", "了", "是", "在", "和", "与", "及", "或", "有", "吗", "呢", "啊", "按", "各"),
        *("多少", "怎么样", "如何", "情况", "看", "查", "查询", "统计", "显示", "帮我", "请问"),
        *("一下", "每", "分别", "哪个", "哪些", "是否", "以及", "对比", "趋势", "排名", "前"),
        *("最高", "最低", "变化"),
    }
)
# 时间与对比用语由时间解析器处理，不当作术语
_TIME_WORD = re.compile(
    r"^(上上?|本|这|去|今|前|近|过去|最近)?\d*个?(周|星期|月份?|季度?|年度?|天|日|期间)(以来|内|初|底)?$|"
    r"^(同比|环比|年初至今|今年以来|昨天|今天|去年同期|上月|本月|上周|本周|上年|本年|当月)$"
)


@dataclass(frozen=True)
class FuzzyHit:
    token: str
    start: int
    end: int
    term: str
    # 0 到 1 的相似度
    similarity: float
    entries: tuple[LexiconEntry, ...]


class FuzzyMatcher:
    # 编辑距离相似度下限
    MIN_SIMILARITY = 0.75
    # 每个片段最多保留的近似词条数，防止一个泛词牵出一大片
    MAX_PER_TOKEN = 5

    def __init__(self, lexicon: Lexicon) -> None:
        self._lexicon = lexicon
        self._terms = list(lexicon.terms)
        self._tokenizer = jieba.Tokenizer()
        for term in self._terms:
            # 词频给得足够高，保证合同词条整体切出
            self._tokenizer.add_word(term, freq=1_000_000)

    def match(self, text: str, covered: list[tuple[int, int]]) -> list[FuzzyHit]:
        """text 是归一化后的问题；covered 是已被精确匹配占用的区间。

        相邻的、未被占用的词连成一段，在段内由长到短枚举连续的子段去比：
        「除了华通汽车以外」里先比整段，没有近似词条再缩短，最终「华通汽车」整体命中，
        不会让「汽车」单独去匹配别的渠道。已命中的子段不再被更短的子段重复使用。
        """
        hits: list[FuzzyHit] = []
        for run in self._runs(text, covered):
            used = [False] * len(run)
            for width in range(len(run), 0, -1):
                for i in range(len(run) - width + 1):
                    if any(used[i : i + width]):
                        continue
                    start, end = run[i][1], run[i + width - 1][2]
                    if end - start < 2:
                        continue
                    near = self._near(text[start:end], start, end)
                    if near:
                        hits.extend(near)
                        used[i : i + width] = [True] * width
        return hits

    def _runs(self, text: str, covered: list[tuple[int, int]]) -> list[list[tuple[str, int, int]]]:
        runs: list[list[tuple[str, int, int]]] = []
        current: list[tuple[str, int, int]] = []
        for token, start, end in self._tokenizer.tokenize(text, HMM=False):
            if self._eligible(token, start, end, covered) and (
                not current or current[-1][2] == start
            ):
                current.append((token, start, end))
                continue
            if current:
                runs.append(current)
                current = []
            if self._eligible(token, start, end, covered):
                current.append((token, start, end))
        if current:
            runs.append(current)
        return runs

    @staticmethod
    def _eligible(token: str, start: int, end: int, covered: list[tuple[int, int]]) -> bool:
        if token in _STOP or _TIME_WORD.match(token):
            return False
        if token.isdigit() or not any(ch.isalnum() for ch in token):
            return False
        return not any(start < c_end and c_start < end for c_start, c_end in covered)

    def _near(self, token: str, start: int, end: int) -> list[FuzzyHit]:
        scored: dict[str, float] = {
            term: sim
            for term, sim, _ in process.extract(
                token,
                self._terms,
                scorer=Levenshtein.normalized_similarity,
                score_cutoff=self.MIN_SIMILARITY,
                limit=self.MAX_PER_TOKEN,
            )
        }
        # 包含关系：「华通汽车」包含于「sp-华通汽车」
        for term in self._terms:
            short, long_ = (token, term) if len(token) <= len(term) else (term, token)
            # 包含关系只在较短一方至少三个字符时成立：「客户」不能算「客户数」的近似
            if len(short) >= 3 and short in long_ and token != term:
                sim = 0.7 + 0.3 * len(short) / len(long_)
                scored[term] = max(scored.get(term, 0.0), sim)
        ranked = sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))[: self.MAX_PER_TOKEN]
        return [
            FuzzyHit(token, start, end, term, round(sim, 3), self._lexicon.entries_for(term))
            for term, sim in ranked
        ]
