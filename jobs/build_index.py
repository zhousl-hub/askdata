"""T10 索引构建：从已发布合同构建词典与向量索引。

    uv run --env-file .env python jobs/build_index.py [--contract-root DIR]

词典是合同的内存派生物，每次进程启动由同一函数构建；本命令输出它的规模并核对词条，
同时把向量写入业务库 term_vector 表。向量化全部成功后才在一个事务里整表替换，
任何一步失败都保持上一版本索引不变。索引替换成功后写一条发布记录（contract_release）。
"""

import argparse
import asyncio
import hashlib
import json
import sys
import time
from pathlib import Path

import psycopg

from askdata.app.settings import Settings
from askdata.contract import load_contract
from askdata.contract.__main__ import DEFAULT_ROOT
from askdata.contract.models import Contract
from askdata.mapping.embedding import EmbeddingClient
from askdata.mapping.lexicon import Lexicon
from askdata.mapping.vector_index import build_documents, replace_index


def out(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def member_digests(contract: Contract) -> dict[str, str]:
    """每个指标与维度的定义摘要，键为 `线.类别.名字`。定义里任何字段变化，摘要就变。"""
    out: dict[str, str] = {}
    for kind, members in (("measure", contract.measures), ("dimension", contract.dimensions)):
        for m in members:
            body = json.dumps(m.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
            out[f"{m.line}.{kind}.{m.name}"] = hashlib.sha256(body.encode()).hexdigest()
    return out


def diff_members(previous: dict[str, str], current: dict[str, str]) -> dict[str, list[str]]:
    return {
        "added": sorted(current.keys() - previous.keys()),
        "removed": sorted(previous.keys() - current.keys()),
        "changed": sorted(k for k in current.keys() & previous.keys() if current[k] != previous[k]),
    }


def record_release(
    conn: psycopg.Connection[tuple[object, ...]],
    contract: Contract,
    term_count: int,
    vector_count: int,
    model: str,
    build_ms: int,
) -> dict[str, list[str]]:
    """写一条发布记录，返回相对上一次发布的变更成员。"""
    row = conn.execute(
        "SELECT member_digests FROM contract_release ORDER BY id DESC LIMIT 1"
    ).fetchone()
    previous: dict[str, str] = row[0] if row is not None else {}  # type: ignore[assignment]
    digests = member_digests(contract)
    changes = diff_members(previous, digests)
    conn.execute(
        "INSERT INTO contract_release (contract_version, content_hash, member_digests, changes, "
        "term_count, vector_count, embedding_model, build_ms) "
        "VALUES (%s, %s, %s::jsonb, %s::jsonb, %s, %s, %s, %s)",
        (
            contract.version,
            contract.content_hash,
            json.dumps(digests),
            json.dumps(changes, ensure_ascii=False),
            term_count,
            vector_count,
            model,
            build_ms,
        ),
    )
    return changes


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--contract-root", type=Path, default=DEFAULT_ROOT)
    args = parser.parse_args()

    settings = Settings()
    contract = load_contract(args.contract_root)
    out(f"合同版本 {contract.version}，内容摘要 {contract.content_hash}")

    lexicon = Lexicon.from_contract(contract)
    shared = lexicon.shared_terms()
    cross_line = {t: ms for t, ms in shared.items() if len({m.line for m in ms}) > 1}
    out(
        f"词典：{len(lexicon.terms)} 个词条，其中 {len(shared)} 个指向多个成员"
        f"（跨线 {len(cross_line)} 个）"
    )
    for term, members in sorted(shared.items()):
        out(f"  共用词条 {term} -> {', '.join(f'{m.line}.{m.name}' for m in members)}")

    started = time.perf_counter()
    docs = build_documents(contract)
    client = EmbeddingClient(settings)
    vectors = await client.embed([d.text for d in docs])
    out(f"向量化：{len(vectors)} 条，模型 {client.model}，维度 {client.dimensions}")

    with psycopg.connect(settings.app_dsn.get_secret_value()) as conn:
        replace_index(conn, contract, docs, vectors, client.model)
        count = conn.execute("SELECT count(*) FROM term_vector").fetchone()
        out(f"写入 term_vector：{count[0] if count else 0} 行")
        changes = record_release(
            conn,
            contract,
            len(lexicon.terms),
            len(vectors),
            client.model,
            round((time.perf_counter() - started) * 1000),
        )
    out(
        "发布记录：新增 {added}，删除 {removed}，变更 {changed} 个成员".format(
            **{k: len(v) for k, v in changes.items()}
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
