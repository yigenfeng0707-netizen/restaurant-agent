"""任务公共工具：活跃门店遍历（含租户上下文注入）与 Upsert 辅助。

约定：租户/门店遍历统一经 `iter_active_stores()`，自动对每个租户
`set_tenant_context`，使 ORM 行级过滤（app/db/tenant.py）按租户隔离。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date
from typing import Any

from sqlalchemy import Date, cast, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.logging import get_logger
from app.core.tenant import TenantContext, set_tenant_context
from app.db.session import AsyncSessionFactory
from app.models.tenant import Store, Tenant

logger = get_logger("app.tasks.jobs")


async def iter_active_stores() -> AsyncIterator[tuple[Tenant, Store]]:
    """遍历活跃租户下的营业门店，逐租户注入租户上下文。

    调度入口是受控系统操作：跨租户枚举须显式声明 bypass，随后按租户切换上下文。
    会话在迭代期间保持打开，调用方在循环体内完成自己的读写会话。
    """
    from app.db.tenant import without_tenant_filter

    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            tenants = (await session.scalars(select(Tenant).where(Tenant.status == "active"))).all()
            snapshot = []
            for tenant in tenants:
                stores = (
                    await session.scalars(select(Store).where(Store.tenant_id == tenant.id, Store.status.in_(("open", "temp_close"))))
                ).all()
                snapshot.extend((tenant, store) for store in stores)
    try:
        for tenant, store in snapshot:
            set_tenant_context(TenantContext(tenant_id=tenant.id, store_id=store.id, role="owner"))
            yield tenant, store
    finally:
        set_tenant_context(None)


async def list_active_stores() -> list[tuple[Tenant, Store]]:
    """收集形式的 `iter_active_stores`（适合需要提前全量加载的场景）。"""
    result: list[tuple[Tenant, Store]] = []
    async for tenant, store in iter_active_stores():
        result.append((tenant, store))
    return result


def day_column(column: Any) -> Any:
    """把时间戳列 cast 为日期（门店本地时区精确转换由库侧 timezone 处理，此处按数据库时区近似）。"""
    return cast(column, Date)


def pg_upsert(model: Any, values: dict[str, Any], conflict: list[str], set_: dict[str, Any]) -> Any:
    """PostgreSQL UPSERT 语句（ON CONFLICT DO UPDATE）。"""
    stmt = pg_insert(model).values(**values)
    return stmt.on_conflict_do_update(index_elements=conflict, set_=set_)


def to_float(value: Any) -> float:
    """Decimal/None 安全转 float。"""
    if value is None:
        return 0.0
    return float(value)


def validate_date(value: str | None, default: date) -> date:
    """可选日期字符串参数解析。"""
    return date.fromisoformat(value) if value else default
