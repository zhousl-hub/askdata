"""向量索引：每个合同成员一条文本，向量存在业务库的 term_vector 表。

重建在一个事务里整表替换：先把全部文本向量化，向量化任何一条失败都不会碰库；
写库失败则事务回滚，仍是上一版本的索引。
"""

from dataclasses import dataclass

import psycopg

from askdata.contract.models import BusinessLine, Contract
from askdata.mapping.lexicon import MemberKind

_KIND_TITLE: dict[MemberKind, str] = {"measure": "指标", "dimension": "维度"}


@dataclass(frozen=True)
class IndexDocument:
    line: BusinessLine
    kind: MemberKind
    name: str
    text: str


def _doc_text(
    line_title: str, kind: MemberKind, title: str, description: str, aliases: tuple[str, ...]
) -> str:
    # 业务线放进文本里，两条线的同名概念在向量空间里才能分开
    return f"{line_title}{_KIND_TITLE[kind]}：{title}。{description}。别名：{'、'.join(aliases)}"


def build_documents(contract: Contract) -> list[IndexDocument]:
    docs: list[IndexDocument] = []
    for line in contract.lines:
        docs += [
            IndexDocument(
                m.line,
                "measure",
                m.name,
                _doc_text(line.title, "measure", m.title, m.description, m.aliases),
            )
            for m in line.measures
        ]
        docs += [
            IndexDocument(
                d.line,
                "dimension",
                d.name,
                _doc_text(line.title, "dimension", d.title, d.description, d.aliases),
            )
            for d in line.dimensions
        ]
    return docs


def to_pgvector(vector: list[float]) -> str:
    """pgvector 的文本字面量。写入与查询共用，用 `%s::vector` 绑定。"""
    return "[" + ",".join(repr(x) for x in vector) + "]"


def replace_index(
    conn: psycopg.Connection[tuple[object, ...]],
    contract: Contract,
    docs: list[IndexDocument],
    vectors: list[list[float]],
    model: str,
) -> None:
    """整表替换，调用方负责事务边界之外不再有写入。"""
    if len(docs) != len(vectors):
        raise ValueError("文本与向量数量不一致")
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("DELETE FROM term_vector")
        cur.executemany(
            "INSERT INTO term_vector (line, member_kind, member_name, doc_text, embedding, "
            "embedding_model, contract_version, content_hash) "
            "VALUES (%s, %s, %s, %s, %s::vector, %s, %s, %s)",
            [
                (
                    d.line,
                    d.kind,
                    d.name,
                    d.text,
                    to_pgvector(v),
                    model,
                    contract.version,
                    contract.content_hash,
                )
                for d, v in zip(docs, vectors, strict=True)
            ],
        )
