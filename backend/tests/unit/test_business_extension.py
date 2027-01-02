"""业务延伸：优惠/补偿提案（discount）闭环 + 差评回复效果统计。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest


async def test_discount_proposal_tool_and_execute(db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.agent.tool_loop import _claims_unbacked_write_action
    from app.agent.tools import ToolContext, execute_tool
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import Customer
    from app.models.trade import Order
    from app.service.proposal_svc import decide_proposal, list_proposals

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    with without_tenant_filter():
        customer = Customer(tenant_id=t1, store_id=s1, customer_hash="ch-discount")
        db_session.add(customer)
        await db_session.flush()
        order = Order(
            tenant_id=t1,
            store_id=s1,
            platform="mock",
            platform_order_id="DISC-ORDER-1",
            customer_id=customer.id,
            status="paid",
            pay_amount=68.0,
            placed_at=datetime.now(UTC),
        )
        db_session.add(order)
        await db_session.commit()

    ctx = ToolContext(tenant_id=t1, store_id=s1, role="customer", customer_hash="ch-discount")
    # 金额超过订单实付 → 拒绝
    over = await execute_tool("propose_discount", {"amount": 100, "reason": "出餐慢"}, ctx)
    assert over["error"] == "invalid_amount"

    res = await execute_tool(
        "propose_discount", {"amount": 12.5, "reason": "出餐慢", "note": "等待超 30 分钟"}, ctx
    )
    assert res["status"] == "pending_owner_confirm" and res["proposal_id"]
    pending = await list_proposals(tenant_id=t1, store_id=s1, status="pending")
    proposal = next(p for p in pending if p["id"] == res["proposal_id"])
    assert proposal["action_type"] == "discount"
    assert proposal["payload"]["discount_amount"] == 12.5
    assert proposal["payload"]["order_no"] == "DISC-ORDER-1"

    # 未确认不执行；确认后生成确定性优惠券码
    no_confirm = await decide_proposal(
        proposal["id"], tenant_id=t1, store_id=s1, approve=True, actor_id=9
    )
    assert no_confirm["ok"] is False and no_confirm["error"] == "confirm_required"
    done = await decide_proposal(
        proposal["id"], tenant_id=t1, store_id=s1, approve=True, actor_id=9, confirm=True
    )
    assert done["ok"] is True and done["proposal"]["status"] == "approved"
    result = done["proposal"]["result"]
    assert result["coupon_code"] == f"DISC-{s1}-{proposal['id']}"
    assert result["discount_amount"] == 12.5
    assert "已生成" in result["summary"]

    # 幻觉守卫：声称已发券/已优惠而无提案应命中
    assert _claims_unbacked_write_action("已为您提交优惠申请，请等待审核")
    assert _claims_unbacked_write_action("优惠券已发放到账")
    assert not _claims_unbacked_write_action("已为您记录需求，店长审核后回复")


async def test_review_insights_service_and_api(client, db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.db.tenant import without_tenant_filter
    from app.models.trade import Review
    from app.service.review_svc import review_insights

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    now = datetime.now(UTC)
    with without_tenant_filter():
        rows = [
            Review(
                tenant_id=t1, store_id=s1, platform="美团", platform_review_id="rv-1",
                rating=5, content="好吃", reply_status="pending", synced_at=now,
            ),
            Review(
                tenant_id=t1, store_id=s1, platform="美团", platform_review_id="rv-2",
                rating=2, content="出餐慢", reply_status="replied",
                reply_content="抱歉，已改进", synced_at=now - timedelta(hours=5),
            ),
            Review(
                tenant_id=t1, store_id=s1, platform="抖音", platform_review_id="rv-3",
                rating=1, content="有异物", reply_status="pending", synced_at=now,
            ),
            Review(
                tenant_id=t1, store_id=s1, platform="抖音", platform_review_id="rv-4",
                rating=3, content="一般", reply_status="ignored", synced_at=now,
            ),
        ]
        db_session.add_all(rows)
        await db_session.commit()
        # 回复时间戳（updated_at 近似回复时刻）
        replied = rows[1]
        replied.updated_at = replied.synced_at + timedelta(hours=2)
        await db_session.commit()

    res = await review_insights(tenant_id=t1, store_id=s1, days=7)
    ov = res["overview"]
    assert ov["total"] == 4 and ov["bad"] == 3 and ov["replied"] == 1
    assert ov["ignored"] == 1 and ov["pending"] == 2
    assert ov["bad_replied"] == 1 and ov["bad_reply_rate"] == round(1 / 3, 4)
    assert ov["avg_rating"] == round((5 + 2 + 1 + 3) / 4, 2)
    assert ov["avg_reply_hours"] == 2.0
    assert len(res["daily"]) == 7
    assert res["daily"][-1]["bad"] >= 1
    platforms = {p["platform"]: p for p in res["by_platform"]}
    assert platforms["美团"]["bad"] == 1 and platforms["美团"]["bad_reply_rate"] == 1.0
    assert platforms["抖音"]["bad"] == 2 and platforms["抖音"]["bad_reply_rate"] == 0.0
    assert len(res["recent_bad"]) == 3
    assert all(item["rating"] <= 3 for item in res["recent_bad"])

    api = await client.get(
        "/api/v1/admin/reviews/insights", params={"store_id": s1, "days": 7}
    )
    assert api.status_code == 200
    body = api.json()
    assert body["overview"]["total"] == 4 and body["store_id"] == s1
    all_stores = await client.get("/api/v1/admin/reviews/insights", params={"days": 7})
    assert all_stores.status_code == 200 and all_stores.json()["store_id"] is None


@pytest.mark.parametrize("days", [1, 180])
async def test_review_insights_days_bounds(client, days: int) -> None:  # type: ignore[no-untyped-def]
    res = await client.get("/api/v1/admin/reviews/insights", params={"days": days})
    assert res.status_code == 200 and res.json()["days"] == days
