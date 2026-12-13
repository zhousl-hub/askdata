"""规则解析用的时间、粒度与对比词识别。

只识别固定写法，认不出的一律不碰，由模型路径处理。输入是归一化后的问题（见 textnorm），
输出相对时间词或明确的自然月/自然年，日期算术仍只在 intent/timeres.py。
"""

import calendar
import re
from dataclasses import dataclass
from datetime import date

from askdata.contract.models import CompareKind, RelativeToken
from askdata.intent.models import AbsoluteRange, Granularity, RelativeRange

_CN_DIGITS = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
    "十一": 11,
    "十二": 12,
}
_NUM = r"(\d{1,3}|十二|十一|十|[一二两三四五六七八九])"

# 固定词到相对时间词；长的写在前面，避免「上上周」被「上周」截断
_FIXED: list[tuple[str, RelativeToken]] = [
    ("上上个月", "month_before_last"),
    ("上上月", "month_before_last"),
    ("上个月", "last_month"),
    ("上月", "last_month"),
    ("本月", "this_month"),
    ("这个月", "this_month"),
    ("当月", "this_month"),
    ("上上周", "week_before_last"),
    ("上上个星期", "week_before_last"),
    ("上周", "last_week"),
    ("上个星期", "last_week"),
    ("上星期", "last_week"),
    ("本周", "this_week"),
    ("这周", "this_week"),
    ("本星期", "this_week"),
    ("上个季度", "last_quarter"),
    ("上季度", "last_quarter"),
    ("本季度", "this_quarter"),
    ("这个季度", "this_quarter"),
    ("当季度", "this_quarter"),
    ("年初至今", "year_to_date"),
    ("今年以来", "year_to_date"),
    ("今年累计", "year_to_date"),
    ("今年", "this_year"),
    ("本年度", "this_year"),
    ("本年", "this_year"),
    ("去年", "last_year"),
    ("上年度", "last_year"),
    ("上一年", "last_year"),
    ("今天", "today"),
    ("昨天", "yesterday"),
]
_FIXED_RE = re.compile("|".join(re.escape(w) for w, _ in _FIXED))
_FIXED_MAP = dict(_FIXED)

_LAST_N = re.compile(rf"(?:最近|近|过去){_NUM}(?:个)?(天|日|月)")
_HALF_YEAR = re.compile(r"(?:最近|近|过去)半年")
_ABS_MONTH = re.compile(r"(\d{4})(?:年|-)(\d{1,2})月?")
_ABS_YEAR = re.compile(r"(\d{4})年(?!\d)")
_GRAIN = re.compile(r"(?:按|每|逐)(日|天|周|星期|个月|月|季度|季|年)")
_GRAIN_MAP: dict[str, Granularity] = {
    "日": "day",
    "天": "day",
    "周": "week",
    "星期": "week",
    "个月": "month",
    "月": "month",
    "季度": "quarter",
    "季": "quarter",
    "年": "year",
}
_COMPARE: dict[str, CompareKind] = {"同比": "yoy", "环比": "mom"}
_COMPARE_RE = re.compile("|".join(_COMPARE))


@dataclass(frozen=True)
class TimeWord:
    start: int
    end: int
    # range / granularity / compare 三类，payload 对应相应的值
    kind: str
    range_: RelativeRange | AbsoluteRange | None = None
    granularity: Granularity | None = None
    compare: CompareKind | None = None


def _number(text: str) -> int:
    return int(text) if text.isdigit() else _CN_DIGITS[text]


def find_time_words(text: str) -> list[TimeWord]:
    """识别时间范围、分组粒度与对比词。相互重叠时先到先得，位置靠前、写法更长的优先。"""
    found: list[TimeWord] = []
    for m in _ABS_MONTH.finditer(text):
        year, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12:
            last = calendar.monthrange(year, month)[1]
            found.append(
                TimeWord(
                    m.start(),
                    m.end(),
                    "range",
                    range_=AbsoluteRange(start=date(year, month, 1), end=date(year, month, last)),
                )
            )
    for m in _ABS_YEAR.finditer(text):
        year = int(m.group(1))
        found.append(
            TimeWord(
                m.start(),
                m.end(),
                "range",
                range_=AbsoluteRange(start=date(year, 1, 1), end=date(year, 12, 31)),
            )
        )
    for m in _LAST_N.finditer(text):
        n = _number(m.group(1))
        token: RelativeToken = "last_n_months" if m.group(2) == "月" else "last_n_days"
        found.append(TimeWord(m.start(), m.end(), "range", range_=RelativeRange(token=token, n=n)))
    found += [
        TimeWord(m.start(), m.end(), "range", range_=RelativeRange(token="last_n_months", n=6))
        for m in _HALF_YEAR.finditer(text)
    ]
    found += [
        TimeWord(m.start(), m.end(), "range", range_=RelativeRange(token=_FIXED_MAP[m.group(0)]))
        for m in _FIXED_RE.finditer(text)
    ]
    found += [
        TimeWord(m.start(), m.end(), "granularity", granularity=_GRAIN_MAP[m.group(1)])
        for m in _GRAIN.finditer(text)
    ]
    found += [
        TimeWord(m.start(), m.end(), "compare", compare=_COMPARE[m.group(0)])
        for m in _COMPARE_RE.finditer(text)
    ]
    # 去重叠：同起点取更长的，起点靠前的优先
    found.sort(key=lambda w: (w.start, -(w.end - w.start)))
    out: list[TimeWord] = []
    for w in found:
        if out and w.start < out[-1].end:
            continue
        out.append(w)
    return out
