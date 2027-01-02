"""告警配置（阈值/渠道/静默窗口）：alert_settings。

Revision ID: 202701020200
Revises: 202701020100
Create Date: 2027-01-02 12:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "202701020200"
down_revision = "202701020100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """CREATE TABLE IF NOT EXISTS alert_settings (
                id BIGINT GENERATED ALWAYS AS IDENTITY,
                scope_key VARCHAR(32) NOT NULL DEFAULT 'global',
                thresholds JSONB NOT NULL DEFAULT '{}',
                channels JSONB NOT NULL DEFAULT '{}',
                mute_until TIMESTAMP WITH TIME ZONE,
                mute_reason VARCHAR(200) NOT NULL DEFAULT '',
                updated_by BIGINT,
                created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                PRIMARY KEY (id),
                CONSTRAINT alert_settings_scope_key UNIQUE (scope_key)
            )"""
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS alert_settings CASCADE"))
