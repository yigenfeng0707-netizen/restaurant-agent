"""商户小程序后端（spec 01 §4.3）：看板/消息/简报/备货/知识库/转人工。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import Principal, require_perm
from app.config import get_settings
from app.core.security import create_access_token

router = APIRouter(prefix="/miniapp", tags=["miniapp"])
settings = get_settings()


@router.post("/auth/login", summary="小程序登录（code2session 换发 JWT）")
async def login(body: dict) -> dict:
    """code → openid →（换发）本平台 JWT。session_key 服务端禁止下发。

    评审 A2：仅非生产环境允许 mock openid + 种子租户；生产必须走 code2session
    换取 openid 并映射真实用户（未接入前直接拒绝，防认证绕过）。
    """
    code = body.get("code", "")
    if not code:
        raise HTTPException(400, "缺少 code")
    if settings.is_prod:
        raise HTTPException(501, "生产小程序登录需接入微信 code2session，尚未配置")
    # dev/test：mock openid 与种子租户（降低为 staff 角色，不授予管理权限）
    tenant_id, store_id = 1, 1
    token = create_access_token(
        f"mini:{code[:8]}", claims={"tenant_id": tenant_id, "role": "tenant_staff", "scope": "tenant_miniapp"}
    )
    return {"access_token": token, "merchant_id": tenant_id, "stores": [{"store_id": store_id, "name": "示例门店"}]}


@router.get("/dashboard", summary="门店看板（当日）")
async def dashboard(store_id: int, principal: Annotated[Principal, Depends(require_perm("tenant:read"))], d: date | None = None) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.report import DailyMetric

    # 指标由 01:00 任务聚合「昨日」，缺省取昨日；显式传 d 时按传入日期
    stat_date = d or (date.today() - timedelta(days=1))
    async with AsyncSessionFactory() as session:
        stmt = select(DailyMetric).where(DailyMetric.store_id == store_id, DailyMetric.stat_date == stat_date)
        if principal.tenant_id is not None:
            stmt = stmt.where(DailyMetric.tenant_id == principal.tenant_id)
        m = (await session.execute(stmt)).scalar_one_or_none()
        if m is None and d is None:
            # 跨天后当日尚未聚合：回退到最近一次已生成的指标，避免页面空白
            latest = select(DailyMetric).where(DailyMetric.store_id == store_id)
            if principal.tenant_id is not None:
                latest = latest.where(DailyMetric.tenant_id == principal.tenant_id)
            m = (
                await session.execute(latest.order_by(DailyMetric.stat_date.desc()).limit(1))
            ).scalar_one_or_none()
    if m is None:
        return {"store_id": store_id, "date": stat_date.isoformat(), "note": "当日数据 01:00 聚合后生成"}
    stat_date = m.stat_date
    return {
        "store_id": store_id, "date": stat_date.isoformat(),
        "revenue": str(m.revenue), "order_count": m.order_count,
        "avg_ticket": str(m.avg_ticket) if m.avg_ticket else "0",
        "bad_review_count": m.bad_review_count, "alerts": [],
    }


@router.get("/brief", summary="每日简报（06:30 生成）")
async def brief(store_id: int, principal: Annotated[Principal, Depends(require_perm("tenant:read"))], d: date | None = None) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.report import Briefing

    briefing_date = d or (date.today() - timedelta(days=1))
    async with AsyncSessionFactory() as session:
        stmt = select(Briefing).where(Briefing.store_id == store_id, Briefing.briefing_date == briefing_date)
        if principal.tenant_id is not None:
            stmt = stmt.where(Briefing.tenant_id == principal.tenant_id)
        row = await session.execute(stmt)
        b = row.scalar_one_or_none()
        if b is None and d is None:
            # 跨天后当日简报尚未生成：回退到最近一期
            latest = select(Briefing).where(Briefing.store_id == store_id)
            if principal.tenant_id is not None:
                latest = latest.where(Briefing.tenant_id == principal.tenant_id)
            b = (
                await session.execute(latest.order_by(Briefing.briefing_date.desc()).limit(1))
            ).scalar_one_or_none()
    if b is None:
        return {"store_id": store_id, "date": briefing_date.isoformat(), "note": "简报每日 06:30 生成"}
    return {"store_id": store_id, "date": b.briefing_date.isoformat(), "content": b.content,
            "content_text": b.content_text}


@router.get("/forecast", summary="次日备货建议（15:00 生成）")
async def forecast(store_id: int, principal: Annotated[Principal, Depends(require_perm("tenant:read"))], d: date | None = None) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.report import RestockSuggestion

    suggest_date = d or (date.today() + timedelta(days=1))
    async with AsyncSessionFactory() as session:
        stmt = select(RestockSuggestion).where(
            RestockSuggestion.store_id == store_id, RestockSuggestion.suggest_date == suggest_date
        )
        if principal.tenant_id is not None:
            stmt = stmt.where(RestockSuggestion.tenant_id == principal.tenant_id)
        rows = await session.execute(stmt)
        result = rows.scalars().all()
        if not result and d is None:
            # 跨天后次日建议尚未生成：回退到最近一版
            latest = select(RestockSuggestion).where(RestockSuggestion.store_id == store_id)
            if principal.tenant_id is not None:
                latest = latest.where(RestockSuggestion.tenant_id == principal.tenant_id)
            latest_row = (
                await session.execute(latest.order_by(RestockSuggestion.suggest_date.desc()).limit(1))
            ).scalar_one_or_none()
            if latest_row is not None:
                suggest_date = latest_row.suggest_date
                again = select(RestockSuggestion).where(
                    RestockSuggestion.store_id == store_id,
                    RestockSuggestion.suggest_date == suggest_date,
                )
                if principal.tenant_id is not None:
                    again = again.where(RestockSuggestion.tenant_id == principal.tenant_id)
                result = (await session.execute(again)).scalars().all()
        items = [
            {
                "id": r.id, "item_name": r.item_name,
                "suggest_qty": float(r.suggested_qty),
                "suggest_qty_low": float(r.qty_low) if r.qty_low is not None else None,
                "suggest_qty_high": float(r.qty_high) if r.qty_high is not None else None,
                "confidence": float(r.confidence) if r.confidence is not None else None,
                "mode": "auto",
            }
            for r in result
        ]
    return {"items": items, "date": suggest_date.isoformat(), "history_hit_rate": None}


@router.post("/forecast/feedback", summary="备货反馈（采纳/实际销量→命中率）")
async def forecast_feedback(body: dict, principal: Annotated[Principal, Depends(require_perm("forecast:write"))]) -> dict:
    from sqlalchemy import update

    from app.db.session import AsyncSessionFactory
    from app.models.report import RestockSuggestion

    async with AsyncSessionFactory() as session:
        await session.execute(
            update(RestockSuggestion)
            .where(RestockSuggestion.id == int(body["forecast_id"]))
            .values(adopted=bool(body.get("adopted")), actual_sales=body.get("actual_qty"))
        )
        await session.commit()
    return {"ok": True}


@router.get("/messages", summary="消息中心")
async def messages(store_id: int, principal: Annotated[Principal, Depends(require_perm("session:read"))], mtype: str = "all", page: int = 1) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.message import Message

    async with AsyncSessionFactory() as session:
        stmt = select(Message).where(Message.store_id == store_id).order_by(Message.id.desc())
        if mtype == "customer":
            stmt = stmt.where(Message.direction == "in")
        if principal.tenant_id is not None:
            stmt = stmt.where(Message.tenant_id == principal.tenant_id)
        stmt = stmt.offset((page - 1) * 20).limit(20)
        rows = await session.execute(stmt)
        items = [
            {
                "id": m.id, "direction": m.direction, "platform": m.platform,
                "content_type": m.content_type,
                "preview": (m.content or "")[:40],  # L3：仅租户内展示
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in rows.scalars().all()
        ]
    return {"items": items, "page": page, "page_size": 20}


@router.post("/handoffs/{ticket_id}/resolve", summary="转人工工单处理")
async def resolve_handoff(ticket_id: int, body: dict, principal: Annotated[Principal, Depends(require_perm("ticket:read"))]) -> dict:
    from sqlalchemy import update

    from app.db.session import AsyncSessionFactory
    from app.models.message import Session

    async with AsyncSessionFactory() as session:
        await session.execute(
            update(Session).where(Session.id == ticket_id).values(
                status="closed", handoff_at=None
            )
        )
        await session.commit()
    return {"ok": True}


# ---------- 订单工作台 / 菜品 / 营业状态 ----------

# 门店可执行的状态流转（与 orders_status_check 的状态集一致）
_ORDER_TRANSITIONS: dict[str, tuple[frozenset[str], str]] = {
    "accept": (frozenset({"placed", "paid"}), "cooking"),
    "ready": (frozenset({"cooking"}), "delivered"),
    "complete": (frozenset({"delivered", "cooking"}), "completed"),
    "cancel": (frozenset({"placed", "paid", "cooking"}), "canceled"),
}
_STATUS_LABEL = {
    "placed": "待接单",
    "paid": "已支付待接单",
    "cooking": "制作中",
    "delivered": "待取餐",
    "completed": "已完成",
    "canceled": "已退单",
    "refunded": "已退款",
}
_PENDING = ("placed", "paid", "cooking")


@router.get("/orders", summary="订单工作台（新单优先，含条数与待处理总数）")
async def orders(
    store_id: int,
    principal: Annotated[Principal, Depends(require_perm("order:read"))],
    status: str | None = None,
    limit: int = 30,
) -> dict:
    from sqlalchemy import func, select

    from app.db.session import AsyncSessionFactory
    from app.models.trade import Order, OrderItem

    async with AsyncSessionFactory() as session:
        base = select(Order).where(Order.store_id == store_id)
        if principal.tenant_id is not None:
            base = base.where(Order.tenant_id == principal.tenant_id)
        stmt = base.where(Order.status == status) if status else base
        rows = (
            await session.execute(stmt.order_by(Order.placed_at.desc()).limit(limit))
        ).scalars().all()
        counts: dict[int, int] = {}
        if rows:
            res = await session.execute(
                select(OrderItem.order_id, func.count())
                .where(OrderItem.order_id.in_([r.id for r in rows]))
                .group_by(OrderItem.order_id)
            )
            counts = {oid: int(n) for oid, n in res.all()}
        pending_total = len((await session.execute(base.where(Order.status.in_(_PENDING)))).scalars().all())

    return {
        "items": [
            {
                "id": r.id,
                "order_no": r.platform_order_id,
                "platform": r.platform,
                "status": r.status,
                "status_label": _STATUS_LABEL.get(r.status, r.status),
                "amount": str(r.pay_amount),
                "pickup_type": r.pickup_type,
                "item_count": counts.get(r.id, 0),
                "placed_at": r.placed_at.isoformat() if r.placed_at else None,
            }
            for r in rows
        ],
        "pending_total": pending_total,
    }


@router.post("/orders/{order_id}/transition", summary="订单流转（接单/出餐/完成/退单，全程审计）")
async def transition_order(
    order_id: int,
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("order:write"))],
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.trade import Order
    from app.service.audit_svc import write_audit

    action = str(body.get("action") or "")
    rule = _ORDER_TRANSITIONS.get(action)
    if rule is None:
        raise HTTPException(400, f"不支持的动作：{action or '空'}")
    allowed_from, target = rule

    async with AsyncSessionFactory() as session:
        stmt = select(Order).where(Order.id == order_id)
        if principal.tenant_id is not None:
            stmt = stmt.where(Order.tenant_id == principal.tenant_id)
        order = (await session.execute(stmt)).scalar_one_or_none()
        if order is None:
            raise HTTPException(404, "订单不存在")
        if order.status not in allowed_from:
            raise HTTPException(409, f"当前状态 {_STATUS_LABEL.get(order.status, order.status)} 不允许该操作")
        before = order.status
        order.status = target
        await write_audit(
            action=f"order.{action}",
            resource="order",
            actor_id=principal.user_id or None,
            actor_type="user",
            tenant_id=order.tenant_id,
            resource_id=order.id,
            detail={"before": before, "after": target, "order_no": order.platform_order_id},
            session=session,
        )
        await session.commit()

    return {"id": order_id, "status": target, "status_label": _STATUS_LABEL.get(target, target)}


@router.get("/menu", summary="菜品列表（含售罄状态）")
async def menu(store_id: int, principal: Annotated[Principal, Depends(require_perm("order:read"))]) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.kb import MenuItem

    async with AsyncSessionFactory() as session:
        stmt = select(MenuItem).where(MenuItem.store_id == store_id)
        if principal.tenant_id is not None:
            stmt = stmt.where(MenuItem.tenant_id == principal.tenant_id)
        rows = (await session.execute(stmt.order_by(MenuItem.category, MenuItem.id))).scalars().all()

    return {
        "items": [
            {
                "id": m.id,
                "name": m.name,
                "category": m.category,
                "price": str(m.price),
                "is_available": bool(m.is_available),
            }
            for m in rows
        ]
    }


@router.post("/menu/{item_id}/availability", summary="菜品上架/售罄（审计留痕）")
async def set_menu_availability(
    item_id: int,
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("menu:write"))],
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.kb import MenuItem
    from app.service.audit_svc import write_audit

    available = bool(body.get("available"))
    async with AsyncSessionFactory() as session:
        stmt = select(MenuItem).where(MenuItem.id == item_id)
        if principal.tenant_id is not None:
            stmt = stmt.where(MenuItem.tenant_id == principal.tenant_id)
        item = (await session.execute(stmt)).scalar_one_or_none()
        if item is None:
            raise HTTPException(404, "菜品不存在")
        before = bool(item.is_available)
        item.is_available = available
        await write_audit(
            action="menu.availability",
            resource="menu_item",
            actor_id=principal.user_id or None,
            actor_type="user",
            tenant_id=item.tenant_id,
            resource_id=item.id,
            detail={"field": "is_available", "before": str(before), "after": str(available)},
            session=session,
        )
        await session.commit()

    return {"id": item_id, "is_available": available}


@router.get("/store/status", summary="营业状态查询")
async def get_store_status(
    store_id: int, principal: Annotated[Principal, Depends(require_perm("order:read"))]
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.tenant import Store

    async with AsyncSessionFactory() as session:
        stmt = select(Store).where(Store.id == store_id)
        if principal.tenant_id is not None:
            stmt = stmt.where(Store.tenant_id == principal.tenant_id)
        store = (await session.execute(stmt)).scalar_one_or_none()
    if store is None:
        raise HTTPException(404, "门店不存在")
    return {
        "store_id": store.id,
        "name": store.name,
        "status": store.status,
        "is_open": store.status == "open",
    }


@router.post("/store/status", summary="营业开关（营业/打烊/暂停接单）")
async def set_store_status(
    store_id: int,
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("store:write"))],
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.tenant import Store
    from app.service.audit_svc import write_audit

    target = str(body.get("status") or "")
    if target not in {"open", "closed", "temp_close", "paused"}:
        raise HTTPException(400, "非法营业状态")

    async with AsyncSessionFactory() as session:
        stmt = select(Store).where(Store.id == store_id)
        if principal.tenant_id is not None:
            stmt = stmt.where(Store.tenant_id == principal.tenant_id)
        store = (await session.execute(stmt)).scalar_one_or_none()
        if store is None:
            raise HTTPException(404, "门店不存在")
        before = store.status
        store.status = target
        await write_audit(
            action="store.status",
            resource="store",
            actor_id=principal.user_id or None,
            actor_type="user",
            tenant_id=store.tenant_id,
            resource_id=store.id,
            detail={"field": "status", "before": before, "after": target},
            session=session,
        )
        await session.commit()

    return {"store_id": store_id, "status": target}


# ---------- 经营下钻 ----------


@router.get("/insights", summary="经营下钻：时段/热销/渠道/退单/趋势")
async def insights(
    store_id: int,
    principal: Annotated[Principal, Depends(require_perm("order:read"))],
    days: int = 7,
) -> dict:
    from sqlalchemy import func, select

    from app.db.session import AsyncSessionFactory
    from app.models.trade import Order, OrderItem

    days = max(1, min(days, 30))
    since = datetime.now(UTC) - timedelta(days=days)
    scope = [Order.store_id == store_id]
    if principal.tenant_id is not None:
        scope.append(Order.tenant_id == principal.tenant_id)

    async with AsyncSessionFactory() as session:
        hourly_rows = (
            await session.execute(
                select(
                    func.date_part("hour", Order.placed_at).label("h"),
                    func.count(),
                    func.coalesce(func.sum(Order.pay_amount), 0),
                )
                .where(*scope, Order.placed_at >= since)
                .group_by("h")
                .order_by("h")
            )
        ).all()

        dish_rows = (
            await session.execute(
                select(
                    OrderItem.name,
                    func.sum(OrderItem.quantity),
                    func.coalesce(func.sum(OrderItem.subtotal), 0),
                )
                .join(Order, Order.id == OrderItem.order_id)
                .where(*scope, Order.placed_at >= since)
                .group_by(OrderItem.name)
                .order_by(func.sum(OrderItem.quantity).desc())
                .limit(10)
            )
        ).all()

        channel_rows = (
            await session.execute(
                select(Order.platform, func.count(), func.coalesce(func.sum(Order.pay_amount), 0))
                .where(*scope, Order.placed_at >= since)
                .group_by(Order.platform)
                .order_by(func.count().desc())
            )
        ).all()

        refund_scope = [
            *scope,
            Order.placed_at >= since,
            Order.status.in_(("canceled", "refunded")),
        ]
        refund_count, refund_amount = (
            await session.execute(select(func.count(), func.coalesce(func.sum(Order.pay_amount), 0)).where(*refund_scope))
        ).one()
        refund_rows = (
            await session.execute(
                select(Order.id, Order.platform_order_id, Order.pay_amount, Order.status, Order.placed_at)
                .where(*refund_scope)
                .order_by(Order.placed_at.desc())
                .limit(5)
            )
        ).all()

        trend_rows = (
            await session.execute(
                select(
                    func.date(Order.placed_at).label("d"),
                    func.count(),
                    func.coalesce(func.sum(Order.pay_amount), 0),
                )
                .where(*scope, Order.placed_at >= since)
                .group_by("d")
                .order_by("d")
            )
        ).all()

    return {
        "days": days,
        "hourly": [
            {"hour": int(h), "orders": int(n), "revenue": float(amt)} for h, n, amt in hourly_rows
        ],
        "top_dishes": [
            {"name": name, "qty": int(qty), "revenue": float(amt)} for name, qty, amt in dish_rows
        ],
        "channels": [
            {"platform": p, "orders": int(n), "revenue": float(amt)} for p, n, amt in channel_rows
        ],
        "refunds": {
            "count": int(refund_count),
            "amount": float(refund_amount),
            "recent": [
                {
                    "id": rid,
                    "order_no": no,
                    "amount": str(amt),
                    "status": st,
                    "placed_at": at.isoformat() if at else None,
                }
                for rid, no, amt, st, at in refund_rows
            ],
        },
        "trend": [{"date": str(d), "orders": int(n), "revenue": float(amt)} for d, n, amt in trend_rows],
    }


# ---------- 评价工作台 ----------


@router.get("/reviews", summary="评价工作台（差评优先，可按处理状态筛选）")
async def reviews(
    store_id: int,
    principal: Annotated[Principal, Depends(require_perm("review:read"))],
    only_bad: bool = False,
    status: str | None = None,
    limit: int = 30,
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.trade import Review

    async with AsyncSessionFactory() as session:
        base = select(Review).where(Review.store_id == store_id)
        if principal.tenant_id is not None:
            base = base.where(Review.tenant_id == principal.tenant_id)
        stmt = base
        if only_bad:
            stmt = stmt.where(Review.is_bad.is_(True))
        if status:
            stmt = stmt.where(Review.reply_status == status)
        rows = (
            await session.execute(
                stmt.order_by(Review.is_bad.desc(), Review.synced_at.desc()).limit(limit)
            )
        ).scalars().all()
        pending = len(
            (
                await session.execute(
                    base.where(Review.reply_status == "pending", Review.is_bad.is_(True))
                )
            ).scalars().all()
        )

    return {
        "items": [
            {
                "id": r.id,
                "platform": r.platform,
                "rating": r.rating,
                "content": r.content,
                "is_bad": bool(r.is_bad),
                "reply_status": r.reply_status,
                "reply_content": r.reply_content,
                "synced_at": r.synced_at.isoformat() if r.synced_at else None,
            }
            for r in rows
        ],
        "pending_bad": pending,
    }


@router.post("/reviews/{review_id}/reply", summary="回复/忽略评价（审计留痕）")
async def reply_review(
    review_id: int,
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("review:write"))],
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.trade import Review
    from app.service.audit_svc import write_audit

    action = str(body.get("action") or "reply")
    if action not in {"reply", "ignore"}:
        raise HTTPException(400, "仅支持 reply / ignore")
    content = str(body.get("content") or "").strip()
    if action == "reply" and len(content) < 2:
        raise HTTPException(400, "回复内容过短")

    async with AsyncSessionFactory() as session:
        stmt = select(Review).where(Review.id == review_id)
        if principal.tenant_id is not None:
            stmt = stmt.where(Review.tenant_id == principal.tenant_id)
        review = (await session.execute(stmt)).scalar_one_or_none()
        if review is None:
            raise HTTPException(404, "评价不存在")
        before = review.reply_status
        review.reply_status = "replied" if action == "reply" else "ignored"
        review.reply_content = content if action == "reply" else None
        await write_audit(
            action=f"review.{action}",
            resource="review",
            actor_id=principal.user_id or None,
            actor_type="user",
            tenant_id=review.tenant_id,
            resource_id=review.id,
            detail={"before": before, "after": review.reply_status},
            session=session,
        )
        await session.commit()

    return {"id": review_id, "reply_status": review.reply_status}


