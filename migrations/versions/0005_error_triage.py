"""error triage

错题归类：用户标记「错误」的轮次进入运营台，由人归类、关联修复与评测题，评测题通过后关闭。
一轮至多一条记录；类别固定为枚举，不允许自由文本分类。

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-13
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE error_triage (
            turn_id text PRIMARY KEY REFERENCES qa_trace (turn_id),
            category text NOT NULL CHECK (category IN (
                'definition', 'alias_missing', 'parse', 'data', 'capability', 'not_a_bug'
            )),
            note text,
            state text NOT NULL CHECK (state IN ('classified', 'fix_submitted', 'closed')),
            classified_by text NOT NULL,
            classified_at timestamptz NOT NULL DEFAULT now(),
            change_ref text,
            eval_case_id text,
            closed_version text,
            closed_at timestamptz,
            CONSTRAINT ck_error_triage_fix CHECK (
                state = 'classified' OR category = 'not_a_bug'
                OR (change_ref IS NOT NULL AND eval_case_id IS NOT NULL)
            ),
            CONSTRAINT ck_error_triage_closed CHECK (
                (state = 'closed') = (closed_version IS NOT NULL AND closed_at IS NOT NULL)
            )
        )
    """)
    op.execute("""
        COMMENT ON TABLE error_triage IS
        'definition 口径有误、alias_missing 别名或取值说法缺失、parse 解析错误、data 数据问题、'
        'capability 超出能力、not_a_bug 回答无误。需要修复的类别关联变更与评测题后才能关闭'
    """)
    op.execute("CREATE INDEX ix_error_triage_state ON error_triage (state)")


def downgrade() -> None:
    op.execute("DROP TABLE error_triage")
