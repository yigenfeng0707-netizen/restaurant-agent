"""审计服务：链式哈希、只增不改、180 天保留（spec 05 §5）。

E1-04 修复：
- 独立会话写入会真正提交；传入 session 时与业务同事务；
- 事务级 advisory lock 串行化 prev_hash 链，避免并发断链；
- created_at 参与哈希，`verify_chain` 可全链重算；
- detail 白名单集中管理，不写入手机号/密钥等敏感值。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.models.audit import AuditLog

logger = get_logger("app.service.audit")

# 全局审计链写锁键（事务级 advisory lock）
AUDIT_CHAIN_LOCK_ID = 728194001

# detail 白名单键（spec 05 §5.2）：未列入的键拒绝写入
DETAIL_ALLOWED_KEYS = frozenset(
    {
        "reason", "field", "before", "after", "order_no", "invoice_no", "scope",
        "diff", "rule_code", "action", "plan", "quota_delta", "result", "ip",
        "operator", "target_store", "template", "version",
        "privacy_policy", "phone_collection", "request_type", "customer_id",
        "filter_action", "levels", "quota_delta_tokens", "tokens_k", "quantity",
        "rollback_to", "stores", "target_tenant", "role", "purpose",
    }
)


def _canonical_detail(detail: dict | None) -> dict:
    return {k: v for k, v in (detail or {}).items() if k in DETAIL_ALLOWED_KEYS}


def _normalize_detail(detail: dict) -> dict:
    """使入库后的 JSONB 与哈希计算时的 canonical 值完全一致。"""
    return json.loads(json.dumps(detail, sort_keys=True, ensure_ascii=False, default=str))


def _iso_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _compute_hash(
    *,
    prev_hash: str,
    action: str,
    resource: str,
    actor_id: int | None,
    actor_type: str,
    tenant_id: int | None,
    resource_id: int | None,
    detail: dict,
    ip: str | None,
    created_at: datetime,
) -> str:
    current = {
        "action": action,
        "resource": resource,
        "actor_id": actor_id,
        "actor_type": actor_type,
        "tenant_id": tenant_id,
        "resource_id": resource_id,
        "detail": detail,
        "ip": ip,
        "created_at": _iso_utc(created_at),
    }
    link = (prev_hash or "") + json.dumps(
        current, sort_keys=True, ensure_ascii=False, default=str
    )
    return hashlib.sha256(link.encode("utf-8")).hexdigest()


async def write_audit(
    *,
    action: str,
    resource: str,
    actor_id: int | None = None,
    actor_type: str = "system",
    tenant_id: int | None = None,
    resource_id: int | None = None,
    detail: dict | None = None,
    ip: str | None = None,
    session: AsyncSession | None = None,
) -> int:
    """写审计（同事务或独立提交；链式哈希防篡改）。返回审计 ID。"""
    safe_detail = _normalize_detail(_canonical_detail(detail))
    created_at = datetime.now(UTC)
    own = session is None

    async def _write(db: AsyncSession) -> int:
        # 串行化链尾读取与写入，防止并发写入共享同一 prev_hash。
        await db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": AUDIT_CHAIN_LOCK_ID})
        prev = await db.execute(
            select(AuditLog.prev_hash)
            .order_by(AuditLog.id.desc(), AuditLog.created_at.desc())
            .limit(1)
        )
        prev_row = prev.first()
        prev_stored_hash = prev_row[0] if prev_row else ""
        row_hash = _compute_hash(
            prev_hash=prev_stored_hash or "",
            action=action,
            resource=resource,
            actor_id=actor_id,
            actor_type=actor_type,
            tenant_id=tenant_id,
            resource_id=resource_id,
            detail=safe_detail,
            ip=ip,
            created_at=created_at,
        )
        log = AuditLog(
            tenant_id=tenant_id,
            actor_id=actor_id,
            actor_type=actor_type,
            action=action,
            resource=resource,
            resource_id=resource_id,
            detail=safe_detail,
            prev_hash=row_hash,
            ip=ip,
            created_at=created_at,
        )
        db.add(log)
        await db.flush()
        return int(log.id)

    if own:
        async with AsyncSessionFactory() as db:
            try:
                audit_id = await _write(db)
                await db.commit()
            except Exception:
                await db.rollback()
                raise
            return audit_id
    return await _write(session)


async def verify_chain(session: AsyncSession | None = None) -> bool:
    """全链重算校验：每行 hash 必须等于 prev_hash + canonical row。断链返回 False。"""
    if session is None:
        async with AsyncSessionFactory() as db:
            return await verify_chain(db)
    rows = (
        await session.execute(
            select(
                AuditLog.id,
                AuditLog.prev_hash,
                AuditLog.action,
                AuditLog.resource,
                AuditLog.actor_id,
                AuditLog.actor_type,
                AuditLog.tenant_id,
                AuditLog.resource_id,
                AuditLog.detail,
                AuditLog.ip,
                AuditLog.created_at,
            ).order_by(AuditLog.id.asc(), AuditLog.created_at.asc())
        )
    ).all()
    previous = ""
    for row in rows:
        expected = _compute_hash(
            prev_hash=previous,
            action=row.action,
            resource=row.resource,
            actor_id=row.actor_id,
            actor_type=row.actor_type,
            tenant_id=row.tenant_id,
            resource_id=row.resource_id,
            detail=row.detail or {},
            ip=str(row.ip) if row.ip is not None else None,
            created_at=row.created_at,
        )
        if row.prev_hash != expected:
            logger.error("审计链断链", audit_id=row.id, expected=expected, actual=row.prev_hash)
            return False
        previous = row.prev_hash or ""
    return True
