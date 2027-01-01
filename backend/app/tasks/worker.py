"""worker 进程入口（spec 01 §6）：注册全部定时任务并优雅关闭。

- setup_logging（生产 JSON）；
- 注册 9 个定时任务（时间均 Asia/Shanghai）；
- scheduler.start()；
- SIGTERM/SIGINT 优雅关闭（scheduler.shutdown，最长等待 30 秒）。

运行：`python -m app.tasks.worker`。
"""

from __future__ import annotations

import asyncio
import contextlib
import signal

from app.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.service.privacy_svc import purge_due_deletions as run_privacy_purge
from app.tasks.jobs.audit_retention import ensure_audit_partitions, run_audit_retention
from app.tasks.jobs.brief import run_briefing
from app.tasks.jobs.expiry import run_expiry
from app.tasks.jobs.forecast_job import run_forecast
from app.tasks.jobs.ledger import run_monthly_ledger
from app.tasks.jobs.metrics_daily import run_metrics_daily
from app.tasks.jobs.order_pull import run_order_pull
from app.tasks.jobs.quota_reset import run_quota_reset
from app.tasks.jobs.reconcile import run_reconcile
from app.tasks.jobs.review_sync import run_review_sync
from app.tasks.scheduler import SHARD_COUNT, scheduler

logger = get_logger("app.tasks.worker")

SHUTDOWN_TIMEOUT_SEC = 30


