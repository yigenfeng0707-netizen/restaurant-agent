"""租户上下文：基于 contextvar 的请求级租户注入（方案 3.3）。

- 全部单租户操作经租户上下文隔离；应用层统一注入，杜绝跨租户查询。
- DB 查询拦截器（app/db/tenant_filter.py）读取本上下文强制注入 tenant_id 条件。
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models.tenant import Tenant, Store

_current: ContextVar[TenantContext | None] = ContextVar("tenant_context", default=None)


@dataclass(frozen=True)
class TenantContext:
    """请求级租户上下文：商户（租户）+ 门店（可选）。"""

    tenant_id: int
    store_id: int | None = None
    role: str = "owner"  # owner / staff / admin（平台运营）

    def require_store(self) -> int:
        if self.store_id is None:
            raise ValueError("当前上下文缺少门店（store_id）")
        return self.store_id


def set_tenant_context(ctx: TenantContext | None) -> None:
    _current.set(ctx)


def get_tenant_context() -> TenantContext | None:
    return _current.get()


def require_tenant_context() -> TenantContext:
    ctx = _current.get()
    if ctx is None:
        raise PermissionError("当前请求未携带租户上下文（未认证或非租户级接口）")
    return ctx


class TenantScopedError(Exception):
    """跨租户访问或缺失租户上下文时抛出。"""
