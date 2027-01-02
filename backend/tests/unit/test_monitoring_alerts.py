"""监控告警闭环（阶段 4 增强）：告警落库/确认/恢复/业务指标检查 + 管理后台接口。"""

from __future__ import annotations

import pytest
from app.monitoring.alerts import metrics


async def test_alert_service_fire_ack_resolve_flow(tenants) -> None:  # type: ignore[no-untyped-def]
    from app.service.alert_svc import (
        ack_alert,
        active_alert_types,
        fire_alert,
        list_alerts,
        resolve_alerts,
    )

    t1, t2 = tenants["t1"].id, tenants["t2"].id

    first = await fire_alert(
        alert_type="http_error_rate",
        level="严重",
        title="核心接口错误率告警",
        detail="错误率 2%",
        source="metrics",
        dedup_key="http_error_rate",
    )
    assert first["status"] == "open" and first["count"] == 1 and first["level"] == "critical"
    again = await fire_alert(
        alert_type="http_error_rate",
        level="严重",
        title="核心接口错误率告警",
        detail="错误率 3%",
        source="metrics",
        dedup_key="http_error_rate",
    )
    assert again["id"] == first["id"] and again["count"] == 2 and again["detail"] == "错误率 3%"
    assert "http_error_rate" in await active_alert_types(tenant_id=0)

    # 跨租户业务告警不可确认；平台级告警(tenant_id=0)允许租户确认
    t2_alert = await fire_alert(
        alert_type="quota_over",
        level="警告",
        title="配额超限",
        detail="租户 B",
        tenant_id=t2,
        store_id=tenants["s2"].id,
    )
    assert await ack_alert(t2_alert["id"], actor_id=99, tenant_id=t1) is None
    acked = await ack_alert(first["id"], actor_id=7, tenant_id=t1)
    assert acked and acked["status"] == "ack" and acked["acked_by"] == 7

    # 确认后再次触发 → 重新打开
    reopened = await fire_alert(
        alert_type="http_error_rate",
        level="严重",
        title="核心接口错误率告警",
        detail="错误率 4%",
        source="metrics",
    )
    assert (
        reopened["id"] == first["id"]
        and reopened["status"] == "open"
        and reopened["count"] == 3
    )

    # 列表：平台告警对租户可见，租户 B 的业务告警对租户 A 不可见；状态筛选/计数正确
    listed = await list_alerts(tenant_id=t1)
    assert listed["counts"]["open"] == 1 and listed["total"] == 1
    assert listed["items"][0]["alert_type"] == "http_error_rate"
    assert (await list_alerts(tenant_id=t1, status="resolved"))["items"] == []

    # 恢复
    resolved = await resolve_alerts(alert_type="http_error_rate", tenant_id=0)
    assert len(resolved) == 1
    assert resolved[0]["status"] == "resolved" and resolved[0]["resolved_at"]
    assert "http_error_rate" not in await active_alert_types(tenant_id=0)


