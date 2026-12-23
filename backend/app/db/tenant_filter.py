"""租户行级过滤：在应用层统一注入 tenant_id 条件（方案 3.3）。

实现要点（简单可靠、单人可维护）：
1. 提供 `tenant_query()` 帮助器：对带 tenant_id 的模型自动附加过滤条件。
2. 租户上下文缺失（且非系统级任务）时拒绝查询，杜绝跨租户泄露。
3. 单元测试通过断言来守住：同一表数据对 A 租户不可见（tests/unit/test_tenant_isolation.py）。

未采用 PostgreSQL RLS 的原因：托管基础版策略支持有限，且应用层过滤 +
测试断言对 300 店规模足够；规模期（>300 店）可按方案 9.1 触发条件再评估。
"""

from __future__ import annotations

from typing import TypeVar

from sqlalchemy import Select, select

from app.core.tenant import require_tenant_context

T = TypeVar("T")


def tenant_query(model: type[T]) -> Select:
    """构造带租户过滤的查询；模型必须含 tenant_id 列。"""
    ctx = require_tenant_context()
    stmt = select(model)
    tenant_col = getattr(model, "tenant_id", None)
    if tenant_col is None:
        raise AttributeError(f"模型 {model.__name__} 缺少 tenant_id 列，无法进行租户隔离")
    return stmt.where(tenant_col == ctx.tenant_id)
