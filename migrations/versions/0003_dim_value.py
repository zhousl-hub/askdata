"""dimension value dictionary

维值字典：由 jobs/refresh_values.py 按合同声明的 value_source 从数仓刷新。
dim_value 存取值，dim_value_status 记录每个维度这次刷新的结果与实际执行的去重 SQL。
高基数维度（取值数超过上限）只留状态行，不存值，也不进词典自动机。

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-13
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE dim_value_status (
            line text NOT NULL CHECK (line IN ('auto_finance', 'parts_credit')),
            dimension text NOT NULL,
            status text NOT NULL CHECK (status IN ('loaded', 'too_many_values')),
            value_count integer NOT NULL CHECK (value_count >= 0),
            source_table text NOT NULL,
            source_column text NOT NULL,
            query_sql text NOT NULL,
            refreshed_at timestamptz NOT NULL,
            PRIMARY KEY (line, dimension)
        )
    """)
    op.execute("""
        CREATE TABLE dim_value (
            line text NOT NULL,
            dimension text NOT NULL,
            value text NOT NULL,
            PRIMARY KEY (line, dimension, value),
            FOREIGN KEY (line, dimension) REFERENCES dim_value_status (line, dimension)
                ON DELETE CASCADE
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE dim_value")
    op.execute("DROP TABLE dim_value_status")
