"""trace and session tables

会话、轮次留痕、反馈、候选示例。表结构依据 spec/03-contracts.md 7.3。
LangGraph 的 checkpointer 表由其 setup() 创建，向量索引表由 T10 的迁移创建，均不在这里。

Revision ID: 0001
Revises:
Create Date: 2026-12-13
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 会话：只保存上一轮已解析意图，供多轮追问生成补丁；澄清中断点由 LangGraph 保存
    op.execute("""
        CREATE TABLE qa_conversation (
            conversation_id text PRIMARY KEY,
            user_id text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            business_line text,
            last_intent jsonb,
            last_turn_id text
        )
    """)
    op.execute("""
        COMMENT ON TABLE qa_conversation IS
        '会话。追问时取 last_intent 作为基线；last_turn_id 不设外键，避免与 qa_trace 互相引用成环'
    """)

    # 轮次留痕：每轮必写，包括 refused 与 error，是唯一的真实执行证据来源
    op.execute("""
        CREATE TABLE qa_trace (
            turn_id text PRIMARY KEY,
            conversation_id text NOT NULL REFERENCES qa_conversation (conversation_id),
            user_id text NOT NULL,
            asked_at timestamptz NOT NULL,
            question text NOT NULL,
            business_line text,
            contract_version text NOT NULL,
            prompt_version text NOT NULL,
            model text,
            parser text NOT NULL CHECK (parser IN ('rule', 'llm')),
            candidates jsonb NOT NULL,
            decision jsonb NOT NULL,
            resolved_time jsonb,
            compiled_query jsonb,
            expanded_sql text,
            row_count integer,
            truncated boolean,
            suppressed_rows integer,
            result_fingerprint text,
            status text NOT NULL CHECK (status IN ('answered', 'clarified', 'refused', 'error')),
            refuse_reason text,
            error_code text,
            latency_ms jsonb NOT NULL,
            llm_tokens jsonb
        )
    """)
    op.execute("""
        COMMENT ON TABLE qa_trace IS
        'status 记流程终态，不代表数字正确；质量由 qa_feedback 与评测记录。question 已脱敏'
    """)
    op.execute("CREATE INDEX ix_qa_trace_conversation ON qa_trace (conversation_id, asked_at)")
    op.execute("CREATE INDEX ix_qa_trace_user ON qa_trace (user_id, asked_at)")
    op.execute("CREATE INDEX ix_qa_trace_status ON qa_trace (status, asked_at)")

    op.execute("""
        CREATE TABLE qa_feedback (
            turn_id text PRIMARY KEY REFERENCES qa_trace (turn_id),
            user_id text NOT NULL,
            rating text NOT NULL CHECK (rating IN ('correct', 'wrong', 'unclear')),
            comment text,
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)

    # 候选示例：用户标记正确且该轮 answered 才入库，状态 pending，不自动生效
    op.execute("""
        CREATE TABLE example_candidate (
            id bigserial PRIMARY KEY,
            turn_id text REFERENCES qa_trace (turn_id),
            question text NOT NULL,
            intent jsonb NOT NULL,
            state text NOT NULL CHECK (state IN ('pending', 'accepted', 'rejected')),
            reviewer text,
            reviewed_at timestamptz,
            CONSTRAINT ck_example_candidate_review CHECK (
                (state = 'pending' AND reviewer IS NULL AND reviewed_at IS NULL)
                OR (state <> 'pending' AND reviewer IS NOT NULL AND reviewed_at IS NOT NULL)
            )
        )
    """)
    op.execute("CREATE INDEX ix_example_candidate_state ON example_candidate (state)")


def downgrade() -> None:
    op.execute("DROP TABLE example_candidate")
    op.execute("DROP TABLE qa_feedback")
    op.execute("DROP TABLE qa_trace")
    op.execute("DROP TABLE qa_conversation")
