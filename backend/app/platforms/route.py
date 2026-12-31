"""webhook 回调路由：按平台账号（platform_accounts.app_id）解析租户/门店。

规则：
- 优先按 `platform + app_id` 查 `platform_accounts`（状态 active/expired 均算，token 过期不代表账号注销）；
- 未命中时：非生产环境回退 dev 默认 (1, 1)（保持演示与本地联调体验）；生产 fail-closed 返回 None；
- 回调发生在租户上下文建立之前，属于显式跨租户系统查询，用 without_tenant_filter() 绕过行级过滤。
"""

from __future__ import annotations

from app.config import get_settings
from app.core.logging import get_logger
from app.db.tenant import without_tenant_filter

logger = get_logger("app.platforms.route")

# 非生产环境的兜底门店（演示/本地联调）
DEV_DEFAULT_STORE: tuple[int, int] = (1, 1)


async def resolve_store_by_app_id(platform: str, app_id: str) -> tuple[int, int] | None:
    """按平台 + 平台账号 app_id 查 platform_accounts，命中返回 (tenant_id, store_id)。"""
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.tenant import PlatformAccount

    app_id = (app_id or "").strip()
    if not app_id:
        return None
    async with AsyncSessionFactory() as session:
        with without_tenant_filter():
            row = (
                await session.scalars(
                    select(PlatformAccount)
                    .where(
                        PlatformAccount.platform == platform,
                        PlatformAccount.app_id == app_id,
                        PlatformAccount.status.in_(("active", "expired")),
                    )
                    .order_by(PlatformAccount.id)
                    .limit(1)
                )
            ).first()
    if row is None:
        return None
    return int(row.tenant_id), int(row.store_id)


async def resolve_webhook_store(platform: str, app_id: str) -> tuple[int, int] | None:
    """webhook 路由入口：查表命中返回 (tenant_id, store_id)；未命中非生产回退 (1,1)，生产返回 None。"""
    hit = await resolve_store_by_app_id(platform, app_id)
    if hit is not None:
        return hit
    if get_settings().is_prod:
        logger.warning("webhook 平台账号未登记，拒绝路由", platform=platform, app_id=(app_id or "")[:24])
        return None
    return DEV_DEFAULT_STORE


__all__ = ["DEV_DEFAULT_STORE", "resolve_store_by_app_id", "resolve_webhook_store"]
