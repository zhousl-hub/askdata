"""向量召回：问题嵌入后在 term_vector 里取余弦相似度最高的成员。"""

from dataclasses import dataclass
from typing import cast

from psycopg_pool import AsyncConnectionPool

from askdata.contract.models import BusinessLine
from askdata.mapping.lexicon import MemberKind
from askdata.mapping.vector_index import to_pgvector


@dataclass(frozen=True)
class VectorHit:
    line: BusinessLine
    kind: MemberKind
    name: str
    # 余弦相似度，1 表示方向完全一致
    score: float


async def search(
    pool: AsyncConnectionPool, vector: list[float], model: str, k: int
) -> list[VectorHit]:
    literal = to_pgvector(vector)
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT line, member_kind, member_name, 1 - (embedding <=> %s::vector) AS score "
            "FROM term_vector WHERE embedding_model = %s "
            "ORDER BY embedding <=> %s::vector LIMIT %s",
            (literal, model, literal, k),
        )
        rows = await cur.fetchall()
    return [
        VectorHit(cast("BusinessLine", r[0]), cast("MemberKind", r[1]), str(r[2]), float(r[3]))
        for r in rows
    ]