def register_all_jobs() -> None:
    """注册全部定时任务（幂等，时间均 Asia/Shanghai）。"""
    settings = get_settings()

    # 每日经营简报 06:30
    scheduler.register_job("daily_brief", run_briefing, cron={"hour": 6, "minute": 30}, priority="low")
    # 次日备货建议 15:00
    scheduler.register_job("next_day_forecast", run_forecast, cron={"hour": 15, "minute": 0})
    # 多平台对账 09:00
    scheduler.register_job("reconcile", run_reconcile, cron={"hour": 9, "minute": 0})
    # 效期与证照提醒 08:00
    scheduler.register_job("expiry_reminder", run_expiry, cron={"hour": 8, "minute": 0})
    # 差评增量同步：每 review_poll_sec/20（槽宽，默认 90s）触发一批门店（评审 A5：
    # 完整周期注册会让 current_shard 恒为同一分片，19/20 门店永不轮询）
    scheduler.register_job(
        "review_sync",
        run_review_sync,
        interval_sec=max(settings.review_poll_sec // SHARD_COUNT, 1),
        sharding=True,
        priority="low",
    )
    # 美团订单轮询：每 meituan_order_poll_sec/20（槽宽，默认 15s）触发一批门店
    # 评审债务：注入真实适配器钩子（拉取 → orders/order_items 幂等落库 + 手机号 HMAC 归一）
    from app.service.order_svc import meituan_order_hook

    scheduler.register_job(
        "order_pull",
        run_order_pull,
        interval_sec=max(settings.meituan_order_poll_sec // SHARD_COUNT, 1),
        sharding=True,
        priority="low",
        adapter_hook=meituan_order_hook,
    )
    # 配额重置：每月 1 日 00:05
    scheduler.register_job("quota_reset", run_quota_reset, cron={"day": 1, "hour": 0, "minute": 5})
    # 月度台账：每月 1 日 00:30
    scheduler.register_job("monthly_ledger", run_monthly_ledger, cron={"day": 1, "hour": 0, "minute": 30})
    # 指标聚合：每日 01:00
    scheduler.register_job("metrics_daily", run_metrics_daily, cron={"hour": 1, "minute": 0})
    # 审计保留期清理（180 天）：每日 02:00
    scheduler.register_job("audit_retention", run_audit_retention, cron={"hour": 2, "minute": 0})
    # audit_logs 月分区维护：每月 1 日 00:10（评审债务：分区表预建未来分区）
    scheduler.register_job(
        "audit_partition_maint", ensure_audit_partitions, cron={"day": 1, "hour": 0, "minute": 10}
    )
    # 顾客硬删（观察期 30 天到期）：每日 03:30
    scheduler.register_job("privacy_purge", run_privacy_purge, cron={"hour": 3, "minute": 30})
    # 告警阈值评估：每分钟（评审 P2：指标采集后从未评估告警）
    from app.monitoring.alerts import evaluate_and_alert

    scheduler.register_job("alert_evaluate", evaluate_and_alert, interval_sec=60, priority="low")
    # 渠道健康探针：每分钟（评审债务：降级状态机接线，spec 04 §6）
    from app.tasks.jobs.channel_health import probe_channels, replay_pending

    scheduler.register_job("channel_probe", probe_channels, interval_sec=60, priority="low")
    # 暂存动作回放：每 5 分钟（渠道恢复后补同步）
    scheduler.register_job("channel_replay", replay_pending, interval_sec=300, priority="low")
    # 平台凭证刷新：每 6 小时（距过期 ≤7 天提前刷新，spec 04 §5.3）
    from app.tasks.jobs.token_refresh import run_token_refresh

    scheduler.register_job("token_refresh", run_token_refresh, interval_sec=21600, priority="low")


async def _shutdown() -> None:
    """优雅关闭调度器，最长等待 SHUTDOWN_TIMEOUT_SEC 秒。"""
    logger.info("收到退出信号，开始优雅关闭")
    try:
        await asyncio.wait_for(asyncio.to_thread(scheduler.shutdown, True), timeout=SHUTDOWN_TIMEOUT_SEC)
    except TimeoutError:
        logger.warning("优雅关闭超时，强制退出")
        scheduler.shutdown(wait=False)


async def _send_reply_to_customer(msg: dict, reply: str) -> None:
    """编排完成后按渠道回发顾客（评审 A1：策略 A 的客服消息补发通道）。

    - 微信：经 WechatOfficialAdapter.send（openid 仅内存/队列流转）；
    - 降级状态机（spec 04 §6，评审债务接线）：渠道 degraded 时不外发，转 pending_actions
      待恢复回放；成功/失败计入渠道健康统计，连续失败触发降级；
    - 其他渠道（美团/抖音 IM）：无出站资质时记录日志（待适配器补齐）。
    """
    channel = str(msg.get("channel", ""))
    customer = msg.get("customer") or {}
    tenant_id = int(msg.get("tenant_id", 0) or 0)
    store_id = int(msg.get("store_id", 0) or 0)
    if not reply:
        return
    try:
        if channel == "wechat_mp":
            from app.platforms.adapters.base import TenantContext
            from app.platforms.adapters.wechat import WechatOfficialAdapter
            from app.platforms.degrade import ChannelHealth, append_pending_action
            from app.platforms.models import Channel, Customer, MessageContent

            openid = str(customer.get("openid") or "")
            if not openid:
                logger.warning("微信补发缺少 openid，跳过", msg_id=msg.get("msg_id"))
                return
            health = ChannelHealth()
            if await health.is_degraded(Channel.WECHAT_OFFICIAL):
                # 仅记录模式：不外发，恢复后由 channel_health.replay_pending 回放
                await append_pending_action(
                    Channel.WECHAT_OFFICIAL, tenant_id, store_id,
                    action_type="send_custom_message", target_ref=openid, content=reply,
                )
                logger.info(
                    "渠道降级中，回复转暂存待回放",
                    msg_id=msg.get("msg_id"), channel=channel,
                )
                return
            ctx = TenantContext(tenant_id=tenant_id, store_id=store_id, channel=Channel.WECHAT_OFFICIAL)
            adapter = WechatOfficialAdapter()
            await adapter.send(
                ctx,
                Customer(customer_hash=str(customer.get("customer_hash") or ""), platform_customer_id=openid),
                MessageContent(msg_type="text", text=reply),
            )
            await health.record_call(Channel.WECHAT_OFFICIAL, True)
            logger.info("客服消息补发完成", msg_id=msg.get("msg_id"), channel=channel)
        else:
            logger.info("渠道暂无主动下发通道，仅记录", channel=channel, msg_id=msg.get("msg_id"))
    except Exception as exc:
        logger.warning("顾客回发失败", msg_id=msg.get("msg_id"), channel=channel, error=str(exc))
        try:
            from app.platforms.degrade import ChannelHealth
            from app.platforms.models import Channel

            health = ChannelHealth()
            await health.record_call(Channel.WECHAT_OFFICIAL, False)
            if await health.should_degrade(Channel.WECHAT_OFFICIAL):
                await health.mark_degraded(Channel.WECHAT_OFFICIAL)
        except Exception:
            pass


async def _session_message_handler(msg: dict) -> None:
    """队列消息处理器：编排 → 回发（评审 A1 接线）。"""
    from app.agent.orchestrator import handle

    out = await handle(msg)
    from app.agent.orchestrator import HANDOFF_HOLD_REPLY

    # handoff 且非护栏/话术库预设文本（auto_send=False）时，不向顾客外发模型自由文本，仅发固定受理语
    if out.get("reply") and bool(out.get("auto_send", True)):
        await _send_reply_to_customer(msg, str(out["reply"]))
    elif out.get("handoff"):
        await _send_reply_to_customer(msg, HANDOFF_HOLD_REPLY)
    if out.get("notify_owner") or out.get("handoff"):
        from app.monitoring.alerts import alerter

        title = "会话转人工待处理" if out.get("handoff") else "收到需关注消息"
        await alerter.send(
            "warn",
            title,
            f"msg_id={msg.get('msg_id')} 意图={out.get('intent')} 护栏={out.get('guardrail_rules')}",
        )


async def _run() -> None:
    from app.service.quota_svc import init_gateway_metering
    from app.tasks.queue import consume_session_queue, set_handler

    # 评审 P1：worker 侧 LLM 调用同样要过配额与计量（web 在 lifespan 注入，worker 在此注入）
    try:
        await init_gateway_metering()
    except Exception as exc:
        logger.warning("worker 网关计量注入失败（LLM 调用将不计量）", error=str(exc))

    set_handler(_session_message_handler)
    scheduler.start()
    consumer = asyncio.create_task(consume_session_queue(), name="session-queue-consumer")
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    consumer.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await consumer
    await _shutdown()


def main() -> None:
    """worker 主入口：初始化日志 → 注册任务 → 启动调度器与队列消费 → 等待退出信号。"""
    settings = get_settings()
    setup_logging(json_output=settings.is_prod)
    logger.info(
        "worker 启动",
        env=settings.env,
        review_poll_sec=settings.review_poll_sec,
        meituan_order_poll_sec=settings.meituan_order_poll_sec,
    )
    register_all_jobs()
    asyncio.run(_run())
    logger.info("worker 已退出")


if __name__ == "__main__":
    main()
