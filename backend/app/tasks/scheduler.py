"""APScheduler 调度器封装（spec 01 §5.5）。

职责：
- `register_job` 幂等注册（同名先移除）；trigger 支持 cron 字典或 interval 秒。
- 执行 wrapper 自动写 `scheduled_job_runs`（started/finished/status/rows_affected/error）
  + `metrics.record_task_run`；失败按 60/180/300 秒退避重试 `retry` 次。
- `time_slot` 将门店 ID 哈希到时间槽，供分片错峰任务使用。
- 全局 `scheduler` 单例；模块导入时**不**启动。
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import update

from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.models.audit import ScheduledJobRun
from app.monitoring.alerts import metrics

logger = get_logger("app.tasks.scheduler")

TIMEZONE = "Asia/Shanghai"
RETRY_BACKOFF_SEC: tuple[int, ...] = (60, 180, 300)
SHARD_COUNT = 20

JobFunc = Callable[..., Coroutine[Any, Any, dict]]


def time_slot(store_id: int, period_sec: int, shard_count: int = SHARD_COUNT) -> int:
    """门店 ID 哈希到时间槽（秒偏移）：sha256 前 8 字节 int mod shard_count × (周期/分片数)。"""
    digest = hashlib.sha256(str(store_id).encode("utf-8")).digest()
    shard = int.from_bytes(digest[:8], "big") % shard_count
    slot_sec = max(period_sec // shard_count, 1)
    return shard * slot_sec


def shard_index(store_id: int, shard_count: int = SHARD_COUNT) -> int:
    """门店所属分片号（0..shard_count-1），供分片任务挑选本槽门店。"""
    digest = hashlib.sha256(str(store_id).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % shard_count


def current_shard(period_sec: int, shard_count: int = SHARD_COUNT) -> int:
    """当前时间所处分片号（按 period_sec 周期循环）。"""
    slot_sec = max(period_sec // shard_count, 1)
    return int(datetime.now(UTC).timestamp() // slot_sec) % shard_count


class JobScheduler:
    """定时任务调度器：注册、执行包装、重试与运行记录。"""

    def __init__(self) -> None:
        self._scheduler = AsyncIOScheduler(timezone=TIMEZONE, job_defaults={"coalesce": True})
        self._semaphores: dict[str, asyncio.Semaphore] = {}

    # ---- 注册 ----
    def register_job(
        self,
        name: str,
        func: JobFunc,
        trigger: dict | None = None,
        interval_sec: int | None = None,
        cron: dict | None = None,
        sharding: bool = False,
        max_concurrency: int = 8,
        retry: int = 3,
        priority: str = "core",
        **job_kwargs: Any,
    ) -> None:
        """幂等注册任务（同名先移除）。trigger/cron 为 CronTrigger 参数字典，interval_sec 为间隔秒。"""
        trig = self._build_trigger(trigger=trigger, interval_sec=interval_sec, cron=cron)
        if any(job.id == name for job in self._scheduler.get_jobs()):
            self._scheduler.remove_job(name)
        self._semaphores[name] = asyncio.Semaphore(max(1, max_concurrency))
        # job_kwargs 由 _wrap 闭包内部应用（func(**job_kwargs)），
        # 此处不可再传 kwargs=（APScheduler 会对 wrapper 重复校验/注入，双应用报错）
        self._scheduler.add_job(
            self._wrap(name, func, retry, priority, job_kwargs),
            trig,
            id=name,
            replace_existing=True,
            misfire_grace_time=300,
            max_instances=max(1, max_concurrency),
        )
        logger.info(
            "注册定时任务",
            name=name,
            trigger=str(trig),
            sharding=sharding,
            max_concurrency=max_concurrency,
            retry=retry,
            priority=priority,
        )

    @staticmethod
    def _build_trigger(
        trigger: dict | None, interval_sec: int | None, cron: dict | None
    ) -> CronTrigger | IntervalTrigger:
        cron_args = cron or (trigger if isinstance(trigger, dict) else None)
        if cron_args is not None:
            return CronTrigger(**cron_args)
        if interval_sec is not None:
            return IntervalTrigger(seconds=interval_sec)
        if trigger is not None:
            return IntervalTrigger(**trigger)
        msg = "register_job 需要 trigger(cron 字典)、cron 或 interval_sec 之一"
        raise ValueError(msg)

    # ---- 执行包装 ----
    def _wrap(
        self, name: str, func: JobFunc, retry: int, priority: str, job_kwargs: dict[str, Any]
    ) -> JobFunc:
        async def wrapped() -> dict:
            async with self._semaphores[name]:
                return await self._run_once(name, func, retry, priority, job_kwargs)

        return wrapped

    async def _run_once(
        self, name: str, func: JobFunc, retry: int, priority: str, job_kwargs: dict[str, Any]
    ) -> dict:
        started = datetime.now(UTC)
        run_id = await self._open_run(name, started)
        result: dict = {}
        error: str | None = None
        for attempt in range(retry + 1):
            try:
                result = await func(**job_kwargs) if job_kwargs else await func()
                error = None
                break
            except Exception as exc:  # 任务级兜底：记录并重试
                error = f"{type(exc).__name__}: {exc}"
                if attempt >= retry:
                    logger.error("定时任务最终失败", name=name, attempt=attempt + 1, error=error)
                    break
                backoff = RETRY_BACKOFF_SEC[min(attempt, len(RETRY_BACKOFF_SEC) - 1)]
                logger.warning(
                    "定时任务失败，退避重试", name=name, attempt=attempt + 1, backoff_sec=backoff, error=error
                )
                await asyncio.sleep(backoff)

        success = error is None
        rows = self._rows_affected(result)
        finished = datetime.now(UTC)
        await self._close_run(run_id, finished, success, rows, result, error)
        metrics.record_task_run(name, success)
        if not success:
            from app.monitoring.alerts import emit_alert

            await emit_alert(
                "严重",
                f"定时任务失败：{name}",
                error or "未知错误",
                dedup_key=f"task_fail:{name}",
                source="scheduler",
                alert_type=f"task_fail:{name}",
            )
        logger.info(
            "任务执行完成",
            name=name,
            success=success,
            rows=rows,
            priority=priority,
            elapsed_sec=round((finished - started).total_seconds(), 2),
        )
        return result

    @staticmethod
    def _rows_affected(result: dict) -> int | None:
        if not isinstance(result, dict):
            return None
        for key in ("rows_affected", "stores", "checked", "items"):
            value = result.get(key)
            if isinstance(value, int):
                return value
        return None

    @staticmethod
    async def _open_run(name: str, started: datetime) -> int | None:
        run = ScheduledJobRun(job_name=name, started_at=started, status="running")
        try:
            async with AsyncSessionFactory() as session:
                session.add(run)
                await session.commit()
                return run.id
        except Exception as exc:  # 记录失败不得阻断任务本身
            logger.error("写 scheduled_job_runs(started) 失败", name=name, error=str(exc))
            return None

    @staticmethod
    async def _close_run(
        run_id: int | None,
        finished: datetime,
        success: bool,
        rows: int | None,
        result: dict,
        error: str | None,
    ) -> None:
        if run_id is None:
            return
        try:
            async with AsyncSessionFactory() as session:
                await session.execute(
                    update(ScheduledJobRun)
                    .where(ScheduledJobRun.id == run_id)
                    .values(
                        finished_at=finished,
                        status="success" if success else "failed",
                        rows_affected=rows,
                        result=result if isinstance(result, dict) else None,
                        error=error,
                    )
                )
                await session.commit()
        except Exception as exc:
            logger.error("写 scheduled_job_runs(finished) 失败", run_id=run_id, error=str(exc))

    # ---- 生命周期 ----
    def start(self) -> None:
        if not self._scheduler.running:
            self._scheduler.start()
            logger.info("调度器已启动", jobs=self.job_names)

    def shutdown(self, wait: bool = True) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=wait)
            logger.info("调度器已关闭")

    def list_jobs(self) -> list[str]:
        return self.job_names

    @property
    def job_names(self) -> list[str]:
        return [job.id for job in self._scheduler.get_jobs()]

    def remove_job(self, name: str) -> None:
        if any(job.id == name for job in self._scheduler.get_jobs()):
            self._scheduler.remove_job(name)


scheduler = JobScheduler()


# ---- 模块级便捷接口（spec 01 §5.5）：委托全局单例 ----


def register_job(
    name: str,
    func: JobFunc,
    trigger: dict | None = None,
    interval_sec: int | None = None,
    cron: dict | None = None,
    sharding: bool = False,
    max_concurrency: int = 8,
    retry: int = 3,
    priority: str = "core",
    **job_kwargs: Any,
) -> None:
    """幂等注册定时任务（委托全局 scheduler 单例）。"""
    scheduler.register_job(
        name,
        func,
        trigger=trigger,
        interval_sec=interval_sec,
        cron=cron,
        sharding=sharding,
        max_concurrency=max_concurrency,
        retry=retry,
        priority=priority,
        **job_kwargs,
    )


def remove_job(name: str) -> None:
    """移除任务（委托全局 scheduler 单例）。"""
    scheduler.remove_job(name)


def start() -> None:
    """启动调度器（不在模块导入时启动）。"""
    scheduler.start()


def shutdown(wait: bool = True) -> None:
    """关闭调度器。"""
    scheduler.shutdown(wait=wait)
