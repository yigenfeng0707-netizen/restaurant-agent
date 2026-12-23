"""渠道健康探针与暂存动作回放（评审债务：降级状态机接线，spec 04 §6）。

- probe_channels（每分钟）：对已授权渠道做轻量探针，驱动 降级/恢复 状态机；
  恢复时回推同步游标至 degraded_since（订单/评价补同步由既有轮询任务完成）。
- replay_pending（每 5 分钟）：渠道 normal 时回放 pending_actions（FIFO，72h 时效）。

降级判定/恢复判定/回放规则均在 platforms/degrade.py，本模块只做调度接线。
"""

from __future__ import annotations

from sqlalchemy import select

from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.models.audit import SyncCursor
from app.models.tenant import PlatformAccount
from app.platforms.adapters.base import TenantContext
from app.platforms.degrade import ChannelHealth, replay_pending_actions, rewind_cursor_for_recovery

logger = get_logger("app.tasks.jobs.channel_health")


def _adapter_for(platform: str):
    """DB platform 值 → 适配器实例（懒加载，避免循环导入）。"""
    if platform == "wechat_mp":
        from app.platforms.adapters.wechat import WechatOfficialAdapter

        return WechatOfficialAdapter()
    if platform == "meituan":
        from app.platforms.adapters.meituan import MeituanAdapter

        return MeituanAdapter()
    if platform == "douyin_wm":
        from app.platforms.adapters.douyin import DouyinAdapter

        return DouyinAdapter()
    return None


async def _authorized_platforms() -> list[tuple[str, int, int]]:
    """已授权渠道的首个账号 (platform, tenant_id, store_id)，作为探针目标。"""
    async with AsyncSessionFactory() as session:
        rows = (
            await session.execute(
                select(PlatformAccount.platform, PlatformAccount.tenant_id, PlatformAccount.store_id)
                .where(PlatformAccount.status == "active")
                .order_by(PlatformAccount.id)
            )
        ).all()
    seen: set[str] = set()
    targets: list[tuple[str, int, int]] = []
    for platform, tenant_id, store_id in rows:
        if platform in seen:
            continue
        seen.add(platform)
        targets.append((platform, tenant_id, store_id))
    return targets


async def probe_channels() -> None:
    """渠道健康探针（每分钟）：连续 2 次失败或错误率 >50% 触降级；恢复需连续 3 次成功。"""
    health = ChannelHealth()
    try:
        targets = await _authorized_platforms()
    except Exception as e:  # noqa: BLE001
        logger.warning("探针目标查询失败", error=str(e))
        return
    for platform, tenant_id, store_id in targets:
        adapter = _adapter_for(platform)
        if adapter is None:
            continue
        ctx = TenantContext(tenant_id=tenant_id, store_id=store_id)
        try:
            ok = bool(await adapter.health_probe(ctx))  # type: ignore[attr-defined]
        except Exception as e:  # noqa: BLE001
            logger.warning("渠道探针异常", platform=platform, error=str(e))
            ok = False
        await health.record_probe(platform, ok)
        if ok:
            # 成功调用计入恢复判定（连续 3 次且窗口错误率 <10% → normal）
            await health.record_call(platform, True)
            if await health.record_recovery(platform):
                await _on_recovered(platform)
        else:
            if await health.should_degrade(platform):
                await health.mark_degraded(platform)


async def _on_recovered(platform: str) -> None:
    """恢复钩子：回推同步游标至降级开始时刻（补同步去重靠幂等键）。"""
    since = await rewind_cursor_for_recovery(platform)
    if since is None:
        return
    try:
        async with AsyncSessionFactory() as session:
            rows = (
                await session.execute(
                    select(SyncCursor).where(SyncCursor.channel == platform)
                )
            ).scalars().all()
            for cursor in rows:
                cursor.last_synced_at = since
            await session.commit()
        logger.info(
            "渠道恢复，游标已回推至降级起点",
            platform=platform, since=since.isoformat(),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("游标回推失败", platform=platform, error=str(e))


async def replay_pending() -> None:
    """暂存动作回放（每 5 分钟）：渠道 normal 时按 FIFO 补发，超 72h 标记 expired。"""
    from app.platforms.models import Channel

    health = ChannelHealth()
    for channel in (Channel.WECHAT_OFFICIAL, Channel.MEITUAN, Channel.DOUYIN):
        send_fn = _send_fn_for(channel)
        if send_fn is None:
            continue  # 渠道暂无出站通道（美团/抖音 IM），pending 留存待适配器补齐
        try:
            if await health.is_degraded(channel):
                continue
            summary = await replay_pending_actions(channel, send_fn)
            if summary.get("replayed") or summary.get("expired") or summary.get("failed"):
                logger.info("渠道暂存动作回放", channel=channel.value, **summary)
        except Exception as e:  # noqa: BLE001
            logger.warning("暂存动作回放失败", channel=channel.value, error=str(e))


def _send_fn_for(channel: Channel):
    """渠道 → 回放发送函数；无出站通道的渠道返回 None（回放跳过并记日志）。"""
    if channel == Channel.WECHAT_OFFICIAL:

        async def _send_wechat(action) -> bool:  # type: ignore[no-untyped-def]
            from app.platforms.adapters.wechat import WechatOfficialAdapter
            from app.platforms.models import Customer, MessageContent

            adapter = WechatOfficialAdapter()
            ctx = TenantContext(tenant_id=action.tenant_id, store_id=action.store_id, channel=channel)
            msg_id = await adapter.send(
                ctx,
                Customer(customer_hash="", platform_customer_id=action.target_ref),
                MessageContent(msg_type="text", text=action.content),
            )
            return bool(msg_id)

        return _send_wechat
    return None


__all__ = ["probe_channels", "replay_pending"]
