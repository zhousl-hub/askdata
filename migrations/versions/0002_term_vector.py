"""term vector index

向量索引：每个合同成员（指标、维度）一条，文本由标题、描述与别名拼成。
向量只是合同的派生物，重建时整表替换（见 jobs/build_index.py）。
维度 1024 对应 text-embedding-v4，换模型或维度必须新开迁移并重建。

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-13
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE term_vector (
            line text NOT NULL CHECK (line IN ('auto_finance', 'parts_credit')),
            member_kind text NOT NULL CHECK (member_kind IN ('measure', 'dimension')),
            member_name text NOT NULL,
            doc_text text NOT NULL,
            embedding vector(1024) NOT NULL,
            embedding_model text NOT NULL,
            contract_version text NOT NULL,
            content_hash text NOT NULL,
            PRIMARY KEY (line, member_kind, member_name)
        )
    """)
    op.execute(
        "CREATE INDEX ix_term_vector_embedding ON term_vector "
        "USING hnsw (embedding vector_cosine_ops)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE term_vector")
