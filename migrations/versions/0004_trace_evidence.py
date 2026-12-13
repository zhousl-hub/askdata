"""trace evidence

回答依据随留痕一起存下来：口径描述与负责人、合同版本、时间范围、生效过滤、展开 SQL 与
数据截至时间。口径取自本轮使用的合同版本，回放历史轮次时读这一列，不读最新合同。

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-13
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE qa_trace ADD COLUMN evidence jsonb")
    op.execute(
        "COMMENT ON COLUMN qa_trace.evidence IS "
        "'answered 的轮次才有。组装当时的口径快照，含最终使用的意图；不含结果行'"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE qa_trace DROP COLUMN evidence")
