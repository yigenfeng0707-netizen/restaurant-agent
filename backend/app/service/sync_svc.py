"""平台数据同步应用服务（spec 01 §2.3 sync_svc）。

薄封装：订单拉取与差评同步的编排入口，供调度器调用。
适配器钩子按 (tenant_id, store_id, since) 返回写入条数。
"""

from __future__ import annotations

from app.tasks.jobs.order_pull import run_order_pull
from app.tasks.jobs.review_sync import run_review_sync

__all__ = ["sync_orders", "sync_reviews"]


async def sync_orders(adapter_hook=None) -> dict:
    """全量门店订单轮询（5 分钟周期，分片错峰）。"""
    return await run_order_pull(adapter_hook)


async def sync_reviews(adapter_hook=None, shard_only: bool = True) -> dict:
    """全量门店差评增量同步（30 分钟周期，分片错峰）。"""
    return await run_review_sync(shard_only=shard_only, adapter_hook=adapter_hook)
