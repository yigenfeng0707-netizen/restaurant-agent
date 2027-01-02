"""管理后台：助手反馈汇总 + 长期记忆管理（阶段 4）。"""

from __future__ import annotations


async def test_admin_feedback_summary_and_memories(client, db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.db.tenant import without_tenant_filter
    from app.models.audit import AuditLog
    from app.service.feedback_svc import record_feedback
    from app.service.memory_svc import remember
    from sqlalchemy import select

    t1, s1 = tenants["t1"].id, tenants["s1"].id

    # 反馈汇总：整体/技能拆分 + 难例
    await record_feedback(
        tenant_id=t1, store_id=s1, rating=1, skill="brief_query", intent="ops_query",
        user_text="昨天营收", reply_text="8800 元",
    )
    await record_feedback(
        tenant_id=t1, store_id=s1, rating=-1, skill="brief_query", intent="ops_query",
        reason="wrong_data", user_text="差评几条", reply_text="2 条",
    )
    r = await client.get(
        "/api/v1/admin/assistant/feedback/summary", params={"store_id": s1, "days": 7}
    )
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 2 and body["up"] == 1 and body["down"] == 1
    assert body["satisfaction_rate"] == 0.5
    assert body["hard_cases"][0]["text"] == "差评几条"
    assert body["hard_cases"][0]["reason"] == "wrong_data"
    assert any(x["key"] == "brief_query" and x["total"] == 2 for x in body["by_skill"])

    # 长期记忆：按作用域筛选
    m1 = await remember(
        tenant_id=t1, store_id=s1, scope="owner", subject_key="owner:7", content="周末不营业"
    )
    m2 = await remember(
        tenant_id=t1, store_id=s1, scope="customer", subject_key="ch1", content="不吃辣"
    )
    assert m1["stored"] is True and m2["stored"] is True
    listed = await client.get(
        "/api/v1/admin/assistant/memories", params={"store_id": s1, "scope": "owner"}
    )
    assert listed.status_code == 200
    items = listed.json()["items"]
    assert len(items) == 1 and items[0]["content"] == "周末不营业"

    bad_scope = await client.get(
        "/api/v1/admin/assistant/memories", params={"store_id": s1, "scope": "all"}
    )
    assert bad_scope.status_code == 400

    # 删除 → 幂等 404；顾客记忆不受影响；跨门店不可见
    memory_id = items[0]["id"]
    deleted = await client.delete(
        f"/api/v1/admin/assistant/memories/{memory_id}", params={"store_id": s1}
    )
    assert deleted.status_code == 200 and deleted.json()["ok"] is True
    again = await client.delete(
        f"/api/v1/admin/assistant/memories/{memory_id}", params={"store_id": s1}
    )
    assert again.status_code == 404

    cust = await client.get(
        "/api/v1/admin/assistant/memories", params={"store_id": s1, "scope": "customer"}
    )
    assert [x["content"] for x in cust.json()["items"]] == ["不吃辣"]
    other_store = await client.get(
        "/api/v1/admin/assistant/memories",
        params={"store_id": tenants["s2"].id, "scope": "customer"},
    )
    assert other_store.json()["items"] == []

    # 删除写审计
    with without_tenant_filter():
        row = (
            await db_session.execute(
                select(AuditLog).where(AuditLog.action == "assistant.memory_delete")
            )
        ).scalars().first()
    assert row is not None and row.resource_id == memory_id

    # 难例 YAML 导出（待归因草稿可被 yaml.safe_load 解析）
    export = await client.get(
        "/api/v1/admin/assistant/feedback/hard-cases/export",
        params={"store_id": s1, "days": 7},
    )
    assert export.status_code == 200
    payload = export.json()
    assert payload["count"] == 1 and "FEEDBACK-" in payload["yaml"]
    import yaml

    parsed = yaml.safe_load(payload["yaml"])
    assert parsed["cases"][0]["text"] == "差评几条"
    assert parsed["cases"][0]["expected_intent"] == ""

    # 手动新增记忆（source=manual、长期有效）
    created = await client.post(
        "/api/v1/admin/assistant/memories",
        json={
            "store_id": s1,
            "scope": "owner",
            "subject_key": "owner:7",
            "content": "周三会员日打 8 折",
            "memory_type": "note",
        },
    )
    assert created.status_code == 201
    new_id = created.json()["id"]
    listed2 = await client.get(
        "/api/v1/admin/assistant/memories",
        params={"store_id": s1, "scope": "owner", "subject_key": "owner:7"},
    )
    item2 = listed2.json()["items"][0]
    assert item2["content"] == "周三会员日打 8 折" and item2["source"] == "manual"
    assert item2["confidence"] == 1.0 and item2["expires_at"] is None

    # 重复新增 → 409；敏感内容 → 400
    dup = await client.post(
        "/api/v1/admin/assistant/memories",
        json={
            "store_id": s1,
            "scope": "owner",
            "subject_key": "owner:7",
            "content": "周三会员日打 8 折",
        },
    )
    assert dup.status_code == 409
    sensitive = await client.post(
        "/api/v1/admin/assistant/memories",
        json={
            "store_id": s1,
            "scope": "owner",
            "subject_key": "owner:7",
            "content": "老板银行卡密码 123456",
        },
    )
    assert sensitive.status_code == 400

    # 编辑记忆：改内容 + 类型；改到与已有内容重复 → 409
    updated = await client.patch(
        f"/api/v1/admin/assistant/memories/{new_id}",
        json={"store_id": s1, "content": "周四会员日打 8 折", "memory_type": "preference"},
    )
    assert updated.status_code == 200
    assert updated.json()["content"] == "周四会员日打 8 折"
    assert updated.json()["memory_type"] == "preference"
    other = await client.post(
        "/api/v1/admin/assistant/memories",
        json={
            "store_id": s1,
            "scope": "owner",
            "subject_key": "owner:7",
            "content": "节假日加收 10% 服务费",
        },
    )
    assert other.status_code == 201
    to_dup = await client.patch(
        f"/api/v1/admin/assistant/memories/{new_id}",
        json={"store_id": s1, "content": "节假日加收 10% 服务费"},
    )
    assert to_dup.status_code == 409
    missing = await client.patch(
        "/api/v1/admin/assistant/memories/999999",
        json={"store_id": s1, "content": "任意"},
    )
    assert missing.status_code == 404
    noop = await client.patch(
        f"/api/v1/admin/assistant/memories/{new_id}",
        json={"store_id": s1},
    )
    assert noop.status_code == 400

    with without_tenant_filter():
        actions = (
            await db_session.execute(
                select(AuditLog.action).where(
                    AuditLog.action.in_(
                        ("assistant.memory_add", "assistant.memory_update")
                    )
                )
            )
        ).scalars().all()
    assert "assistant.memory_add" in actions and "assistant.memory_update" in actions


async def test_admin_assistant_requires_tenant_perm(db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.core.security import create_access_token, hash_password
    from app.db.session import get_db
    from app.main import app
    from app.models.tenant import User
    from httpx import ASGITransport, AsyncClient

    user = User(
        tenant_id=tenants["t1"].id,
        user_type="admin",
        name="门店店员",
        phone_mac="staffmac1",
        password_hash=hash_password("passw0rd!"),
        status="active",
        token_version=1,
    )
    db_session.add(user)
    await db_session.commit()
    token = create_access_token(
        str(user.id),
        claims={
            "tenant_id": tenants["t1"].id, "role": "tenant_staff", "scope": "admin", "tv": 1,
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
            s1 = tenants["s1"].id
            r1 = await c.get(
                "/api/v1/admin/assistant/feedback/summary", params={"store_id": s1}
            )
            r2 = await c.get("/api/v1/admin/assistant/memories", params={"store_id": s1})
            r3 = await c.delete("/api/v1/admin/assistant/memories/1", params={"store_id": s1})
            r4 = await c.post(
                "/api/v1/admin/assistant/memories",
                json={"store_id": s1, "scope": "owner", "subject_key": "owner:1", "content": "测试"},
            )
            r5 = await c.patch(
                "/api/v1/admin/assistant/memories/1",
                json={"store_id": s1, "content": "测试"},
            )
            r6 = await c.get(
                "/api/v1/admin/assistant/feedback/hard-cases/export", params={"store_id": s1}
            )
            assert r1.status_code == 403
            assert r2.status_code == 403
            assert r3.status_code == 403
            assert r4.status_code == 403
            assert r5.status_code == 403
            assert r6.status_code == 403
    finally:
        app.dependency_overrides.clear()
