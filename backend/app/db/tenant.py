"""租户行级过滤：ORM 事件级强制注入（spec 02 §4.1）。

- do_orm_execute：所有 SELECT 强制追加 tenant_id 条件（with_loader_criteria）。
- before_flush：写入自动补齐 tenant_id；跨租户写改抛 TenantScopeError。
- 跨租户运维操作须显式 `execution_options(skip_tenant_filter=True)` 并写审计。
"""

from __future__ import annotations

from contextvars import ContextVar

from sqlalchemy import event, inspection
from sqlalchemy.orm import Session, with_loader_criteria

from app.core.tenant import TenantContext, get_tenant_context
from app.db.mixins import TenantScopedMixin

# 迁移/巡检专用：绕过的租户门禁键
SKIP = "skip_tenant_filter"


class TenantScopeError(RuntimeError):
    """租户上下文缺失或跨租户访问。"""


def _current_tenant_id() -> int | None:
    ctx: TenantContext | None = get_tenant_context()
    return ctx.tenant_id if ctx else None


def _walk_subclasses() -> tuple[type, ...]:
    """TenantScopedMixin 的全部子类（含间接），按稳定顺序。"""
    found: list[type] = []
    stack = list(TenantScopedMixin.__subclasses__())
    while stack:
        cls = stack.pop()
        found.append(cls)
        stack.extend(cls.__subclasses__())
    return tuple(sorted(found, key=lambda c: c.__qualname__))


# 已映射子类缓存：以子类集合的标识做失效判断，模型模块后导入时自动重建
_seen_classes: tuple[type, ...] | None = None
_mapped_classes: list[type] = []


def _scoped_mapped_classes() -> list[type]:
    """所有已映射的 TenantScopedMixin 子类。

    注意：with_loader_criteria 对未映射的 mixin 基类不生效（SQLAlchemy 2.1
    移除 include_criteria 后），必须对具体映射类逐个注入。
    """
    global _seen_classes, _mapped_classes
    seen = _walk_subclasses()
    if seen != _seen_classes:
        _mapped_classes = [
            c for c in seen if inspection.inspect(c, raiseerr=False) is not None
        ]
        _seen_classes = seen
    return _mapped_classes


@event.listens_for(Session, "do_orm_execute")
def _tenant_filter(execute_state) -> None:  # type: ignore[no-untyped-def]
    if not execute_state.is_select:
        return
    if execute_state.execution_options.get(SKIP):
        return
    tid = _current_tenant_id()
    if tid is None:
        return  # 系统级任务（worker 定时任务按租户逐个设置上下文）
    options = [
        with_loader_criteria(cls, lambda cls: cls.tenant_id == tid)
        for cls in _scoped_mapped_classes()
    ]
    if options:
        execute_state.statement = execute_state.statement.options(*options)


@event.listens_for(Session, "before_flush")
def _tenant_fill(session, flush_context, instances) -> None:  # type: ignore[no-untyped-def]
    tid = _current_tenant_id()
    for obj in list(session.new):
        if isinstance(obj, TenantScopedMixin):
            if obj.tenant_id is None:
                if tid is None:
                    raise TenantScopeError(f"写入 {obj.__class__.__name__} 缺少租户上下文")
                obj.tenant_id = tid
            elif tid is not None and obj.tenant_id != tid:
                raise TenantScopeError(f"跨租户写入: {obj.__class__.__name__}#{obj.id}")
    for obj in list(session.dirty):
        if isinstance(obj, TenantScopedMixin) and tid is not None and obj.tenant_id != tid:
            raise TenantScopeError(f"跨租户改写: {obj.__class__.__name__}#{obj.id}")


def attach_tenant(ctx: TenantContext | None) -> None:
    """worker 侧每消息/每任务设置租户上下文的快捷入口。"""
    from app.core.tenant import set_tenant_context

    set_tenant_context(ctx)