async def test_evaluate_and_alert_closed_loop_fire_and_recover(
    monkeypatch: pytest.MonkeyPatch, tenants  # type: ignore[no-untyped-def]
) -> None:
    from app.monitoring import alerts
    from app.service.alert_svc import list_alerts

    sent: list[tuple[str, str, str | None]] = []
    resolved_calls: list[tuple[str, str]] = []

    async def _fake_send(level, title, detail, dedup_key=None):  # type: ignore[no-untyped-def]
        sent.append((level, title, dedup_key))
        return True

    async def _fake_resolve(dedup_key, title):  # type: ignore[no-untyped-def]
        resolved_calls.append((dedup_key, title))

    async def _none():  # type: ignore[no-untyped-def]
        return None

    # 固定进程内指标：仅 HTTP 错误率触发；业务检查固定为空，避免受库内数据影响
    metrics.http_errors_5min.samples.clear()
    metrics.msg_latency_10min.samples.clear()
    metrics.task_failures.clear()
    metrics.sync_lag_sec.clear()
    monkeypatch.setattr(metrics, "check_http_error_rate", lambda: True)
    monkeypatch.setattr(metrics, "check_msg_p95", lambda: False)
    monkeypatch.setattr(metrics, "check_task_failures", lambda: [])
    monkeypatch.setattr(metrics, "check_sync_lag", lambda: [])
    monkeypatch.setattr(alerts, "_check_assistant_satisfaction", _none)
    monkeypatch.setattr(alerts, "_check_guardrail_block_rate", _none)
    monkeypatch.setattr(alerts, "_check_queue_backlog", _none)
    monkeypatch.setattr(alerts.alerter, "send", _fake_send)
    monkeypatch.setattr(alerts.alerter, "resolve", _fake_resolve)

    first = await alerts.evaluate_and_alert()
    assert first["fired"] == ["http_error_rate"] and first["resolved"] == []
    assert sent and sent[0][0] == "严重" and sent[0][2] == "http_error_rate"
    listed = await list_alerts(tenant_id=tenants["t1"].id, status="open")
    assert len(listed["items"]) == 1
    assert listed["items"][0]["alert_type"] == "http_error_rate"
    assert listed["items"][0]["source"] == "metrics"

    # 指标恢复 → 自动置 resolved + 推送恢复通知
    monkeypatch.setattr(metrics, "check_http_error_rate", lambda: False)
    second = await alerts.evaluate_and_alert()
    assert second["fired"] == [] and second["resolved"] == ["http_error_rate"]
    assert resolved_calls and resolved_calls[0][0] == "http_error_rate"
    assert "已恢复" in resolved_calls[0][1]
    resolved_list = await list_alerts(tenant_id=tenants["t1"].id, status="resolved")
    assert resolved_list["counts"]["resolved"] == 1


async def test_business_checks_satisfaction_guardrail_backlog(
    monkeypatch: pytest.MonkeyPatch,
    db_session,  # type: ignore[no-untyped-def]
    tenants,  # type: ignore[no-untyped-def]
    redis_mock,  # type: ignore[no-untyped-def]
) -> None:
    from app.core.redis import get_redis
    from app.db.tenant import without_tenant_filter
    from app.models.ai import AgentFeedback
    from app.models.message import AgentReply, Message
    from app.monitoring import alerts

    t1, s1 = tenants["t1"].id, tenants["s1"].id

    # 满意度：样本不足不告警
    with without_tenant_filter():
        db_session.add(
            AgentFeedback(
                tenant_id=t1, store_id=s1, rating=-1, skill="brief_query", intent="ops_query"
            )
        )
        await db_session.commit()
    assert await alerts._check_assistant_satisfaction() is None

    # 补足 5 条样本且满意度 1/5=20% < 70% → 告警
    with without_tenant_filter():
        db_session.add_all(
            [
                AgentFeedback(
                    tenant_id=t1, store_id=s1, rating=-1, skill="brief_query", intent="ops_query"
                )
                for _ in range(3)
            ]
            + [
                AgentFeedback(
                    tenant_id=t1, store_id=s1, rating=1, skill="brief_query", intent="ops_query"
                )
            ]
        )
        await db_session.commit()
    sat = await alerts._check_assistant_satisfaction()
    assert sat is not None and sat["alert_type"] == "assistant_satisfaction"
    assert "20%" in sat["detail"] and sat["source"] == "feedback"

    # 护栏拦截率：20 条回复中 6 条被拦（30% > 20%）→ 告警
    with without_tenant_filter():
        msgs = [
            Message(
                tenant_id=t1,
                store_id=s1,
                platform="web",
                platform_message_id=f"pm-{i}",
                direction="in",
                sender_type="customer",
                content_type="text",
            )
            for i in range(20)
        ]
        db_session.add_all(msgs)
        await db_session.flush()
        for i, m in enumerate(msgs):
            db_session.add(
                AgentReply(
                    tenant_id=t1,
                    store_id=s1,
                    message_id=m.id,
                    guardrail_hit="blocked" if i < 6 else "none",
                )
            )
        await db_session.commit()
    gr = await alerts._check_guardrail_block_rate()
    assert gr is not None and gr["alert_type"] == "guardrail_block_rate"
    assert "30%" in gr["detail"] and gr["source"] == "guardrail"

    # 队列积压：xadd 3 条，阈值临时调到 2 → 告警
    redis = get_redis()
    for i in range(3):
        await redis.xadd("stream:session:msg", {"msg_id": f"m{i}"})
    monkeypatch.setattr(alerts.settings, "alert_queue_backlog_threshold", 2)
    backlog = await alerts._check_queue_backlog()
    assert backlog is not None and backlog["alert_type"] == "queue_backlog"
    assert metrics.queue_backlog == 3
    monkeypatch.setattr(alerts.settings, "alert_queue_backlog_threshold", 100)
    assert await alerts._check_queue_backlog() is None


