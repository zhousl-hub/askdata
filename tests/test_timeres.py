"""时间解析器：固定 as_of，结果必须可重复。

固定的「今天」是 2026-12-13（周日），所在周为 12-07 至 12-13，
所在季度为 2026 Q4，上个月为 2026-11。
"""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from askdata.contract.models import DefaultTime
from askdata.intent.models import AbsoluteRange, RelativeRange, ResolvedTime, TimeSpec
from askdata.intent.timeres import (
    DEFAULT_CALENDAR,
    add_months,
    local_date,
    resolve,
    shift_for_compare,
)

SH = ZoneInfo("Asia/Shanghai")
AS_OF = datetime(2026, 12, 13, 14, 35, tzinfo=SH)
DEFAULT = DefaultTime(token="last_month")


def rel(token: str, n: int | None = None, granularity: str | None = None) -> TimeSpec:
    return TimeSpec(range=RelativeRange(token=token, n=n), granularity=granularity)


def span(spec: TimeSpec | None, semantics: str = "period", default: DefaultTime = DEFAULT):
    r = resolve(spec, default, semantics, AS_OF)
    return r.start.isoformat(), r.end.isoformat()


@pytest.mark.parametrize(
    ("token", "n", "expected"),
    [
        ("today", None, ("2026-12-13", "2026-12-13")),
        ("yesterday", None, ("2026-12-12", "2026-12-12")),
        ("this_week", None, ("2026-12-07", "2026-12-13")),
        ("last_week", None, ("2026-11-30", "2026-12-06")),
        ("week_before_last", None, ("2026-11-23", "2026-11-29")),
        ("this_month", None, ("2026-12-01", "2026-12-31")),
        ("last_month", None, ("2026-11-01", "2026-11-30")),
        ("month_before_last", None, ("2026-10-01", "2026-10-31")),
        ("this_quarter", None, ("2026-10-01", "2026-12-31")),
        ("last_quarter", None, ("2026-07-01", "2026-09-30")),
        ("this_year", None, ("2026-01-01", "2026-12-31")),
        ("last_year", None, ("2025-01-01", "2025-12-31")),
        ("year_to_date", None, ("2026-01-01", "2026-12-13")),
        ("last_n_days", 30, ("2026-11-13", "2026-12-12")),
        ("last_n_months", 6, ("2026-06-01", "2026-11-30")),
    ],
)
def test_relative_tokens(token: str, n: int | None, expected: tuple[str, str]) -> None:
    assert span(rel(token, n)) == expected


def test_resolution_is_repeatable() -> None:
    assert span(rel("last_month")) == span(rel("last_month"))


def test_quarter_boundary_in_january() -> None:
    jan = datetime(2027, 1, 5, 9, 0, tzinfo=SH)
    spec = rel("last_quarter")
    r = resolve(spec, DEFAULT, "period", jan)
    assert (r.start, r.end) == (date(2026, 10, 1), date(2026, 12, 31))
    r = resolve(rel("last_month"), DEFAULT, "period", jan)
    assert (r.start, r.end) == (date(2026, 12, 1), date(2026, 12, 31))


def test_as_of_uses_company_timezone() -> None:
    # UTC 的 12-12 20:00 在上海已是 12-13 04:00
    utc_evening = datetime(2026, 12, 12, 20, 0, tzinfo=ZoneInfo("UTC"))
    assert local_date(utc_evening, DEFAULT_CALENDAR) == date(2026, 12, 13)


def test_naive_as_of_is_rejected() -> None:
    with pytest.raises(ValueError, match="时区"):
        local_date(datetime(2026, 12, 13, 12, 0), DEFAULT_CALENDAR)  # noqa: DTZ001


def test_default_time_is_marked_contract_default() -> None:
    r = resolve(None, DefaultTime(token="last_n_months", n=12), "cohort", AS_OF)
    assert (r.start, r.end) == (date(2025, 12, 1), date(2026, 11, 30))
    assert r.source == "contract_default"
    assert r.semantics == "cohort"


def test_explicit_spec_is_marked_user_explicit_and_keeps_granularity() -> None:
    r = resolve(rel("last_n_months", 6, "month"), DEFAULT, "point_in_time", AS_OF)
    assert r.source == "user_explicit"
    assert r.granularity == "month"


def test_absolute_range_passes_through() -> None:
    spec = TimeSpec(range=AbsoluteRange(start=date(2026, 3, 1), end=date(2026, 3, 31)))
    assert span(spec) == ("2026-03-01", "2026-03-31")


def test_add_months_clamps_to_month_end() -> None:
    assert add_months(date(2026, 3, 31), -1) == date(2026, 2, 28)
    assert add_months(date(2028, 2, 29), -12) == date(2027, 2, 28)
    assert add_months(date(2026, 1, 15), -2) == date(2025, 11, 15)


def resolved(start: str, end: str) -> ResolvedTime:
    return ResolvedTime(
        start=date.fromisoformat(start),
        end=date.fromisoformat(end),
        semantics="period",
        source="user_explicit",
    )


@pytest.mark.parametrize(
    ("kind", "start", "end", "expected"),
    [
        # 整月
        ("yoy", "2026-11-01", "2026-11-30", ("2025-11-01", "2025-11-30")),
        ("mom", "2026-11-01", "2026-11-30", ("2026-10-01", "2026-10-31")),
        ("pop", "2026-11-01", "2026-11-30", ("2026-10-01", "2026-10-31")),
        # 3 月环比到 2 月，月末要对齐，不是 2026-02-31
        ("mom", "2026-03-01", "2026-03-31", ("2026-02-01", "2026-02-28")),
        # 整季：环期取上一个整季，同比取去年同季
        ("pop", "2026-07-01", "2026-09-30", ("2026-04-01", "2026-06-30")),
        ("yoy", "2026-07-01", "2026-09-30", ("2025-07-01", "2025-09-30")),
        # 整年
        ("pop", "2025-01-01", "2025-12-31", ("2024-01-01", "2024-12-31")),
        # 非整月区间：逐端点平移，环期取紧邻等长的前一段
        ("yoy", "2026-12-01", "2026-12-13", ("2025-12-01", "2025-12-13")),
        ("mom", "2026-12-01", "2026-12-13", ("2026-11-01", "2026-11-13")),
        ("pop", "2026-11-13", "2026-12-12", ("2026-10-14", "2026-11-12")),
        # 闰日
        ("yoy", "2028-02-01", "2028-02-29", ("2027-02-01", "2027-02-28")),
    ],
)
def test_shift_for_compare(kind: str, start: str, end: str, expected: tuple[str, str]) -> None:
    shifted = shift_for_compare(resolved(start, end), kind)  # type: ignore[arg-type]
    assert (shifted.start.isoformat(), shifted.end.isoformat()) == expected
