"""只读执行：用数仓只读连接池运行编译结果，并取回分量行与辅助信息。

执行前必做越界检查。连接上的 statement_timeout 由连接池配置，超时与数据库不可用直接向上抛出，
不在这里重试。一次问答的数仓查询为：主查询、对比期查询、截断计数，最多三条；
数据截至时间是独立的元数据查询，不计入这三条。
"""

import time
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from askdata.compile.boundary import check_boundary
from askdata.compile.models import CompiledQuery
from askdata.compile.post import ResultTable, post_compute
from askdata.intent.timeres import month_end

Row = dict[str, Any]


@dataclass(frozen=True)
class QueryRun:
    table: ResultTable
    # 满足条件的分组总数，用于判断截断
    total: int
    # 事实表在行级权限过滤后的最大业务时间；表为空时为 None
    data_as_of: date | None
    # 实际发出的数仓查询条数（主查询、对比期、截断计数），预算为 3
    queries_issued: int


@dataclass(frozen=True)
class QueryStat:
    """一条数仓查询的留痕：目的、语句、耗时、行数；失败时 error 为错误原文（rows 为 None）。"""

    purpose: str
    sql: str
    started_at: datetime
    duration_ms: float
    rows: int | None
    error: str | None


async def _fetch(
    pool: AsyncConnectionPool, sql: str, purpose: str, stats: list[QueryStat] | None
) -> list[Row]:
    started_at = datetime.now(tz=UTC)
    started = time.perf_counter()
    rows: list[Row] | None = None
    error: str | None = None
    try:
        async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            rows = await cur.fetchall()
            return rows
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        if stats is not None:
            stats.append(
                QueryStat(
                    purpose=purpose,
                    sql=sql,
                    started_at=started_at,
                    duration_ms=round((time.perf_counter() - started) * 1000, 1),
                    rows=len(rows) if rows is not None else None,
                    error=error,
                )
            )


async def run(
    pool: AsyncConnectionPool, query: CompiledQuery, stats: list[QueryStat] | None = None
) -> QueryRun:
    """执行主查询与（若有）对比期查询，必要时补发截断计数，并取数据截至时间。

    传入 stats 时，每条查询（包括失败的那一条）都追加一条留痕，失败时异常照常向上抛。
    """
    check_boundary(query)
    issued = 1
    rows = await _fetch(pool, query.sql, "main", stats)
    compare_rows = None
    if query.compare_query is not None:
        compare_rows = await _fetch(pool, query.compare_query.sql, "compare", stats)
        issued += 1
    table = post_compute(query, rows, compare_rows)

    if query.count_sql is None:
        total = len(table.rows)
    elif table.fetched < query.limit:
        # 没有触到上限，取回的就是全部
        total = table.fetched
    else:
        # 恰好等于上限，可能被截断，补发同条件、不带 LIMIT 的分组计数
        total = int((await _fetch(pool, query.count_sql, "count", stats))[0]["total"])
        issued += 1

    latest = (await _fetch(pool, query.as_of_sql, "as_of", stats))[0]["data_as_of"]
    # 月粒度的时间列只有月初一个值，该月的数据覆盖到月末
    as_of = month_end(latest) if latest is not None and query.time_grain == "month" else latest
    return QueryRun(table=table, total=total, data_as_of=as_of, queries_issued=issued)
