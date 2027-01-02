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


async def test_alert_settings_mute_and_stats_service(tenants) -> None:  # type: ignore[no-untyped-def]
    from datetime import UTC, datetime, timedelta

    from app.service.alert_svc import (
        alert_stats,
        fire_alert,
        get_alert_settings,
        list_alerts,
        mute_alerts,
        resolve_alerts,
        save_alert_settings,
        unmute_alerts,
    )

    cfg = await get_alert_settings()
    assert cfg["muted"] is False
    assert cfg["thresholds"]["queue_backlog_threshold"] == 100
    assert cfg["channels"] == {
        "wecom_enabled": True,
        "feishu_enabled": True,
        "webhook_enabled": True,
    }

    # 保存阈值覆盖与渠道开关（只更新传入项）
    saved = await save_alert_settings(
        thresholds={"queue_backlog_threshold": 50, "satisfaction_min_rate": 0.8},
        channels={"webhook_enabled": False},
        actor_id=7,
    )
    assert saved["thresholds"]["queue_backlog_threshold"] == 50
    assert saved["thresholds"]["satisfaction_min_rate"] == 0.8
    assert saved["thresholds"]["guardrail_block_rate"] == 0.2
    assert saved["channels"] == {
        "wecom_enabled": True,
        "feishu_enabled": True,
        "webhook_enabled": False,
    }
    assert saved["updated_by"] == 7
    # 再保存只改渠道，不清空已有阈值
    saved2 = await save_alert_settings(channels={"wecom_enabled": False}, actor_id=7)
    assert saved2["thresholds"]["queue_backlog_threshold"] == 50
    assert saved2["channels"] == {
        "wecom_enabled": False,
        "feishu_enabled": True,
        "webhook_enabled": False,
    }
    for bad in (
        {"thresholds": {"satisfaction_min_rate": 1.5}},
        {"thresholds": {"unknown_key": 1}},
        {"channels": {"sms_enabled": True}},
    ):
        try:
            await save_alert_settings(**bad)  # type: ignore[arg-type]
            raise AssertionError("应校验失败")
        except ValueError:
            pass

    # 静默窗口：设置/解除与过期校验
    until = datetime.now(UTC) + timedelta(hours=1)
    muted = await mute_alerts(until=until, reason="计划维护", actor_id=7)
    assert muted["muted"] is True and muted["mute_reason"] == "计划维护"
    try:
        await mute_alerts(until=datetime.now(UTC) - timedelta(minutes=1))
        raise AssertionError("过期时间应校验失败")
    except ValueError:
        pass
    unmuted = await unmute_alerts(actor_id=7)
    assert unmuted["muted"] is False and unmuted["mute_until"] is None

    # 列表分页/类型筛选 + 趋势统计
    a1 = await fire_alert(alert_type="queue_backlog", level="警告", title="积压", detail="1")
    a2 = await fire_alert(alert_type="sync_lag", level="警告", title="延迟", detail="2")
    await fire_alert(alert_type="queue_backlog", level="警告", title="积压", detail="3")
    await resolve_alerts(alert_type="sync_lag", tenant_id=0)
    paged = await list_alerts(tenant_id=tenants["t1"].id, limit=1, offset=1)
    assert len(paged["items"]) == 1 and paged["offset"] == 1 and paged["total"] == 2
    typed = await list_alerts(tenant_id=tenants["t1"].id, alert_type="sync_lag")
    assert [i["alert_type"] for i in typed["items"]] == ["sync_lag"]
    stats = await alert_stats(tenant_id=tenants["t1"].id, days=7)
    assert len(stats["daily"]) == 7
    assert stats["totals"]["fired"] == 2
    assert stats["totals"]["resolved"] == 1
    by_type = {b["alert_type"]: b for b in stats["by_type"]}
    assert by_type["queue_backlog"]["open"] == 1 and by_type["sync_lag"]["resolved"] == 1
    assert a1["id"] != a2["id"]


