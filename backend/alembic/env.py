"""Alembic 环境：异步引擎 + 项目模型自动导入（metadata.target_metadata）。

迁移规范（docs/spec/02-数据模型设计.md）：
- 前向兼容：新字段必须可空或有 server_default；旧字段保留不删（保留期≥1 个发布周期）。
- 每次迁移必须有对应 downgrade；上线前先在 staging 执行并回滚验证。
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 导入全部模型以填充 metadata
from app.config import get_settings  # noqa: E402
from app.db.base import Base  # noqa: E402
import app.models  # noqa: E402,F401

settings = get_settings()
# 迁移使用 dba_ddl 专用连接（运行时应用账号 app_rw 无 DDL 权限）；未配置时回落应用连接
config.set_main_option(
    "sqlalchemy.url", settings.migration_database_url or settings.database_url
)
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
