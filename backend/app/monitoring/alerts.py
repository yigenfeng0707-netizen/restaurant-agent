"""监控告警（方案 7.3）：指标采集 + 告警落库/去重/恢复闭环 + 企业微信机器人推送。

指标与阈值（表 9）：
- 核心接口可用性 ≥99%/月；5 分钟错误率 >1% 即时告警
- 消息响应 P95 ≤3s；10 分钟 P95 >5s 即时告警
- 定时任务成功率 ≥99.5%；失败重试后仍失败即时告警
- 平台接口同步延迟 ≤10 分钟；>30 分钟即时告警
- token 成本：达预算 80% 预警、100% 限流；日环比异常即时告警
- 业务/质量（P15 闭环）：助手满意度过低、护栏拦截率偏高、会话队列积压

告警闭环：`emit_alert` 统一先落库（alerts 表，tenant_id=0 为平台级）再去重推送；
`evaluate_and_alert` 每轮评估阈值并对比库内活跃告警，指标恢复后自动置 resolved 并推送恢复通知。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from app.config import get_settings
from app.core.logging import get_logger
from app.core.redis import get_redis

logger = get_logger("app.monitoring")
settings = get_settings()


@dataclass
class SlidingWindow:
    """轻量内存滑窗：用于错误率与延迟 P95 计算。"""

    window_sec: int
    samples: deque[tuple[float, float]] = field(default_factory=deque)

    def add(self, value: float = 0.0) -> None:
        now = time.time()
        self.samples.append((now, value))
        while self.samples and now - self.samples[0][0] > self.window_sec:
            self.samples.popleft()

    def error_rate(self) -> float:
        if not self.samples:
            return 0.0
        errors = sum(1 for _, v in self.samples if v > 0)
        return errors / len(self.samples)

    def percentile(self, p: float) -> float:
        vals = sorted(v for _, v in self.samples)
        if not vals:
            return 0.0
        k = max(0, min(len(vals) - 1, int(p / 100 * (len(vals) - 1))))
        return vals[k]

    @property
    def count(self) -> int:
        return len(self.samples)


class Metrics:
    """应用内指标注册表：进程内聚合 + HTTP 探针暴露。

    规模期可无缝迁到 Prometheus；起步期（单人运维）优先零依赖、零成本。
    """

    def __init__(self) -> None:
        self.http_errors_5min = SlidingWindow(300)      # 值>0 记为一次错误
        self.msg_latency_10min = SlidingWindow(600)     # 值=端到端秒
        self.task_failures: dict[str, int] = {}         # job -> 连续失败计数
        self.sync_lag_sec: dict[str, float] = {}        # store -> 同步延迟秒
        self.queue_backlog: int = 0                     # 会话队列待处理消息数（最近一次评估）

    def record_http_request(self, status_code: int, duration_sec: float) -> None:
        self.http_errors_5min.add(1.0 if status_code >= 500 else 0.0)
        self.msg_latency_10min.add(duration_sec)

    def record_task_run(self, job: str, success: bool) -> None:
        if success:
            self.task_failures.pop(job, None)
        else:
            self.task_failures[job] = self.task_failures.get(job, 0) + 1

    def record_sync_lag(self, store_key: str, lag_sec: float) -> None:
        self.sync_lag_sec[store_key] = lag_sec

    def record_queue_backlog(self, backlog: int) -> None:
        self.queue_backlog = max(0, int(backlog))

    # ---- 阈值判断（方案 7.3）----
    def check_http_error_rate(self) -> bool:
        """5 分钟错误率超过 1%。"""
        return self.http_errors_5min.error_rate() > 0.01 and self.http_errors_5min.count >= 10

    def check_msg_p95(self) -> bool:
        """10 分钟 P95 超过 5 秒。"""
        return self.msg_latency_10min.percentile(95) > 5.0 and self.msg_latency_10min.count >= 20

    def check_task_failures(self) -> list[str]:
        """任一任务失败重试后仍失败（连续失败 ≥2 次）。"""
        return [job for job, n in self.task_failures.items() if n >= 2]

    def check_sync_lag(self) -> list[str]:
        """平台同步延迟超过 30 分钟。"""
        return [k for k, v in self.sync_lag_sec.items() if v > settings.sync_lag_alert_min * 60]

    def snapshot(self) -> dict:
        return {
            "http_error_rate_5min": round(self.http_errors_5min.error_rate(), 4),
            "http_samples_5min": self.http_errors_5min.count,
            "msg_p95_10min_sec": round(self.msg_latency_10min.percentile(95), 3),
            "msg_samples_10min": self.msg_latency_10min.count,
            "task_consecutive_failures": dict(self.task_failures),
            "sync_lag_sec": dict(self.sync_lag_sec),
            "queue_backlog": self.queue_backlog,
        }


metrics = Metrics()


class Alerter:
    """企业微信机器人告警：去重（同 key 30 分钟内不重复）与恢复通知。"""

    DEDUP_TTL_SEC = 1800

    def __init__(self, webhook_url: str | None = None) -> None:
        self.webhook_url = webhook_url or settings.wecom_webhook_url

    async def send(
        self,
        level: str,
        title: str,
        detail: str,
        dedup_key: str | None = None,
    ) -> bool:
        """发送告警；返回是否真正下发。

        - 静默/维护窗口内跳过推送（告警仍由 `emit_alert` 落库计数）；
        - 通知渠道由 `alert_settings.channels` 控制（企微机器人 + 通用 Webhook）；
        - 企业微信配置 `wecom_mention_mobiles` 时改用 text 消息 @负责人；
        - 同 key 30 分钟去重；未配置任何渠道时仅记日志。
        """
        from app.service.alert_svc import get_alert_settings

        cfg = await get_alert_settings()
        if cfg.get("muted"):
            logger.info(
                "告警静默窗口内跳过推送（已落库）",
                level=level,
                title=title,
                mute_until=cfg.get("mute_until"),
            )
            return False
        channels = cfg.get("channels") or {}
        wecom_url = self.webhook_url or settings.wecom_webhook_url
        has_wecom = bool(wecom_url and channels.get("wecom_enabled", True))
        has_feishu = bool(
            settings.feishu_webhook_url and channels.get("feishu_enabled", True)
        )
        has_webhook = bool(settings.alert_webhook_url and channels.get("webhook_enabled", True))
        if not has_wecom and not has_feishu and not has_webhook:
            logger.warning(
                "告警（未配置可用通知渠道，仅日志）", level=level, title=title, detail=detail
            )
            return False
        if dedup_key:
            redis = get_redis()
            dedup = f"alert:dedup:{dedup_key}"
            if not await redis.set(dedup, "1", ex=self.DEDUP_TTL_SEC, nx=True):
                logger.info("告警去重跳过", dedup_key=dedup_key)
                return False
        delivered = False
        if has_wecom:
            delivered = await self._send_wecom(wecom_url, level, title, detail) or delivered
        if has_feishu:
            delivered = (
                await self._send_feishu(settings.feishu_webhook_url, level, title, detail)
                or delivered
            )
        if has_webhook:
            delivered = await self._send_webhook(level, title, detail) or delivered
        return delivered

    async def _send_wecom(self, url: str, level: str, title: str, detail: str) -> bool:
        now_text = time.strftime("%Y-%m-%d %H:%M:%S")
        mobiles = [
            m.strip()
            for m in settings.wecom_mention_mobiles.replace("，", ",").split(",")
            if m.strip()
        ]
        if mobiles:
            payload: dict = {
                "msgtype": "text",
                "text": {
                    "content": f"【{level}】{title}\n时间：{now_text}\n详情：{detail}",
                    "mentioned_mobile_list": mobiles,
                },
            }
        else:
            payload = {
                "msgtype": "markdown",
                "markdown": {
                    "content": (
                        f"**【{level}】{title}**\n"
                        f"> 时间：{now_text}\n"
                        f"> 详情：{detail}"
                    )
                },
            }
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(url, json=payload)
            resp.raise_for_status()
            return True
        except Exception as exc:
            logger.error("企业微信告警发送失败", title=title, error=str(exc))
            return False

    async def _send_feishu(self, url: str, level: str, title: str, detail: str) -> bool:
        """飞书自定义机器人：text 消息；配置加签密钥时携带 timestamp + sign。"""
        now_text = time.strftime("%Y-%m-%d %H:%M:%S")
        payload: dict = {
            "msg_type": "text",
            "content": {
                "text": f"【{level}】{title}\n时间：{now_text}\n详情：{detail}"
            },
        }
        secret = settings.feishu_webhook_secret
        if secret:
            timestamp = str(int(time.time()))
            string_to_sign = f"{timestamp}\n{secret}"
            hmac_code = hmac.new(
                string_to_sign.encode("utf-8"), digestmod=hashlib.sha256
            ).digest()
            payload["timestamp"] = timestamp
            payload["sign"] = base64.b64encode(hmac_code).decode("utf-8")
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(url, json=payload)
            resp.raise_for_status()
            body = resp.json()
            if isinstance(body, dict) and body.get("code", 0) not in (0, None):
                logger.error(
                    "飞书告警返回错误", title=title, code=body.get("code"), msg=body.get("msg")
                )
                return False
            return True
        except Exception as exc:
            logger.error("飞书告警发送失败", title=title, error=str(exc))
            return False

    async def _send_webhook(self, level: str, title: str, detail: str) -> bool:
        payload = {
            "source": "restaurant-agent",
            "level": level,
            "title": title,
            "detail": detail,
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(settings.alert_webhook_url, json=payload)
            resp.raise_for_status()
            return True
        except Exception as exc:
            logger.error("通用 Webhook 告警发送失败", title=title, error=str(exc))
            return False

    async def resolve(self, dedup_key: str, title: str) -> None:
        redis = get_redis()
        await redis.delete(f"alert:dedup:{dedup_key}")
        await self.send("恢复", title, "指标已恢复正常")


alerter = Alerter()


async def _thresholds() -> dict:
    """业务告警阈值（DB 配置覆盖 env 默认；读取失败降级 env）。"""
    from app.service.alert_svc import get_alert_settings

    return (await get_alert_settings())["thresholds"]


async def emit_alert(
    level: str,
    title: str,
    detail: str,
    *,
    dedup_key: str | None = None,
    source: str = "monitor",
    alert_type: str | None = None,
    tenant_id: int = 0,
) -> bool:
    """统一告警出口：先落库（失败不影响推送）再去重推送企微，返回是否真正下发。"""
    key = alert_type or dedup_key or title
    try:
        from app.service.alert_svc import fire_alert

        await fire_alert(
            alert_type=key,
            level=level,
            title=title,
            detail=detail,
            source=source,
            dedup_key=dedup_key or key,
            tenant_id=tenant_id,
        )
    except Exception as exc:  # 告警落库失败不得影响主流程/推送
        logger.warning("告警落库失败（不影响推送）", alert=key, error=str(exc))
    return await alerter.send(level, title, detail, dedup_key=dedup_key or key)


# ---- 业务/质量告警检查（DB / Redis；异常由调用方捕获） ----


async def _check_assistant_satisfaction() -> dict[str, str] | None:
    """近 7 天助手反馈满意度低于阈值（样本数达标才告警）。"""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import case, func, select

    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.ai import AgentFeedback

    since = datetime.now(UTC) - timedelta(days=7)
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            row = (
                await session.execute(
                    select(
                        func.count(AgentFeedback.id),
                        func.coalesce(
                            func.sum(case((AgentFeedback.rating == 1, 1), else_=0)), 0
                        ),
                    ).where(AgentFeedback.created_at >= since)
                )
            ).one()
    total, up = int(row[0] or 0), int(row[1] or 0)
    th = await _thresholds()
    min_samples = int(th["satisfaction_min_samples"])
    min_rate = float(th["satisfaction_min_rate"])
    if total < min_samples:
        return None
    rate = up / total
    if rate >= min_rate:
        return None
    return {
        "alert_type": "assistant_satisfaction",
        "level": "警告",
        "title": "助手满意度低于阈值",
        "detail": (
            f"近 7 天满意度 {rate:.0%}（{up}/{total}，阈值 {min_rate:.0%}）"
        ),
        "source": "feedback",
    }


async def _check_guardrail_block_rate() -> dict[str, str] | None:
    """近 24 小时护栏拦截率高于阈值（样本数达标才告警）。"""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import case, func, select

    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.message import AgentReply

    since = datetime.now(UTC) - timedelta(hours=24)
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            row = (
                await session.execute(
                    select(
                        func.count(AgentReply.id),
                        func.coalesce(
                            func.sum(case((AgentReply.guardrail_hit == "blocked", 1), else_=0)),
                            0,
                        ),
                    ).where(AgentReply.created_at >= since)
                )
            ).one()
    total, blocked = int(row[0] or 0), int(row[1] or 0)
    th = await _thresholds()
    min_samples = int(th["guardrail_block_min_samples"])
    max_rate = float(th["guardrail_block_rate"])
    if total < min_samples:
        return None
    rate = blocked / total
    if rate <= max_rate:
        return None
    return {
        "alert_type": "guardrail_block_rate",
        "level": "警告",
        "title": "护栏拦截率偏高",
        "detail": (
            f"近 24 小时拦截率 {rate:.0%}（{blocked}/{total}，阈值 {max_rate:.0%}）"
        ),
        "source": "guardrail",
    }


async def _check_queue_backlog() -> dict[str, str] | None:
    """会话队列积压超过阈值。"""
    from app.tasks.queue import STREAM_KEY

    redis = get_redis()
    backlog = int(await redis.xlen(STREAM_KEY))
    metrics.record_queue_backlog(backlog)
    th = await _thresholds()
    limit = int(th["queue_backlog_threshold"])
    if backlog <= limit:
        return None
    return {
        "alert_type": "queue_backlog",
        "level": "警告",
        "title": "会话消息队列积压",
        "detail": f"待处理消息 {backlog} 条（阈值 {limit}）",
        "source": "queue",
    }


async def evaluate_and_alert() -> dict[str, list[str]]:
    """周期性评估阈值：触发告警（落库+企微去重推送），指标恢复时自动关闭并推送恢复通知。

    返回 {"fired": [告警类型...], "resolved": [已恢复类型...]}，便于手动触发接口与测试断言。
    """
    current: dict[str, tuple[str, str, str, str]] = {}
    snap = metrics.snapshot()
    if metrics.check_http_error_rate():
        current["http_error_rate"] = (
            "严重",
            "核心接口错误率告警",
            f"近5分钟错误率 {snap['http_error_rate_5min']:.2%}（阈值 1%）",
            "metrics",
        )
    if metrics.check_msg_p95():
        current["msg_p95"] = (
            "严重",
            "消息响应 P95 告警",
            f"近10分钟 P95={snap['msg_p95_10min_sec']}s（阈值 5s）",
            "metrics",
        )
    failed_jobs = metrics.check_task_failures()
    if failed_jobs:
        current["task_failure"] = (
            "严重",
            "定时任务连续失败",
            f"任务：{','.join(failed_jobs)}",
            "scheduler",
        )
    lagged = metrics.check_sync_lag()
    if lagged:
        current["sync_lag"] = (
            "警告",
            "平台同步延迟告警",
            f"超 {settings.sync_lag_alert_min} 分钟的门店键：{','.join(lagged[:5])}"
            f"（共 {len(lagged)} 个）",
            "sync",
        )

    # 业务/质量指标（DB/Redis 查询失败只记日志，不阻断其它告警评估）
    for check in (_check_assistant_satisfaction, _check_guardrail_block_rate, _check_queue_backlog):
        try:
            item = await check()
        except Exception as exc:
            logger.warning("业务告警检查失败", check=check.__name__, error=str(exc))
            item = None
        if item is not None:
            current[item["alert_type"]] = (
                item["level"],
                item["title"],
                item["detail"],
                item["source"],
            )

    fired: list[str] = []
    for key, (level, title, detail, source) in current.items():
        await emit_alert(level, title, detail, dedup_key=key, source=source, alert_type=key)
        fired.append(key)

    # 恢复闭环：库内活跃但本轮不再命中的告警 → resolved + 恢复通知
    resolved: list[str] = []
    try:
        from app.service.alert_svc import active_alert_types, resolve_alerts

        for key in await active_alert_types(tenant_id=0):
            if key in current:
                continue
            rows = await resolve_alerts(alert_type=key, tenant_id=0)
            if rows:
                await alerter.resolve(key, f"{rows[0]['title']}（已恢复）")
                resolved.append(key)
    except Exception as exc:
        logger.warning("告警恢复检查失败", error=str(exc))

    return {"fired": sorted(fired), "resolved": sorted(resolved)}


async def run_alert_loop(stop: asyncio.Event | None = None) -> None:
    """每分钟评估一次阈值。"""
    while stop is None or not stop.is_set():
        try:
            await evaluate_and_alert()
        except Exception as exc:
            logger.error("告警评估异常", error=str(exc))
        await asyncio.sleep(60)


AlertSender = Callable[[str, str, str], None]
