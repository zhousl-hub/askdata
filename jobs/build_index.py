"""T10 索引构建：从已发布合同构建词典与向量索引。

    uv run --env-file .env python jobs/build_index.py [--contract-root DIR]

词典是合同的内存派生物，每次进程启动由同一函数构建；本命令输出它的规模并核对词条，
同时把向量写入业务库 term_vector 表。向量化全部成功后才在一个事务里整表替换，
任何一步失败都保持上一版本索引不变。
"""

import argparse
import asyncio
import sys
from pathlib import Path

import psycopg

from askdata.app.settings import Settings
from askdata.contract import load_contract
from askdata.contract.__main__ import DEFAULT_ROOT
from askdata.mapping.embedding import EmbeddingClient
from askdata.mapping.lexicon import Lexicon
from askdata.mapping.vector_index import build_documents, replace_index


def out(text: str = "") -> None:
    sys.stdout.write(text + "\n")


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

    docs = build_documents(contract)
    client = EmbeddingClient(settings)
    vectors = await client.embed([d.text for d in docs])
    out(f"向量化：{len(vectors)} 条，模型 {client.model}，维度 {client.dimensions}")

    with psycopg.connect(settings.app_dsn.get_secret_value()) as conn:
        replace_index(conn, contract, docs, vectors, client.model)
        count = conn.execute("SELECT count(*) FROM term_vector").fetchone()
    out(f"写入 term_vector：{count[0] if count else 0} 行")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
