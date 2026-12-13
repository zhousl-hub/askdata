"""时间解析器：把意图里的时间表达解析成绝对闭区间，并为同比、环比、环期平移区间。

依据 spec/03-contracts.md 的 2.5 节与 1.6 节。这是纯函数模块，不读时钟、不连库：
`as_of` 由调用方传入，同样的输入永远得到同样的输出。时间算术只存在于这个模块，
编译器与 SQL 只接受这里算好的绝对日期。

口径约定（首版，记录在 03 的 1.6 节）：
- 财年是自然年，季度是自然季，周从周一起。
- 「本周、本月、本季度、本年」是包含今天的整个自然周期，不截断到今天。
- 「上周、上月、上季度、去年」是上一个完整自然周期。
- 「年初至今」是 1 月 1 日到今天。
- 「近 N 天」是截至昨天的 N 个整日；「近 N 个月」是本月之前的 N 个整月。
  今天与本月的数据通常还没有收齐，不放进滚动窗口。
"""

import calendar as stdlib_calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from askdata.contract.models import CompareKind, DefaultTime, TimeSemantics
from askdata.intent.models import (
    AbsoluteRange,
    RelativeRange,
    ResolvedTime,
    TimeSpec,
)


@dataclass(frozen=True)
class CompanyCalendar:
    """公司日历。解析器与编译器共用同一份。"""

    tz: str = "Asia/Shanghai"
    # 0 为周一
    week_start: int = 0


DEFAULT_CALENDAR = CompanyCalendar()


def local_date(as_of: datetime, cal: CompanyCalendar) -> date:
    """把带时区的时刻换算成公司时区下的日期。不接受无时区的时间，避免隐含的本机时区。"""
    if as_of.tzinfo is None:
        raise ValueError("as_of 必须带时区")
    return as_of.astimezone(ZoneInfo(cal.tz)).date()


# ---------------------------------------------------------------------------
# 日期算术
# ---------------------------------------------------------------------------


def month_end(d: date) -> date:
    return d.replace(day=stdlib_calendar.monthrange(d.year, d.month)[1])


def add_months(d: date, k: int) -> date:
    """平移 k 个月，日号超出目标月份时取月末（3 月 31 日减一个月得 2 月末）。"""
    index = d.year * 12 + (d.month - 1) + k
    year, month = divmod(index, 12)
    day = min(d.day, stdlib_calendar.monthrange(year, month + 1)[1])
    return date(year, month + 1, day)


def _week_start_of(d: date, cal: CompanyCalendar) -> date:
    return d - timedelta(days=(d.weekday() - cal.week_start) % 7)


def _quarter_start(d: date) -> date:
    return date(d.year, 3 * ((d.month - 1) // 3) + 1, 1)


def _is_month_aligned(start: date, end: date) -> bool:
    return start.day == 1 and end == month_end(end)


def _months_between(start: date, end: date) -> int:
    """月对齐区间覆盖的月数。"""
    return (end.year - start.year) * 12 + end.month - start.month + 1


# ---------------------------------------------------------------------------
# 相对时间
# ---------------------------------------------------------------------------


def _resolve_relative(
    token: str, n: int | None, today: date, cal: CompanyCalendar
) -> tuple[date, date]:
    yesterday = today - timedelta(days=1)
    match token:
        case "today":
            return today, today
        case "yesterday":
            return yesterday, yesterday
        case "this_week" | "last_week" | "week_before_last":
            back = {"this_week": 0, "last_week": 1, "week_before_last": 2}[token]
            start = _week_start_of(today, cal) - timedelta(weeks=back)
            return start, start + timedelta(days=6)
        case "this_month" | "last_month" | "month_before_last":
            back = {"this_month": 0, "last_month": 1, "month_before_last": 2}[token]
            start = add_months(today.replace(day=1), -back)
            return start, month_end(start)
        case "this_quarter" | "last_quarter":
            start = add_months(_quarter_start(today), -3 * (1 if token == "last_quarter" else 0))
            return start, month_end(add_months(start, 2))
        case "this_year" | "last_year":
            year = today.year - (1 if token == "last_year" else 0)
            return date(year, 1, 1), date(year, 12, 31)
        case "year_to_date":
            return date(today.year, 1, 1), today
        case "last_n_days":
            if n is None:
                raise ValueError("last_n_days 需要 n")
            return yesterday - timedelta(days=n - 1), yesterday
        case "last_n_months":
            if n is None:
                raise ValueError("last_n_months 需要 n")
            first_of_month = today.replace(day=1)
            return add_months(first_of_month, -n), first_of_month - timedelta(days=1)
    raise ValueError(f"未知的相对时间词 {token}")


def resolve(
    spec: TimeSpec | None,
    default: DefaultTime,
    semantics: TimeSemantics,
    as_of: datetime,
    cal: CompanyCalendar = DEFAULT_CALENDAR,
) -> ResolvedTime:
    """解析时间表达。`spec` 为空时取度量的合同默认时间，并标记来源。"""
    today = local_date(as_of, cal)
    if spec is None:
        start, end = _resolve_relative(default.token, default.n, today, cal)
        return ResolvedTime(start=start, end=end, semantics=semantics, source="contract_default")
    rng = spec.range
    if isinstance(rng, AbsoluteRange):
        start, end = rng.start, rng.end
    elif isinstance(rng, RelativeRange):
        start, end = _resolve_relative(rng.token, rng.n, today, cal)
    else:  # pragma: no cover - 判别联合已穷尽
        raise TypeError(type(rng))
    return ResolvedTime(
        start=start,
        end=end,
        granularity=spec.granularity,
        semantics=semantics,
        source="user_explicit",
    )


# ---------------------------------------------------------------------------
# 对比：平移区间
# ---------------------------------------------------------------------------


def shift_for_compare(resolved: ResolvedTime, kind: CompareKind) -> ResolvedTime:
    """为同比、环比、环期返回平移后的区间，供编译执行同一条查询。

    - 月对齐的区间（整月、整季、整年）按整月平移，结果仍然月对齐。
    - 其他区间逐端点平移，日号超出目标月份时取月末；环期则取紧邻的、等长的前一段。
    """
    start, end = resolved.start, resolved.end
    aligned = _is_month_aligned(start, end)

    if kind == "pop":
        if aligned:
            k = _months_between(start, end)
            new_start, new_end = add_months(start, -k), month_end(add_months(end, -k))
        else:
            length = (end - start).days + 1
            new_end = start - timedelta(days=1)
            new_start = new_end - timedelta(days=length - 1)
    else:
        k = 12 if kind == "yoy" else 1
        new_start = add_months(start, -k)
        new_end = month_end(add_months(end, -k)) if aligned else add_months(end, -k)
    return resolved.model_copy(update={"start": new_start, "end": new_end})
