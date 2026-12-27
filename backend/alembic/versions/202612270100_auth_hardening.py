"""E1-01 auth hardening: password-change flag, token version, refresh tokens, recovery codes.

Revision ID: 202612270100
Revises: 202612220100
Create Date: 2026-12-27 16:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "202612270100"
down_revision = "202612220100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS must_change_password "
            "BOOLEAN NOT NULL DEFAULT false"
        )
    )
    op.execute(
        sa.text(
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version "
            "INTEGER NOT NULL DEFAULT 1"
        )
    )
    op.execute(
        sa.text(
            """CREATE TABLE IF NOT EXISTS auth_refresh_tokens (
                jti VARCHAR(64) NOT NULL,
                user_id BIGINT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                tenant_id BIGINT NOT NULL,
                expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
                revoked_at TIMESTAMP WITH TIME ZONE,
                replaced_by VARCHAR(64),
                created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                PRIMARY KEY (jti)
            )"""
        )
    )
    op.execute(sa.text("CREATE INDEX IF NOT EXISTS ix_auth_refresh_user ON auth_refresh_tokens (user_id)"))
    op.execute(
        sa.text(
            """CREATE TABLE IF NOT EXISTS user_recovery_codes (
                id BIGINT GENERATED ALWAYS AS IDENTITY,
                user_id BIGINT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                tenant_id BIGINT NOT NULL,
                code_hash VARCHAR(64) NOT NULL,
                used_at TIMESTAMP WITH TIME ZONE,
                created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                PRIMARY KEY (id),
                CONSTRAINT urc_user_hash_key UNIQUE (user_id, code_hash)
            )"""
        )
    )
    op.execute(sa.text("CREATE INDEX IF NOT EXISTS ix_user_recovery_user ON user_recovery_codes (user_id)"))


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS user_recovery_codes CASCADE"))
    op.execute(sa.text("DROP TABLE IF EXISTS auth_refresh_tokens CASCADE"))
    op.execute(sa.text("ALTER TABLE users DROP COLUMN IF EXISTS token_version"))
    op.execute(sa.text("ALTER TABLE users DROP COLUMN IF EXISTS must_change_password"))
