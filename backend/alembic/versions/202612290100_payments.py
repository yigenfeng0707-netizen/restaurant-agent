"""支付单表（微信支付 V3 / 支付宝当面付 / mock）。

Revision ID: 202612290100
Revises: 202612280100
Create Date: 2026-12-29 09:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "202612290100"
down_revision = "202612280100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """CREATE TABLE IF NOT EXISTS payments (
                id BIGINT GENERATED ALWAYS AS IDENTITY,
                tenant_id BIGINT NOT NULL,
                store_id BIGINT NOT NULL,
                order_id BIGINT NOT NULL,
                channel VARCHAR(16) NOT NULL,
                out_trade_no VARCHAR(64) NOT NULL,
                amount NUMERIC(10, 2) NOT NULL,
                status VARCHAR(16) NOT NULL DEFAULT 'created',
                transaction_id VARCHAR(64),
                payer_openid VARCHAR(64),
                last_error TEXT,
                paid_at TIMESTAMP WITH TIME ZONE,
                created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                PRIMARY KEY (id),
                CONSTRAINT payments_out_trade_no_key UNIQUE (out_trade_no),
                CONSTRAINT payments_channel_check CHECK (channel IN ('wechat','alipay','mock')),
                CONSTRAINT payments_status_check CHECK (status IN ('created','paid','failed','closed'))
            )"""
        )
    )
    op.execute(
        sa.text("CREATE INDEX IF NOT EXISTS ix_payments_order ON payments (order_id)")
    )
    op.execute(
        sa.text("CREATE INDEX IF NOT EXISTS ix_payments_tenant ON payments (tenant_id, status)")
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS payments CASCADE"))
