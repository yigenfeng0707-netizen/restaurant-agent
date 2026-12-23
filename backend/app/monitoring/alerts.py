"""监控告警（方案 7.3）：指标采集 + 企业微信机器人告警 + 告警去重与恢复通知。

指标与阈值（表 9）：
- 核心接口可用性 ≥99%/月；5 分钟错误率 >1% 即时告警
- 消息响应 P95 ≤3s；10 分钟 P95 >5s 即时告警
- 定时任务成功率 ≥99.5%；失败重试后仍失败即时告警
- 平台接口同步延迟 ≤10 分钟；>30 分钟即时告警
- token 成本：达预算 80% 预警、100% 限流；日报
- 拨测每分钟，连续 3 次失败即时告警
"""

from __future__ import annotations

import asyncio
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
        """发送告警；返回是否真正下发。webhook 未配置时仅记日志。"""
        if not self.webhook_url:
            logger.warning("告警（未配置企业微信机器人，仅日志）", level=level, title=title, detail=detail)
            return False
        redis = get_redis()
        if dedup_key:
            dedup = f"alert:dedup:{dedup_key}"
            if not await redis.set(dedup, "1", ex=self.DEDUP_TTL_SEC, nx=True):
                logger.info("告警去重跳过", dedup_key=dedup_key)
                return False
        payload = {
            "msgtype": "markdown",
            "markdown": {
                "content": (
                    f"**【{level}】{title}**\n"
                    f"> 时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
                    f"> 详情：{detail}"
                )
            },
        }
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(self.webhook_url, json=payload)
            resp.raise_for_status()
            return True
        except Exception as exc:  # noqa: BLE001
            logger.error("告警发送失败", title=title, error=str(exc))
            return False

    async def resolve(self, dedup_key: str, title: str) -> None:
        redis = get_redis()
        await redis.delete(f"alert:dedup:{dedup_key}")
        await self.send("恢复", title, "指标已恢复正常")


alerter = Alerter()


async def evaluate_and_alert() -> None:
    """周期性评估阈值并触发告警（由 worker 每分钟调度）。"""
    fired: list[tuple[str, str, str]] = []
    if metrics.check_http_error_rate():
        snap = metrics.snapshot()
        fired.append((
            "严重", "核心接口错误率告警",
            f"近5分钟错误率 {snap['http_error_rate_5min']:.2%}（阈值 1%）",
        ))
    if metrics.check_msg_p95():
        snap = metrics.snapshot()
        fired.append((
            "严重", "消息响应 P95 告警",
            f"近10分钟 P95={snap['msg_p95_10min_sec']}s（阈值 5s）",
        ))
    failed_jobs = metrics.check_task_failures()
    if failed_jobs:
        fired.append(("严重", "定时任务连续失败", f"任务：{','.join(failed_jobs)}"))
    lagged = metrics.check_sync_lag()
    if lagged:
        fired.append((
            "警告", "平台同步延迟告警",
            f"超 30 分钟的门店键：{','.join(lagged[:5])}（共 {len(lagged)} 个）",
        ))
    for level, title, detail in fired:
        await alerter.send(level, title, detail, dedup_key=title)


async def run_alert_loop(stop: asyncio.Event | None = None) -> None:
    """每分钟评估一次阈值。"""
    while stop is None or not stop.is_set():
        try:
            await evaluate_and_alert()
        except Exception as exc:  # noqa: BLE001
            logger.error("告警评估异常", error=str(exc))
        await asyncio.sleep(60)


AlertSender = Callable[[str, str, str], None]
