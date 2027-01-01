"""动作提案账本（模型提案 → 店主确认 → 确定性执行）。

Revision ID: 202701010100
Revises: 202612290100
Create Date: 2027-01-01 21:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "202701010100"
down_revision = "202612290100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """CREATE TABLE IF NOT EXISTS action_proposals (
                id BIGINT GENERATED ALWAYS AS IDENTITY,
                tenant_id BIGINT NOT NULL,
                store_id BIGINT NOT NULL,
                session_id BIGINT,
                customer_hash VARCHAR(64),
                action_type VARCHAR(32) NOT NULL,
                payload JSONB NOT NULL DEFAULT '{}',
                status VARCHAR(16) NOT NULL DEFAULT 'pending',
                idempotency_key VARCHAR(64) NOT NULL,
                expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
                decided_by BIGINT,
                decided_at TIMESTAMP WITH TIME ZONE,
                result JSONB NOT NULL DEFAULT '{}',
                created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                PRIMARY KEY (id),
                CONSTRAINT action_proposals_tenant_idem_key UNIQUE (tenant_id, idempotency_key),
                CONSTRAINT action_proposals_status_check
                    CHECK (status IN ('pending','approved','rejected','expired','failed'))
            )"""
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS ix_action_proposals_store_status "
            "ON action_proposals (tenant_id, store_id, status)"
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS action_proposals CASCADE"))
