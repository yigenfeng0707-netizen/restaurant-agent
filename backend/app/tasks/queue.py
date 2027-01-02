"""会话队列消费循环（spec 01 §5.1）。

- 约定：stream key = `stream:session:msg`，消费组 = `group:session-orch`，死信流 = `stream:session:dead`；
- `enqueue_session_message(redis, msg)` 快速入队（字段级与 spec 01 §5.1 一致）；
- `consume_session_queue(...)` 消费组循环：每消息调注入的 handler（默认仅记日志 + ACK），
  失败按 2^attempt 退避重投（XADD 加 delay_until 字段，上限 60 秒），
  超过 5 次移死信流并 alerter.send 告警。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.logging import get_logger
from app.core.redis import get_redis
from app.monitoring.alerts import emit_alert

logger = get_logger("app.tasks.queue")

STREAM_KEY = "stream:session:msg"
GROUP = "group:session-orch"
DEAD_STREAM_KEY = "stream:session:dead"
MAX_ATTEMPT = 5
BLOCK_MS = 5000
MAX_BATCH = 8
MAX_STREAM_LEN = 100_000

Handler = Callable[[dict[str, Any]], Awaitable[Any]]
"""消息处理器：传入字段字典；抛异常即视为消费失败。"""

_default_handler: Handler | None = None


def set_handler(handler: Handler | None) -> None:
    """注入默认消息处理器（供应用层装配；consume_session_queue 参数优先级更高）。"""
    global _default_handler
    _default_handler = handler


def _flatten(msg: dict[str, Any]) -> dict[str, str]:
    """嵌套字典（customer/content）JSON 序列化，标量转字符串（Redis Stream 字段为字符串）。"""
    fields: dict[str, str] = {}
    for key, value in msg.items():
        if isinstance(value, (dict, list)) or value is None:
            fields[key] = json.dumps(value, ensure_ascii=False, default=str)
        else:
            fields[key] = str(value)
    return fields


def _revive(raw_fields: dict[str, str]) -> dict[str, Any]:
    """消费侧反序列化：与 _flatten 对称，customer/content 等嵌套字段还原为 dict。

    评审 E2E 发现：原实现把所有字段 str() 化，handler 收到的 content 是 JSON 字符串，
    orchestrator 对其调 .get 直接 AttributeError（消费失败无限重投）。
    """
    fields: dict[str, Any] = {}
    for key, value in raw_fields.items():
        if isinstance(value, str) and value[:1] in ("{", "["):
            try:
                fields[key] = json.loads(value)
                continue
            except ValueError:
                pass
        fields[key] = value
    return fields


async def enqueue_session_message(redis: Any, msg: dict[str, Any]) -> str:
    """会话消息快速入队（XADD）。

    msg 字段与 spec 01 §5.1 一致：msg_id/trace_id/tenant_id/store_id/channel/event_type/
    customer{customer_hash}/content{text}/platform_msg_id/received_at/attempt/priority。
    返回 stream entry id。
    """
    entry_id = await redis.xadd(STREAM_KEY, _flatten(msg), maxlen=MAX_STREAM_LEN, approximate=True)
    logger.debug("会话消息入队", stream=STREAM_KEY, entry_id=entry_id, msg_id=msg.get("msg_id"))
    return entry_id


async def _ensure_group(redis: Any) -> None:
    """创建消费组（已存在则忽略）。"""
    try:
        await redis.xgroup_create(STREAM_KEY, GROUP, id="0", mkstream=True)
        logger.info("创建消费组", stream=STREAM_KEY, group=GROUP)
    except Exception as exc:  # BUSYGROUP 等已存在情形
        if "BUSYGROUP" not in str(exc).upper():
            raise


def _due(fields: dict[str, str]) -> float:
    """未到投递时间（delay_until）返回剩余秒数，否则返回 0。"""
    raw = fields.get("delay_until")
    if not raw:
        return 0.0
    try:
        remaining = float(raw) - time.time()
    except (TypeError, ValueError):
        return 0.0
    return max(remaining, 0.0)


async def _dead(redis: Any, fields: dict[str, str], entry_id: str, error: str) -> None:
    """超过最大重试次数：移死信流 + 告警。"""
    dead_fields = {**fields, "dead_reason": error, "dead_at": str(time.time())}
    await redis.xadd(DEAD_STREAM_KEY, dead_fields, maxlen=MAX_STREAM_LEN, approximate=True)
    await redis.xack(STREAM_KEY, GROUP, entry_id)
    await emit_alert(
        "严重",
        "会话消息进入死信流",
        f"msg_id={fields.get('msg_id')} attempt={fields.get('attempt')} error={error}",
        dedup_key=f"dead:{fields.get('msg_id')}",
        source="queue",
        alert_type="queue_dead_letter",
    )
    logger.error("消息移入死信流", stream=DEAD_STREAM_KEY, msg_id=fields.get("msg_id"), error=error)


async def _requeue(redis: Any, fields: dict[str, str], entry_id: str, attempt: int, error: str) -> None:
    """按 2^attempt 退避重投（XADD 加 delay_until 字段，上限 60 秒）。"""
    delay = min(2**attempt, 60)
    new_fields = dict(fields)
    new_fields["attempt"] = str(attempt)
    new_fields["delay_until"] = str(time.time() + delay)
    await redis.xadd(STREAM_KEY, new_fields, maxlen=MAX_STREAM_LEN, approximate=True)
    await redis.xack(STREAM_KEY, GROUP, entry_id)
    logger.warning(
        "消费失败，退避重投", msg_id=fields.get("msg_id"), attempt=attempt, delay_sec=delay, error=error
    )


async def consume_session_queue(
    group: str = GROUP,
    consumer: str | None = None,
    handler: Handler | None = None,
) -> None:
    """会话队列消费循环：持续运行直至被取消（asyncio.CancelledError）。

    group 默认取常量 GROUP（评审 P1：与 _ensure_group 保持一致，否则 NOGROUP 死循环）。
    """
    redis = get_redis()
    await _ensure_group(redis)
    consumer_name = consumer or f"worker-{id(redis) % 100000}"
    active_handler = handler or _default_handler
    logger.info("开始消费会话队列", stream=STREAM_KEY, group=group, consumer=consumer_name)

    while True:
        try:
            entries = await redis.xreadgroup(
                groupname=group,
                consumername=consumer_name,
                streams={STREAM_KEY: ">"},
                count=MAX_BATCH,
                block=BLOCK_MS,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 瞬时故障：退避后继续
            logger.error("XREADGROUP 异常", error=str(exc))
            await asyncio.sleep(1)
            continue

        if not entries:
            continue

        for _stream, messages in entries:
            for entry_id, raw_fields in messages:
                fields = _revive(raw_fields)
                remaining = _due(fields)
                if remaining > 0:
                    # 未到投递时间：原地等待到期后处理（持有未 ACK 状态，崩溃后经 PEL 兜底）
                    await asyncio.sleep(min(remaining, 60))
                await _process(redis, entry_id, fields, active_handler)


async def _process(redis: Any, entry_id: str, fields: dict[str, str], handler: Handler | None) -> None:
    """处理单条消息：成功 ACK；失败重投或移死信。"""
    msg_id = fields.get("msg_id", entry_id)
    try:
        if handler is None:
            logger.info(
                "消费消息（无 handler，直接 ACK）",
                msg_id=msg_id,
                tenant_id=fields.get("tenant_id"),
                store_id=fields.get("store_id"),
            )
        else:
            await handler(fields)
        await redis.xack(STREAM_KEY, GROUP, entry_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # 消费失败：重投或死信
        attempt = int(fields.get("attempt", "1") or "1") + 1
        error = f"{type(exc).__name__}: {exc}"
        if attempt > MAX_ATTEMPT:
            await _dead(redis, fields, entry_id, error)
        else:
            await _requeue(redis, fields, entry_id, attempt, error)
