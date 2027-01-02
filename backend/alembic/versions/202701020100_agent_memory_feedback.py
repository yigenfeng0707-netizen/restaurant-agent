"""长期记忆与反馈飞轮（阶段 4）：agent_memories + agent_feedbacks。

Revision ID: 202701020100
Revises: 202701010100
Create Date: 2027-01-02 10:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "202701020100"
down_revision = "202701010100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """CREATE TABLE IF NOT EXISTS agent_memories (
                id BIGINT GENERATED ALWAYS AS IDENTITY,
                tenant_id BIGINT NOT NULL,
                store_id BIGINT NOT NULL,
                scope VARCHAR(16) NOT NULL,
                subject_key VARCHAR(128) NOT NULL,
                memory_type VARCHAR(16) NOT NULL DEFAULT 'preference',
                content VARCHAR(200) NOT NULL,
                content_hash VARCHAR(64) NOT NULL,
                source VARCHAR(16) NOT NULL DEFAULT 'auto',
                confidence NUMERIC(4, 3) NOT NULL DEFAULT 0.8,
                expires_at TIMESTAMP WITH TIME ZONE,
                created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                PRIMARY KEY (id),
                CONSTRAINT agent_memories_key
                    UNIQUE (tenant_id, store_id, scope, subject_key, content_hash),
                CONSTRAINT agent_memories_scope_check
                    CHECK (scope IN ('customer','owner'))
            )"""
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS ix_agent_memories_subject "
            "ON agent_memories (tenant_id, store_id, scope, subject_key)"
        )
    )
    op.execute(
        sa.text(
            """CREATE TABLE IF NOT EXISTS agent_feedbacks (
                id BIGINT GENERATED ALWAYS AS IDENTITY,
                tenant_id BIGINT NOT NULL,
                store_id BIGINT NOT NULL,
                scope VARCHAR(16) NOT NULL DEFAULT 'owner',
                subject_key VARCHAR(128) NOT NULL DEFAULT '',
                session_key VARCHAR(128) NOT NULL DEFAULT '',
                intent VARCHAR(32) NOT NULL DEFAULT '',
                skill VARCHAR(32) NOT NULL DEFAULT '',
                rating SMALLINT NOT NULL,
                reason VARCHAR(32) NOT NULL DEFAULT '',
                user_text TEXT,
                reply_text TEXT,
                tool_names JSONB NOT NULL DEFAULT '[]',
                meta JSONB NOT NULL DEFAULT '{}',
                created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                PRIMARY KEY (id),
                CONSTRAINT agent_feedbacks_rating_check CHECK (rating IN (-1, 1))
            )"""
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS ix_agent_feedbacks_store_created "
            "ON agent_feedbacks (tenant_id, store_id, created_at)"
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS agent_feedbacks CASCADE"))
    op.execute(sa.text("DROP TABLE IF EXISTS agent_memories CASCADE"))
