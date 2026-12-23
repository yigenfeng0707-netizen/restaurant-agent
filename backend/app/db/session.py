"""异步数据库会话工厂与环境级引擎。"""

from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings

_settings = get_settings()

engine = create_async_engine(
    _settings.database_url,
    pool_size=_settings.db_pool_size,
    max_overflow=_settings.db_max_overflow,
    pool_timeout=_settings.db_pool_timeout,
    echo=False,
    future=True,
)

AsyncSessionFactory = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
)


async def get_db() -> AsyncIterator[AsyncSession]:
    """FastAPI 依赖：每请求一会话，提交或异常回滚。"""
    async with AsyncSessionFactory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


# 注册租户行级过滤事件监听（do_orm_execute / before_flush）
# 必须在应用启动路径上被 import 一次；此导入保证事件随 session 模块生效。
from app.db import tenant as _tenant_filter  # noqa: E402,F401
