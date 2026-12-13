"""只读执行：用数仓只读连接池运行编译结果，并取回分量行与辅助信息。

执行前必做越界检查。连接上的 statement_timeout 由连接池配置，超时与数据库不可用直接向上抛出，
不在这里重试。一次问答的数仓查询为：主查询、对比期查询、截断计数，最多三条；
数据截至时间是独立的元数据查询，不计入这三条。
"""

from dataclasses import dataclass
from datetime import date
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


async def _fetch(pool: AsyncConnectionPool, sql: str) -> list[Row]:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql)
        return await cur.fetchall()


async def run(pool: AsyncConnectionPool, query: CompiledQuery) -> QueryRun:
    """执行主查询与（若有）对比期查询，必要时补发截断计数，并取数据截至时间。"""
    check_boundary(query)
    issued = 1
    rows = await _fetch(pool, query.sql)
    compare_rows = None
    if query.compare_query is not None:
        compare_rows = await _fetch(pool, query.compare_query.sql)
        issued += 1
    table = post_compute(query, rows, compare_rows)

    if query.count_sql is None:
        total = len(table.rows)
    elif table.fetched < query.limit:
        # 没有触到上限，取回的就是全部
        total = table.fetched
    else:
        # 恰好等于上限，可能被截断，补发同条件、不带 LIMIT 的分组计数
        total = int((await _fetch(pool, query.count_sql))[0]["total"])
        issued += 1

    latest = (await _fetch(pool, query.as_of_sql))[0]["data_as_of"]
    # 月粒度的时间列只有月初一个值，该月的数据覆盖到月末
    as_of = month_end(latest) if latest is not None and query.time_grain == "month" else latest
    return QueryRun(table=table, total=total, data_as_of=as_of, queries_issued=issued)
