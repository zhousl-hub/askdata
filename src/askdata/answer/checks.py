"""结果校验：把一次执行的结果整理成 QueryResult，并给出回答必须带上的提示。

依据 spec/01-requirements.md 的 S10 与 spec/03-contracts.md 的 2.6 节。这里的提示都是
「只提示并继续」类：空结果、截断、数据未刷新到请求的区间、对比期无数据、指标值为空。
数值解析失败不是提示而是错误，直接抛出。
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Any

from askdata.compile.execute import QueryRun
from askdata.compile.models import CompiledQuery
from askdata.compile.post import to_decimal

Row = dict[str, Any]


class FindingKind(StrEnum):
    EMPTY = "empty"  # 该条件下没有业务记录，不是值为 0
    TRUNCATED = "truncated"  # 结果被截断
    STALE_DATA = "stale_data"  # 数据只更新到请求区间之前
    COMPARE_NO_DATA = "compare_no_data"  # 对比期无数据或为 0，增长率无法计算
    NULL_VALUE = "null_value"  # 指标值为空（分母为 0 或无数据），与 0 区分


@dataclass(frozen=True)
class Finding:
    kind: FindingKind
    message: str


@dataclass(frozen=True)
class QueryResult:
    """03 的 2.6 节。"""

    rows: list[Row]
    total: int
    truncated: bool
    # 因最小聚合粒度被抑制的行数，由 T19 填写
    suppressed_rows: int
    data_as_of: date | None
    fingerprint: str


def _fingerprint(rows: list[Row]) -> str:
    """结果集规范化排序后的哈希，用于回放比对。"""
    canonical = sorted(json.dumps(r, sort_keys=True, default=str, ensure_ascii=False) for r in rows)
    return hashlib.sha256("\n".join(canonical).encode("utf-8")).hexdigest()[:16]


def parse_numbers(rows: list[Row], measures: tuple[str, ...]) -> None:
    """校验结果里的度量列全部可以严格解析为 Decimal。float 或无法解析的值直接抛错。"""
    for row in rows:
        for m in measures:
            to_decimal(row.get(m))


def build_result(run: QueryRun) -> QueryResult:
    table = run.table
    parse_numbers(table.rows, table.measures)
    return QueryResult(
        rows=table.rows,
        total=run.total,
        truncated=run.total > len(table.rows),
        suppressed_rows=0,
        data_as_of=run.data_as_of,
        fingerprint=_fingerprint(table.rows),
    )


def _describe_scope(query: CompiledQuery) -> str:
    r = query.resolved
    parts = [f"时间 {r.start} 至 {r.end}"]
    parts += [f"过滤 {c}" for c in query.where.user]
    parts += [f"权限范围 {c}" for c in query.where.security]
    return "；".join(parts)


def inspect_result(query: CompiledQuery, run: QueryRun, result: QueryResult) -> list[Finding]:
    """对一次结果给出回答必须带上的提示。"""
    findings: list[Finding] = []
    table = run.table

    # 空结果：分组查询零行，或无分组查询里主体计数为 0（聚合在零行上仍返回一行）
    no_group = not query.group_by
    empty = (not table.rows) if not no_group else all(r["subject_count"] == 0 for r in table.rows)
    if empty:
        findings.append(
            Finding(
                FindingKind.EMPTY,
                f"在 {_describe_scope(query)} 的条件下没有任何业务记录。这不是「值为 0」，"
                "而是该范围内没有发生业务或数据尚未覆盖",
            )
        )

    if result.truncated:
        findings.append(
            Finding(
                FindingKind.TRUNCATED,
                f"结果已截断，展示前 {len(table.rows)} 行，共 {result.total} 行",
            )
        )

    as_of = result.data_as_of
    if as_of is None:
        findings.append(Finding(FindingKind.STALE_DATA, "事实表里没有任何数据"))
    elif query.resolved.end > as_of:
        findings.append(
            Finding(
                FindingKind.STALE_DATA,
                f"数据截至 {as_of}，请求区间到 {query.resolved.end}，晚于该日期的部分没有数据",
            )
        )

    if table.compared:
        growth_cols = [f"{m}__growth" for m in table.measures]
        prev_cols = [f"{m}__prev" for m in table.measures]
        no_prev = [r for r in table.rows if all(r[c] is None for c in prev_cols)]
        zero_prev = [
            r
            for r in table.rows
            if any(r[p] == Decimal(0) for p in prev_cols) and any(r[g] is None for g in growth_cols)
        ]
        if table.rows and no_prev:
            findings.append(
                Finding(
                    FindingKind.COMPARE_NO_DATA,
                    f"{len(no_prev)} 行的对比期没有数据，增长率为空，不是 0%",
                )
            )
        if zero_prev:
            findings.append(
                Finding(
                    FindingKind.COMPARE_NO_DATA,
                    f"{len(zero_prev)} 行的对比期值为 0，增长率无法计算",
                )
            )

    null_measures = sorted(
        {m for r in table.rows for m in table.measures if r[m] is None and not empty}
    )
    if null_measures:
        findings.append(
            Finding(
                FindingKind.NULL_VALUE,
                f"指标 {'、'.join(null_measures)} 在部分行上为空（分母为 0 或没有数据），"
                "显示为空而不是 0",
            )
        )
    return findings