async def test_admin_alerts_endpoints_and_permissions(
    client,  # type: ignore[no-untyped-def]
    db_session,  # type: ignore[no-untyped-def]
    tenants,  # type: ignore[no-untyped-def]
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.security import create_access_token, hash_password
    from app.db.session import get_db
    from app.db.tenant import without_tenant_filter
    from app.main import app
    from app.models.audit import AuditLog
    from app.models.tenant import User
    from app.service.alert_svc import fire_alert
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import select

    row = await fire_alert(
        alert_type="queue_backlog",
        level="警告",
        title="会话消息队列积压",
        detail="待处理 150 条",
        source="queue",
    )

    listed = await client.get("/api/v1/admin/alerts")
    assert listed.status_code == 200
    body = listed.json()
    assert body["counts"]["open"] == 1
    assert body["items"][0]["alert_type"] == "queue_backlog"
    filtered = await client.get("/api/v1/admin/alerts", params={"status": "resolved"})
    assert filtered.status_code == 200 and filtered.json()["items"] == []

    acked = await client.post(f"/api/v1/admin/alerts/{row['id']}/ack")
    assert acked.status_code == 200 and acked.json()["alert"]["status"] == "ack"
    missing = await client.post("/api/v1/admin/alerts/999999/ack")
    assert missing.status_code == 404

    async def _fake_eval() -> dict[str, list[str]]:
        return {"fired": ["queue_backlog"], "resolved": ["sync_lag"]}

    monkeypatch.setattr("app.monitoring.alerts.evaluate_and_alert", _fake_eval)
    ev = await client.post("/api/v1/admin/alerts/evaluate")
    assert ev.status_code == 200
    assert ev.json() == {"fired": ["queue_backlog"], "resolved": ["sync_lag"]}

    with without_tenant_filter():
        actions = (
            await db_session.execute(
                select(AuditLog.action).where(
                    AuditLog.action.in_(("alert.ack", "alert.evaluate"))
                )
            )
        ).scalars().all()
    assert "alert.ack" in actions and "alert.evaluate" in actions

    # tenant_staff 无 tenant:write → 确认/评估 403
    user = User(
        tenant_id=tenants["t1"].id,
        user_type="admin",
        name="门店店员",
        phone_mac="alertstaff1",
        password_hash=hash_password("passw0rd!"),
        status="active",
        token_version=1,
    )
    db_session.add(user)
    await db_session.commit()
    token = create_access_token(
        str(user.id),
        claims={
            "tenant_id": tenants["t1"].id,
            "role": "tenant_staff",
            "scope": "admin",
            "tv": 1,
        },
    )

    async def _override_db():  # type: ignore[no-untyped-def]
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {token}"},
        ) as c:
            r1 = await c.post(f"/api/v1/admin/alerts/{row['id']}/ack")
            r2 = await c.post("/api/v1/admin/alerts/evaluate")
            assert r1.status_code == 403
            assert r2.status_code == 403
    finally:
        app.dependency_overrides.clear()