async def test_alert_mute_skips_push_but_persists(
    monkeypatch: pytest.MonkeyPatch, tenants  # type: ignore[no-untyped-def]
) -> None:
    from datetime import UTC, datetime, timedelta

    from app.monitoring import alerts
    from app.service.alert_svc import get_alert_settings, list_alerts, mute_alerts, unmute_alerts

    posts: list[dict] = []

    class _FakeResp:
        def raise_for_status(self) -> None:
            return None

    class _FakeClient:
        def __init__(self, *a, **kw) -> None:  # type: ignore[no-untyped-def]
            pass

        async def __aenter__(self):  # type: ignore[no-untyped-def]
            return self

        async def __aexit__(self, *a):  # type: ignore[no-untyped-def]
            return False

        async def post(self, url, json=None):  # type: ignore[no-untyped-def]
            posts.append({"url": url, "json": json})
            return _FakeResp()

    monkeypatch.setattr(alerts.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(alerts.settings, "wecom_webhook_url", "https://wecom.example/hook")
    monkeypatch.setattr(alerts.settings, "alert_webhook_url", "https://hook.example/alert")
    monkeypatch.setattr(alerts.settings, "wecom_mention_mobiles", "13800000000,13900000000")

    await mute_alerts(
        until=datetime.now(UTC) + timedelta(hours=1), reason="演练", actor_id=1
    )
    assert (await get_alert_settings())["muted"] is True
    delivered = await alerts.emit_alert(
        "警告", "静默测试告警", "详情", dedup_key="mute_test", alert_type="mute_test"
    )
    assert delivered is False and posts == []
    listed = await list_alerts(tenant_id=tenants["t1"].id, alert_type="mute_test")
    assert listed["total"] == 1  # 静默期内仍落库计数

    await unmute_alerts(actor_id=1)
    delivered2 = await alerts.emit_alert(
        "警告", "恢复推送测试", "详情", dedup_key="mute_test", alert_type="mute_test"
    )
    assert delivered2 is True
    # 企微配置 @手机号 → text 消息携带 mentioned_mobile_list；通用 Webhook 同时下发
    wecom_posts = [p for p in posts if p["url"] == "https://wecom.example/hook"]
    generic_posts = [p for p in posts if p["url"] == "https://hook.example/alert"]
    assert len(wecom_posts) == 1 and len(generic_posts) == 1
    wecom = wecom_posts[0]["json"]
    assert wecom["msgtype"] == "text"
    assert wecom["text"]["mentioned_mobile_list"] == ["13800000000", "13900000000"]
    assert generic_posts[0]["json"]["title"] == "恢复推送测试"

    # 渠道开关：关闭企微后只走通用 Webhook
    from app.service.alert_svc import save_alert_settings

    await save_alert_settings(channels={"wecom_enabled": False}, actor_id=1)
    posts.clear()
    delivered3 = await alerts.emit_alert(
        "警告", "仅通用 Webhook", "详情", dedup_key="webhook_only", alert_type="webhook_only"
    )
    assert delivered3 is True
    assert [p["url"] for p in posts] == ["https://hook.example/alert"]


async def test_feishu_alert_channel_payload_sign_and_toggle(
    monkeypatch: pytest.MonkeyPatch, tenants  # type: ignore[no-untyped-def]
) -> None:
    import base64
    import hashlib
    import hmac

    from app.monitoring import alerts
    from app.service.alert_svc import save_alert_settings

    posts: list[dict] = []

    class _FakeResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"code": 0, "msg": "success"}

    class _FakeClient:
        def __init__(self, *a, **kw) -> None:  # type: ignore[no-untyped-def]
            pass

        async def __aenter__(self):  # type: ignore[no-untyped-def]
            return self

        async def __aexit__(self, *a):  # type: ignore[no-untyped-def]
            return False

        async def post(self, url, json=None):  # type: ignore[no-untyped-def]
            posts.append({"url": url, "json": json})
            return _FakeResp()

    monkeypatch.setattr(alerts.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(alerts.settings, "wecom_webhook_url", "")
    monkeypatch.setattr(alerts.settings, "alert_webhook_url", "")
    monkeypatch.setattr(alerts.settings, "feishu_webhook_url", "https://open.feishu.cn/open-apis/bot/v2/hook/test")
    monkeypatch.setattr(alerts.settings, "feishu_webhook_secret", "s3cret")

    delivered = await alerts.emit_alert(
        "严重", "飞书告警测试", "数据库连接失败", dedup_key="feishu_test", alert_type="feishu_test"
    )
    assert delivered is True and len(posts) == 1
    payload = posts[0]["json"]
    assert payload["msg_type"] == "text"
    assert "飞书告警测试" in payload["content"]["text"]
    assert payload["timestamp"] and payload["sign"]
    expected = base64.b64encode(
        hmac.new(
            f"{payload['timestamp']}\ns3cret".encode(), digestmod=hashlib.sha256
        ).digest()
    ).decode()
    assert payload["sign"] == expected

    # 渠道开关关闭后不再推送飞书
    await save_alert_settings(channels={"feishu_enabled": False}, actor_id=1)
    posts.clear()
    delivered2 = await alerts.emit_alert(
        "警告", "飞书关闭测试", "详情", dedup_key="feishu_test2", alert_type="feishu_test2"
    )
    assert delivered2 is False and posts == []


async def test_admin_alert_settings_mute_stats_endpoints(client) -> None:  # type: ignore[no-untyped-def]
    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.audit import AuditLog
    from sqlalchemy import select

    got = await client.get("/api/v1/admin/alerts/settings")
    assert got.status_code == 200
    assert got.json()["thresholds"]["queue_backlog_threshold"] == 100

    put = await client.put(
        "/api/v1/admin/alerts/settings",
        json={"thresholds": {"queue_backlog_threshold": 66}, "channels": {"wecom_enabled": False}},
    )
    assert put.status_code == 200
    assert put.json()["thresholds"]["queue_backlog_threshold"] == 66
    assert put.json()["channels"]["wecom_enabled"] is False
    bad = await client.put(
        "/api/v1/admin/alerts/settings", json={"thresholds": {"satisfaction_min_rate": 9}}
    )
    assert bad.status_code in (400, 422)
    empty = await client.put("/api/v1/admin/alerts/settings", json={})
    assert empty.status_code == 400

    muted = await client.post(
        "/api/v1/admin/alerts/mute", json={"minutes": 30, "reason": "发布演练"}
    )
    assert muted.status_code == 200 and muted.json()["muted"] is True
    unmuted = await client.delete("/api/v1/admin/alerts/mute")
    assert unmuted.status_code == 200 and unmuted.json()["muted"] is False

    stats = await client.get("/api/v1/admin/alerts/stats", params={"days": 7})
    assert stats.status_code == 200 and len(stats.json()["daily"]) == 7

    stores = await client.get("/api/v1/admin/stores")
    assert stores.status_code == 200 and "items" in stores.json()

    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            actions = (
                await session.execute(
                    select(AuditLog.action).where(
                        AuditLog.action.in_(
                            ("alert.settings_update", "alert.mute", "alert.unmute")
                        )
                    )
                )
            ).scalars().all()
    assert {"alert.settings_update", "alert.mute", "alert.unmute"} <= set(actions)
