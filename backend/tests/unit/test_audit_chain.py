"""E1-04 审计链用例：独立写入可提交、detail 白名单、全链重算校验、篡改可检出。"""

from __future__ import annotations

import pytest
from app.models.audit import AuditLog
from app.service.audit_svc import verify_chain, write_audit
from sqlalchemy import select, text


@pytest.mark.unit
async def test_write_audit_own_session_commits_and_chains(db_session, tenants):  # type: ignore[no-untyped-def]
    tenant_id = tenants["t1"].id
    first = await write_audit(
        action="data.create",
        resource="store",
        actor_type="system",
        tenant_id=tenant_id,
        resource_id=1,
        detail={"plan": "basic", "phone": "13800000000", "role": "owner"},
    )
    second = await write_audit(
        action="data.update",
        resource="store",
        actor_type="system",
        tenant_id=tenant_id,
        resource_id=1,
        detail={"result": "ok"},
    )
    assert second == first + 1
    rows = (
        await db_session.execute(
            select(AuditLog.id, AuditLog.prev_hash, AuditLog.detail).order_by(AuditLog.id)
        )
    ).all()
    # 独立会话写入已提交（旧实现 close 未 commit，行会丢失）
    assert [row.id for row in rows] == [first, second]
    # detail 白名单：手机号键被丢弃
    assert rows[0].detail == {"plan": "basic", "role": "owner"}
    assert await verify_chain(db_session) is True


@pytest.mark.unit
async def test_verify_chain_detects_tampering(db_session, tenants):  # type: ignore[no-untyped-def]
    for idx in range(3):
        await write_audit(
            action="data.update",
            resource="store",
            actor_type="system",
            tenant_id=tenants["t1"].id,
            resource_id=idx,
            detail={"version": str(idx)},
        )
    assert await verify_chain(db_session) is True

    await db_session.execute(
        text("UPDATE audit_logs SET detail = '{\"version\": \"9\"}'::jsonb WHERE resource_id = 1")
    )
    await db_session.commit()
    assert await verify_chain(db_session) is False
