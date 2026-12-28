"""云打印（printers / print_jobs）+ 微信小程序 openid 绑定。

Revision ID: 202612280100
Revises: 202612270100
Create Date: 2026-12-28 18:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "202612280100"
down_revision = "202612270100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 微信小程序 openid（code2session 正式接入后与员工账号绑定）
    op.execute(sa.text("ALTER TABLE users ADD COLUMN IF NOT EXISTS wechat_openid VARCHAR(64)"))
    op.execute(
        sa.text(
            "CREATE UNIQUE INDEX IF NOT EXISTS users_tenant_openid_key "
            "ON users (tenant_id, wechat_openid)"
        )
    )

    op.execute(
        sa.text(
            """CREATE TABLE IF NOT EXISTS printers (
                id BIGINT GENERATED ALWAYS AS IDENTITY,
                tenant_id BIGINT NOT NULL,
                store_id BIGINT NOT NULL,
                name VARCHAR(64) NOT NULL,
                provider VARCHAR(32) NOT NULL DEFAULT 'mock',
                sn VARCHAR(64),
                endpoint_url TEXT,
                secret_enc BYTEA,
                is_default BOOLEAN NOT NULL DEFAULT false,
                status VARCHAR(32) NOT NULL DEFAULT 'active',
                created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                PRIMARY KEY (id),
                CONSTRAINT printers_tenant_store_name_key UNIQUE (tenant_id, store_id, name),
                CONSTRAINT printers_provider_check CHECK (provider IN ('mock','custom')),
                CONSTRAINT printers_status_check CHECK (status IN ('active','disabled'))
            )"""
        )
    )
    op.execute(
        sa.text("CREATE INDEX IF NOT EXISTS ix_printers_tenant_store ON printers (tenant_id, store_id)")
    )

    op.execute(
        sa.text(
            """CREATE TABLE IF NOT EXISTS print_jobs (
                id BIGINT GENERATED ALWAYS AS IDENTITY,
                tenant_id BIGINT NOT NULL,
                store_id BIGINT NOT NULL,
                order_id BIGINT,
                printer_id BIGINT,
                kind VARCHAR(32) NOT NULL DEFAULT 'receipt',
                status VARCHAR(16) NOT NULL DEFAULT 'queued',
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                content TEXT NOT NULL,
                printed_at TIMESTAMP WITH TIME ZONE,
                created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                PRIMARY KEY (id),
                CONSTRAINT print_jobs_status_check CHECK (status IN ('queued','printed','failed'))
            )"""
        )
    )
    op.execute(
        sa.text("CREATE INDEX IF NOT EXISTS ix_print_jobs_store ON print_jobs (store_id, id DESC)")
    )
    op.execute(
        sa.text("CREATE INDEX IF NOT EXISTS ix_print_jobs_order ON print_jobs (order_id)")
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS print_jobs CASCADE"))
    op.execute(sa.text("DROP TABLE IF EXISTS printers CASCADE"))
    op.execute(sa.text("DROP INDEX IF EXISTS users_tenant_openid_key"))
    op.execute(sa.text("ALTER TABLE users DROP COLUMN IF EXISTS wechat_openid"))
