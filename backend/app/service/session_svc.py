"""会话与消息服务（spec 01 §2.3 session_svc；spec 04 §3 回调主流程落库）。"""

from __future__ import annotations

import hashlib
import time
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import mask_phone
from app.core.logging import get_logger
from app.core.redis import get_redis
from app.core.tenant import TenantContext
from app.db.session import AsyncSessionFactory
from app.models.message import AgentReply, Message, Session
from app.models.tenant import Customer

logger = get_logger("app.service.session")

IDEM_TTL_SEC = 72 * 3600


def customer_hash(tenant_id: int, channel: str, platform_customer_id: str, salt: str) -> str:
    """顾客标识哈希化：sha256(tenant_id:channel:platform_customer_id:salt)。"""
    raw = f"{tenant_id}:{channel}:{platform_customer_id}:{salt}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def check_idempotent(idem_key: str, handler: str, payload_hash: str | None = None) -> bool:
    """双层幂等：Redis SETNX 快速层 + DB 唯一索引（DB 为权威）。True=首次（可处理）。

    评审 P1：Redis SETNX 失败不直接判重——Redis 过期/淘汰后平台重投会被误吞（消息丢失），
    此时回查 DB 唯一索引：DB 无记录则放行并补写。
    """
    from app.models.audit import IdempotencyKey

    redis = get_redis()
    rkey = f"ra:idem:0:{idem_key}"
    got = await redis.set(rkey, "1", ex=IDEM_TTL_SEC, nx=True)
    if not got:
        # Redis 层判重；DB 权威层兜底（Redis 键可能已过期而 DB 未有记录）
        async with AsyncSessionFactory() as session:
            exists = await session.scalar(
                select(IdempotencyKey.id).where(IdempotencyKey.idem_key == idem_key)
            )
        if exists:
            return False  # DB 已有记录：真重复
        # Redis 残留（如上一次处理失败）：放行并补写 DB
        await redis.delete(rkey)

    async with AsyncSessionFactory() as session:
        stmt = (
            pg_insert(IdempotencyKey)
            .values(
                idem_key=idem_key,
                handler=handler,
                payload_hash=payload_hash,
                status="done",
                created_at=datetime.now(timezone.utc),
            )
            .on_conflict_do_nothing()
        )
        result = await session.execute(stmt)
        await session.commit()
        return result.rowcount > 0


async def get_or_create_session(
    tenant_id: int, store_id: int, channel: str, customer_hash_value: str, nickname: str | None = None
) -> Session:
    async with AsyncSessionFactory() as session:
        # 顾客（评审 P1：软删顾客重新进线时恢复——deleted_at 清空，不新建重复档案）
        cust_stmt = (
            pg_insert(Customer)
            .values(
                tenant_id=tenant_id,
                store_id=store_id,
                customer_hash=customer_hash_value,
                nickname=nickname,
            )
            .on_conflict_do_update(
                constraint="customers_tenant_store_hash_key",
                set_={**( {"nickname": nickname} if nickname else {} ), "deleted_at": None},
            )
            .returning(Customer.id)
        )
        cust_id = (await session.execute(cust_stmt)).scalar_one()

        sess = await session.execute(
            select(Session).where(
                Session.tenant_id == tenant_id,
                Session.store_id == store_id,
                Session.customer_id == cust_id,
                Session.status == "open",
            )
        )
        session_row = sess.scalar_one_or_none()
        if session_row is None:
            session_row = Session(
                tenant_id=tenant_id,
                store_id=store_id,
                customer_id=cust_id,
                channel=channel,
                status="open",
                started_at=datetime.now(timezone.utc),
            )
            session.add(session_row)
            await session.flush()
        await session.commit()
        await session.refresh(session_row)
        return session_row


async def save_inbound_message(
    *,
    tenant_id: int,
    store_id: int,
    session_id: int | None,
    customer_id: int | None,
    platform: str,
    platform_message_id: str,
    content_type: str,
    content: str | None,
    payload: dict | None = None,
) -> Message | None:
    """写消息表；唯一键冲突=重复消息，返回 None。"""
    async with AsyncSessionFactory() as session:
        stmt = (
            pg_insert(Message)
            .values(
                tenant_id=tenant_id,
                store_id=store_id,
                session_id=session_id,
                customer_id=customer_id,
                platform=platform,
                platform_message_id=platform_message_id,
                direction="in",
                sender_type="customer",
                content_type=content_type,
                content=content,
                payload=payload or {},
            )
            .on_conflict_do_nothing(index_elements=["platform", "platform_message_id"])
            .returning(Message)
        )
        result = await session.execute(stmt)
        row = result.scalar_one_or_none()
        await session.commit()
        return row


async def save_agent_reply(
    *,
    tenant_id: int,
    store_id: int,
    message_id: int,
    draft_text: str,
    final_text: str,
    guardrail_rules: list[str],
    guardrail_hit: str,
    needs_handoff: bool,
    handoff_reason: str | None,
    tokens_used: int,
) -> AgentReply:
    async with AsyncSessionFactory() as session:
        reply = AgentReply(
            tenant_id=tenant_id,
            store_id=store_id,
            message_id=message_id,
            draft_text=draft_text,
            final_text=final_text,
            guardrail_hit=guardrail_hit,
            guardrail_rules=guardrail_rules,
            needs_handoff=needs_handoff,
            handoff_reason=handoff_reason,
            tokens_used=tokens_used,
        )
        session.add(reply)
        await session.commit()
        await session.refresh(reply)
        return reply


async def save_outbound_message(
    *,
    tenant_id: int,
    store_id: int,
    session_id: int | None,
    platform: str,
    platform_message_id: str,
    content: str,
) -> None:
    async with AsyncSessionFactory() as session:
        session.add(
            Message(
                tenant_id=tenant_id,
                store_id=store_id,
                session_id=session_id,
                platform=platform,
                platform_message_id=platform_message_id,
                direction="out",
                sender_type="agent",
                content_type="text",
                content=content,
            )
        )
        await session.commit()


def mask_customer_phone(phone: str) -> str:
    return mask_phone(phone)
