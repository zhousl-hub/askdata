"""post_compute：在 Python 里用 Decimal 完成比率相除、具名函数与增长率。

SQL 只取分量。分组行逐行相除；合计行先把分量加总再相除，永远不对各行比率取平均。
分母为空或为 0 时结果是 None，与值为 0 区分开，由回答层写明。
"""

import calendar
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from askdata.compile.functions import FUNCTIONS
from askdata.compile.models import CompiledQuery, MeasureOutput
from askdata.intent.timeres import add_months, month_end

Row = dict[str, Any]


@dataclass(frozen=True)
class ResultTable:
    rows: list[Row]
    # 合计行。分量不可加（去重计数）、时点类按时间分组、或结果被截断时为 None
    total: Row | None
    measures: tuple[str, ...]
    # 是否执行了对比。growth 列只在对比时出现
    compared: bool
    # SQL 实际取回的分组数（Python 排序截断之前），用于判断结果是否可能被截断
    fetched: int


def to_decimal(value: object) -> Decimal | None:
    """数仓取回的数值一律解析为 Decimal。float 不允许出现：它已经丢过精度，补救不了。"""
    if value is None:
        return None
    if isinstance(value, bool | float):
        raise TypeError(f"数值不允许是 {type(value).__name__}：{value!r}")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int | str):
        return Decimal(value)
    raise TypeError(f"无法解析为 Decimal：{value!r}")


def _bucket_days(bucket: date, unit: str) -> int:
    if unit == "day":
        return 1
    if unit == "week":
        return 7
    if unit == "month":
        return calendar.monthrange(bucket.year, bucket.month)[1]
    months = 3 if unit == "quarter" else 12
    return (add_months(bucket, months) - bucket).days


def _days(query: CompiledQuery, bucket: date | None) -> int:
    granularity = query.resolved.granularity
    if bucket is not None and granularity is not None:
        return _bucket_days(bucket, granularity)
    start, end = query.resolved.start, query.resolved.end
    if query.time_grain == "month":
        return (month_end(end) - start.replace(day=1)).days + 1
    return (end - start).days + 1


def _measure_values(
    query: CompiledQuery, raw: Row, bucket: date | None
) -> dict[str, Decimal | None]:
    values: dict[str, Decimal | None] = {}
    # 分组行一定来自至少一条记录。带过滤的 sum 在没有命中时返回 NULL，含义是 0 而不是「没有数据」；
    # 只有整个结果里没有任何记录时才保持为空
    has_records = (raw.get(_subject_alias(query)) or 0) > 0
    for out in query.outputs:
        parts = {name: to_decimal(raw.get(alias)) for name, alias in out.parts.items()}
        if has_records:
            parts = {k: (Decimal(0) if v is None else v) for k, v in parts.items()}
        values[out.measure] = _evaluate(out, parts, _days(query, bucket))
    return values


def _evaluate(out: MeasureOutput, parts: dict[str, Decimal | None], days: int) -> Decimal | None:
    if out.kind == "value":
        return parts["value"]
    if out.kind == "ratio":
        num, den = parts["numerator"], parts["denominator"]
        if num is None or den is None or den == 0:
            return None
        return num / den
    if out.function is None:
        raise ValueError(f"度量 {out.measure} 缺少函数名")
    return FUNCTIONS[out.function](parts, days)


def _key(query: CompiledQuery, raw: Row, shift_months: int = 0) -> tuple[Any, ...]:
    dims = tuple(raw[a] for a in query.dimension_aliases)
    if query.time_bucket is None:
        return dims
    bucket = raw[query.time_bucket]
    return (*dims, add_months(bucket, shift_months) if shift_months else bucket)


def _growth(cur: Decimal | None, prev: Decimal | None) -> Decimal | None:
    if cur is None or prev is None or prev == 0:
        return None
    return (cur - prev) / prev


def _sum_parts(query: CompiledQuery, rows: list[Row]) -> Row:
    """把各分组的分量加总，得到合计行所需的分量。"""
    total: Row = {}
    subject = _subject_alias(query)
    total[subject] = sum((r[subject] for r in rows), 0)
    for out in query.outputs:
        for alias in out.parts.values():
            total[alias] = sum((to_decimal(r[alias]) or Decimal(0) for r in rows), Decimal(0))
    return total


def post_compute(
    query: CompiledQuery, rows: list[Row], compare_rows: list[Row] | None = None
) -> ResultTable:
    compared = query.compare_query is not None
    if compared and compare_rows is None:
        raise ValueError("编译结果带对比，必须同时给出对比期的行")

    prev_by_key: dict[tuple[Any, ...], Row] = {}
    if compared and query.compare_query is not None and compare_rows is not None:
        shift = query.compare_shift_months or 0
        prev_query = query.compare_query
        for raw in compare_rows:
            prev_by_key[_key(prev_query, raw, shift)] = raw

    out_rows: list[Row] = []
    for raw in rows:
        bucket = raw[query.time_bucket] if query.time_bucket else None
        row: Row = {a: raw[a] for a in query.dimension_aliases}
        if query.time_bucket:
            row[query.time_bucket] = bucket
        values = _measure_values(query, raw, bucket)
        row.update(values)
        if compared:
            prev_raw = prev_by_key.get(_key(query, raw))
            prev_bucket = None
            if prev_raw is not None and query.compare_query is not None:
                prev_bucket = (
                    prev_raw[query.compare_query.time_bucket]
                    if query.compare_query.time_bucket
                    else None
                )
            prev_values = (
                _measure_values(query.compare_query, prev_raw, prev_bucket)
                if prev_raw is not None and query.compare_query is not None
                else dict.fromkeys(values)
            )
            for m, cur in values.items():
                row[f"{m}__prev"] = prev_values[m]
                row[f"{m}__growth"] = _growth(cur, prev_values[m])
        row["subject_count"] = raw[_subject_alias(query)]
        out_rows.append(row)

    if query.python_order is not None:
        member = query.python_order.member
        desc = query.python_order.direction == "desc"
        present = [r for r in out_rows if r.get(member) is not None]
        missing = [r for r in out_rows if r.get(member) is None]
        present.sort(key=lambda r: r[member], reverse=desc)
        out_rows = [*present, *missing][: query.python_limit]

    return ResultTable(
        rows=out_rows,
        total=_total(query, rows, compare_rows),
        measures=tuple(o.measure for o in query.outputs),
        compared=compared,
        fetched=len(rows),
    )


def _subject_alias(query: CompiledQuery) -> str:
    return next(c.alias for c in query.select if c.role == "subject_count")


def _total(query: CompiledQuery, rows: list[Row], compare_rows: list[Row] | None) -> Row | None:
    has_groups = bool(query.group_by)
    additive = all(o.additive for o in query.outputs)
    # 时点类按时间分组时，各时点的分量不能相加
    time_grouped_snapshot = query.resolved.semantics == "point_in_time" and query.time_bucket
    truncated = len(rows) >= query.limit
    if not has_groups or not additive or time_grouped_snapshot or truncated or not rows:
        return None
    total_raw = _sum_parts(query, rows)
    values = _measure_values(query, total_raw, None)
    row: Row = dict(values)
    if query.compare_query is not None and compare_rows is not None:
        prev_raw = _sum_parts(query.compare_query, compare_rows)
        prev_values = _measure_values(query.compare_query, prev_raw, None)
        for m, cur in values.items():
            row[f"{m}__prev"] = prev_values[m]
            row[f"{m}__growth"] = _growth(cur, prev_values[m])
    return row
