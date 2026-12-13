"""contract release

合同发布记录（spec/modules/M1 与 spec/07-observability.md）：每次构建索引即一次发布，
记下版本、内容摘要、各成员的定义摘要与相对上一次发布的变更成员、词条与向量数量、构建耗时。
线上错数率的变化靠它对齐到具体哪次发布。

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-13
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE contract_release (
            id bigserial PRIMARY KEY,
            contract_version text NOT NULL,
            content_hash text NOT NULL,
            released_at timestamptz NOT NULL DEFAULT now(),
            member_digests jsonb NOT NULL,
            changes jsonb NOT NULL,
            term_count integer NOT NULL,
            vector_count integer NOT NULL,
            embedding_model text NOT NULL,
            build_ms integer NOT NULL
        )
    """)
    op.execute("""
        COMMENT ON TABLE contract_release IS
        '每次构建索引一条。member_digests 是 线/成员 到定义摘要的映射；'
        'changes 是相对上一条发布的 added、removed、changed 成员清单，首次发布全部算 added'
    """)
    op.execute("CREATE INDEX ix_contract_release_at ON contract_release (released_at)")


def downgrade() -> None:
    op.execute("DROP TABLE contract_release")
