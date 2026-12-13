"""维值字典：按合同声明的 value_source 从数仓刷新低基数维度的取值。

刷新只用数仓只读账号，查询形状固定为「DISTINCT 列 FROM 表」，表与列来自合同里已校验的标识符，
不接受任何外部传入的 SQL 片段。取值数超过上限的维度只记状态、不存值，也不进词典自动机，
这类维度的值只能走向量召回。
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, cast

import psycopg
from psycopg import sql

from askdata.contract.models import BusinessLine, Contract, Dimension, ValueSource
from askdata.mapping.lexicon import LexiconEntry, MemberRef
from askdata.textnorm import normalize

# 低基数维度每个维度最多 5000 个值（M2 预算）
DISTINCT_CAP = 5000

Status = Literal["loaded", "too_many_values"]


@dataclass(frozen=True)
class DimensionValues:
    line: BusinessLine
    dimension: str
    status: Status
    values: tuple[str, ...]
    source: ValueSource
    # 实际执行的去重 SQL，写入状态表留痕
    query_sql: str


def distinct_query(source: ValueSource, cap: int) -> sql.Composed:
    """固定形状的去重查询。多取一行是为了判断是否超出上限。"""
    column = sql.Identifier(source.column)
    return sql.SQL(
        "SELECT DISTINCT {col}::text AS value FROM {tbl} WHERE {col} IS NOT NULL "
        "ORDER BY 1 LIMIT {limit}"
    ).format(col=column, tbl=sql.Identifier(source.table), limit=sql.Literal(cap + 1))


def refresh(
    dw: psycopg.Connection[tuple[object, ...]], contract: Contract, cap: int = DISTINCT_CAP
) -> list[DimensionValues]:
    """对合同里每个声明了 value_source 的维度取去重值。"""
    out: list[DimensionValues] = []
    for line in contract.lines:
        for dim in line.dimensions:
            source = dim.value_source
            if source is None:
                continue
            query = distinct_query(source, cap)
            rows = dw.execute(query).fetchall()
            values = tuple(str(r[0]) for r in rows)
            too_many = len(values) > cap
            out.append(
                DimensionValues(
                    line=dim.line,
                    dimension=dim.name,
                    status="too_many_values" if too_many else "loaded",
                    values=() if too_many else values,
                    source=source,
                    query_sql=query.as_string(dw),
                )
            )
    return out


def store(app: psycopg.Connection[tuple[object, ...]], results: list[DimensionValues]) -> None:
    """整表替换，一个事务：刷新中途失败不会留下半新半旧的字典。"""
    now = datetime.now(UTC)
    with app.transaction(), app.cursor() as cur:
        cur.execute("DELETE FROM dim_value_status")  # dim_value 经外键级联删除
        cur.executemany(
            "INSERT INTO dim_value_status (line, dimension, status, value_count, source_table, "
            "source_column, query_sql, refreshed_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    r.line,
                    r.dimension,
                    r.status,
                    len(r.values),
                    r.source.table,
                    r.source.column,
                    r.query_sql,
                    now,
                )
                for r in results
            ],
        )
        cur.executemany(
            "INSERT INTO dim_value (line, dimension, value) VALUES (%s, %s, %s)",
            [(r.line, r.dimension, v) for r in results for v in r.values],
        )


class ValueDictionary:
    """从业务库读出的维值字典。同时是 V07 用的 `ValueResolver`。"""

    def __init__(
        self,
        values: dict[tuple[BusinessLine, str], tuple[str, ...]],
        skipped: frozenset[tuple[BusinessLine, str]],
    ) -> None:
        self._values = values
        # 取值数超限、只能走向量召回的维度
        self.skipped = skipped
        self._lookup = {key: {normalize(v): v for v in vs} for key, vs in values.items()}

    @classmethod
    def load(cls, app: psycopg.Connection[tuple[object, ...]]) -> "ValueDictionary":
        values: dict[tuple[BusinessLine, str], list[str]] = defaultdict(list)
        for line, dimension, value in app.execute(
            "SELECT line, dimension, value FROM dim_value ORDER BY line, dimension, value"
        ):
            values[(cast("BusinessLine", line), str(dimension))].append(str(value))
        skipped = frozenset(
            (cast("BusinessLine", line), str(dimension))
            for line, dimension in app.execute(
                "SELECT line, dimension FROM dim_value_status WHERE status = 'too_many_values'"
            )
        )
        return cls({k: tuple(v) for k, v in values.items()}, skipped)

    def values(self, line: BusinessLine, dimension: str) -> tuple[str, ...]:
        return self._values.get((line, dimension), ())

    def canonical(self, line: BusinessLine, dimension: str, raw: str) -> str | None:
        return self._lookup.get((line, dimension), {}).get(normalize(raw))


def _surfaces(dim: Dimension, dictionary: ValueDictionary) -> list[tuple[str, str]]:
    """一个维度的 (展示写法, 规范值) 列表。有取值标签的用中文标签，否则用取值本身。"""
    pairs: list[tuple[str, str]] = []
    for value in dictionary.values(dim.line, dim.name):
        surface = dim.value_labels.get(value, value)
        pairs.append((surface, value))
    return pairs


def is_matchable(surface: str) -> bool:
    """单字符与纯数字写法不进自动机：「A」「12」会在任何问题里误命中，这类值交给上下文规则或模型。"""
    text = normalize(surface)
    return len(text) >= 2 and not text.isdigit()


def entries_from_values(contract: Contract, dictionary: ValueDictionary) -> list[LexiconEntry]:
    out: list[LexiconEntry] = []
    for line in contract.lines:
        for dim in line.dimensions:
            ref = MemberRef("dimension", dim.line, dim.name)
            for surface, value in _surfaces(dim, dictionary):
                if is_matchable(surface):
                    out.append(LexiconEntry(normalize(surface), surface, ref, "value", value))
    return out


def unmatchable(
    contract: Contract, dictionary: ValueDictionary
) -> dict[tuple[BusinessLine, str], list[str]]:
    """被排除在自动机之外的取值写法，按维度汇总，供构建输出核对。"""
    out: dict[tuple[BusinessLine, str], list[str]] = {}
    for line in contract.lines:
        for dim in line.dimensions:
            bad = [s for s, _ in _surfaces(dim, dictionary) if not is_matchable(s)]
            if bad:
                out[(dim.line, dim.name)] = bad
    return out
