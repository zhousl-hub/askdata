"""trace steps

过程监控补齐（spec/07-observability.md）：留痕里补上一次提问的编号、被澄清的上一轮、
失败原因，以及每一轮内部的外部调用步骤（向量召回、模型、数仓查询）。
第 8 轮之前写入的留痕没有 ticket、resumed_from、detail，steps 为空数组。

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-13
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE qa_trace
            ADD COLUMN ticket text,
            ADD COLUMN resumed_from text,
            ADD COLUMN detail text,
            ADD COLUMN steps jsonb NOT NULL DEFAULT '[]'
    """)
    op.execute("""
        COMMENT ON COLUMN qa_trace.ticket IS
        '一次提问（含它的澄清往返）的编号。同一 ticket 的多轮按 asked_at 排序即为该提问的完整经过'
    """)
    op.execute("""
        COMMENT ON COLUMN qa_trace.resumed_from IS
        '澄清后继续的轮次指向被澄清的那一轮；首轮为空'
    """)
    op.execute("""
        COMMENT ON COLUMN qa_trace.detail IS
        'refused 与 error 的失败说明：错误原文、被拒绝的校验原因、超时时正在执行的节点'
    """)
    op.execute("""
        COMMENT ON COLUMN qa_trace.steps IS
        '本轮的外部调用步骤，按开始时间排序，编号 turn_id#seq。kind 为 vector_recall、llm、dw_query；'
        'llm 步骤含实际发出的消息、Schema 摘要、模型原文与用量（缺失为 null），失败的调用也记；'
        '不含结果行'
    """)
    op.execute("CREATE INDEX ix_qa_trace_ticket ON qa_trace (ticket)")
    op.execute(
        "COMMENT ON COLUMN qa_trace.llm_tokens IS "
        "'本轮模型调用次数与 token 合计 {calls, prompt, completion}；任一次缺用量则对应合计为 null'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX ix_qa_trace_ticket")
    op.execute("""
        ALTER TABLE qa_trace
            DROP COLUMN ticket, DROP COLUMN resumed_from, DROP COLUMN detail, DROP COLUMN steps
    """)
