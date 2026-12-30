"""顾客端扫码点餐（C 端）：公开菜单 → 扫码会话 → 下单 → 查单 → 模拟支付。

安全边界：
- 会话令牌 scope=customer（2 小时），只带 tenant/store/cid，不含任何账号权限；
- 订单归属以令牌 cid 校验，跨会话/跨店一律 404；
- 只暴露在售菜品与门店公开信息；不返回顾客手机号等 L3/L4；
- 支付为演示态（production 需接微信/支付宝预支付与回调，本接口在生产返回 501）。
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Annotated

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException, Request

from app.config import get_settings
from app.core.security import create_access_token, decode_token
from app.core.tenant import TenantContext, set_tenant_context

router = APIRouter(prefix="/customer", tags=["customer"])
settings = get_settings()

CUSTOMER_SCOPE = "customer"
SESSION_MINUTES = 120
_MAX_ITEMS = 30
_STATUS_LABEL = {
    "placed": "待支付",
    "paid": "已支付，商家备餐中",
    "cooking": "制作中",
    "delivered": "待取餐",
    "completed": "已完成",
    "canceled": "已退单",
    "refunded": "已退款",
}


async def customer_session(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
    x_access_token: Annotated[str | None, Header()] = None,
) -> dict:
    """解析顾客会话令牌（Authorization / X-Access-Token / Cookie 均可）。"""
    candidates: list[str] = []
    if authorization and authorization.startswith("Bearer "):
        candidates.append(authorization.split(" ", 1)[1])
    if x_access_token:
        candidates.append(x_access_token)
    cookie = request.cookies.get("ra_customer", "")
    if cookie:
        candidates.append(cookie)
    for raw in candidates:
        try:
            claims = decode_token(raw.strip().strip('"'), expected_type="access")
        except jwt.PyJWTError:
            continue
        if claims.get("scope") == CUSTOMER_SCOPE and claims.get("cid"):
            claims = dict(claims)
            set_tenant_context(
                TenantContext(
                    tenant_id=int(claims["tenant_id"]),
                    store_id=int(claims["store_id"]),
                    role="staff",
                )
            )
            return claims
    raise HTTPException(401, "会话已过期，请重新扫码进入")


@router.get("/store", summary="门店公开信息")
async def store_info(store_id: int) -> dict:
    from app.db.session import AsyncSessionFactory
    from app.models.tenant import Store

    async with AsyncSessionFactory() as session:
        store = await session.get(Store, store_id)
    if store is None:
        raise HTTPException(404, "门店不存在")
    return {
        "store_id": store.id,
        "name": store.name,
        "status": store.status,
        "is_open": store.status == "open",
        "address": store.address,
        "business_hours": store.business_hours or {},
    }


@router.get("/menu", summary="公开菜单（仅在售菜品）")
async def public_menu(store_id: int) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.kb import MenuItem
    from app.models.tenant import Store

    async with AsyncSessionFactory() as session:
        store = await session.get(Store, store_id)
        if store is None:
            raise HTTPException(404, "门店不存在")
        store_name, store_status = store.name, store.status
        rows = (
            await session.scalars(
                select(MenuItem)
                .where(MenuItem.store_id == store_id, MenuItem.is_available.is_(True))
                .order_by(MenuItem.category, MenuItem.id)
            )
        ).all()

    categories: dict[str, list[dict]] = {}
    for m in rows:
        categories.setdefault(m.category or "其他", []).append(
            {
                "id": m.id,
                "name": m.name,
                "price": str(m.price),
                "category": m.category or "其他",
            }
        )
    return {
        "store_id": store_id,
        "store_name": store_name,
        "is_open": store_status == "open",
        "categories": [
            {"name": name, "items": items} for name, items in categories.items()
        ],
        "total": len(rows),
    }


async def _issue_session(
    store_id: int, table_no: str | None, extra_claims: dict | None = None
) -> dict:
    """签发顾客会话令牌（scope=customer，2 小时）。"""
    from app.db.session import AsyncSessionFactory
    from app.models.tenant import Store

    if store_id <= 0:
        raise HTTPException(400, "缺少 store_id")
    async with AsyncSessionFactory() as session:
        store = await session.get(Store, store_id)
    if store is None:
        raise HTTPException(404, "门店不存在")
    cid = secrets.token_hex(12)
    token = create_access_token(
        f"cust:{cid[:8]}",
        claims={
            "tenant_id": store.tenant_id,
            "store_id": store.id,
            "cid": cid,
            "table_no": table_no,
            "scope": CUSTOMER_SCOPE,
            **(extra_claims or {}),
        },
        expires_minutes=SESSION_MINUTES,
    )
    return {
        "access_token": token,
        "expires_in": SESSION_MINUTES * 60,
        "store": {"store_id": store.id, "name": store.name, "status": store.status},
        "table_no": table_no,
    }


@router.post("/session", summary="扫码进入（换取顾客会话令牌）")
async def create_session(body: dict) -> dict:
    store_id = int(body.get("store_id") or 0)
    table_no = str(body.get("table_no") or "").strip()[:32] or None
    return await _issue_session(store_id, table_no)


@router.post("/wechat/session", summary="微信小程序顾客登录（wx.login code → openid → 顾客会话）")
async def create_wechat_session(body: dict) -> dict:
    """微信小程序内 wx.login 的 code 换 openid，签带 wx_openid 的顾客会话（用于 JSAPI 支付）。"""
    from app.service.wechat_svc import code2session

    store_id = int(body.get("store_id") or 0)
    table_no = str(body.get("table_no") or "").strip()[:32] or None
    code = str(body.get("code") or "").strip()
    if not code:
        raise HTTPException(400, "缺少 code")
    try:
        identity = await code2session(code)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from None
    data = await _issue_session(store_id, table_no, {"wx_openid": identity["openid"]})
    data["mock"] = bool(identity.get("mock"))
    return data


@router.post("/alipay/session", summary="支付宝小程序顾客登录（my.getAuthCode → user_id → 顾客会话）")
async def create_alipay_session(body: dict) -> dict:
    """支付宝小程序 my.getAuthCode(auth_base) 的 authCode 换 user_id，签带 alipay_user_id 的会话。"""
    from app.service.pay_svc import alipay_mini_user

    store_id = int(body.get("store_id") or 0)
    table_no = str(body.get("table_no") or "").strip()[:32] or None
    auth_code = str(body.get("auth_code") or "").strip()
    if not auth_code:
        raise HTTPException(400, "缺少 auth_code")
    try:
        identity = await alipay_mini_user(auth_code)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from None
    data = await _issue_session(
        store_id, table_no, {"alipay_user_id": identity["user_id"]}
    )
    data["alipay_user_id"] = identity["user_id"]
    data["mock"] = bool(identity.get("mock"))
    return data


@router.post("/orders", summary="提交订单（扫码点餐）")
async def create_order(body: dict, claims: Annotated[dict, Depends(customer_session)]) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.kb import MenuItem
    from app.models.tenant import Store
    from app.models.trade import Order, OrderItem
    from app.service.audit_svc import write_audit

    tenant_id = int(claims["tenant_id"])
    store_id = int(claims["store_id"])
    raw_items = body.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise HTTPException(400, "请先选择菜品")
    if len(raw_items) > _MAX_ITEMS:
        raise HTTPException(400, "菜品条目过多，请分单提交")
    requested: dict[int, int] = {}
    for item in raw_items:
        try:
            item_id = int(item.get("id"))
            qty = int(item.get("quantity") or 0)
        except (TypeError, ValueError):
            raise HTTPException(400, "菜品参数不合法") from None
        if qty <= 0 or qty > 99:
            raise HTTPException(400, "菜品数量需在 1-99 之间")
        requested[item_id] = requested.get(item_id, 0) + qty
    note = str(body.get("note") or "").strip()[:200] or None
    pickup_type = str(body.get("pickup_type") or "dine_in")
    if pickup_type not in {"dine_in", "takeout"}:
        raise HTTPException(400, "pickup_type 仅支持 dine_in / takeout")

    async with AsyncSessionFactory() as session:
        store = await session.get(Store, store_id)
        if store is None:
            raise HTTPException(404, "门店不存在")
        if store.status != "open":
            raise HTTPException(409, "门店当前休息，暂不接单")
        rows = (
            await session.scalars(
                select(MenuItem).where(
                    MenuItem.store_id == store_id, MenuItem.id.in_(list(requested))
                )
            )
        ).all()
        found = {m.id: m for m in rows}
        missing = [i for i in requested if i not in found]
        if missing:
            raise HTTPException(400, "部分菜品已下架，请刷新菜单")
        sold_out = [m.name for m in rows if not m.is_available]
        if sold_out:
            raise HTTPException(409, f"菜品已售罄：{'、'.join(sold_out)}")

        total = sum(float(found[i].price) * q for i, q in requested.items())
        order_no = (
            "SC" + datetime.now(UTC).strftime("%y%m%d%H%M%S") + secrets.token_hex(2).upper()
        )
        order = Order(
            tenant_id=tenant_id,
            store_id=store_id,
            platform="扫码点餐",
            platform_order_id=order_no,
            order_no=order_no,
            status="placed",
            pay_amount=round(total, 2),
            pickup_type=pickup_type,
            placed_at=datetime.now(UTC),
            raw={
                "source": "customer_scan",
                "cid": claims["cid"],
                "table_no": claims.get("table_no"),
                "note": note,
            },
        )
        session.add(order)
        await session.flush()
        for item_id, qty in requested.items():
            menu = found[item_id]
            session.add(
                OrderItem(
                    tenant_id=tenant_id,
                    order_id=order.id,
                    menu_item_id=menu.id,
                    name=menu.name,
                    quantity=qty,
                    unit_price=menu.price,
                    subtotal=round(float(menu.price) * qty, 2),
                )
            )
        await session.commit()
        order_id, pay_amount = order.id, float(order.pay_amount)

    await write_audit(
        action="order.create",
        resource="order",
        actor_id=None,
        actor_type="system",
        tenant_id=tenant_id,
        resource_id=order_id,
        detail={"order_no": order_no, "result": "placed"},
    )
    return {
        "id": order_id,
        "order_no": order_no,
        "status": "placed",
        "status_label": _STATUS_LABEL["placed"],
        "pay_amount": f"{pay_amount:.2f}",
        "table_no": claims.get("table_no"),
        "items": [
            {
                "name": found[i].name,
                "quantity": q,
                "unit_price": str(found[i].price),
                "subtotal": f"{float(found[i].price) * q:.2f}",
            }
            for i, q in requested.items()
        ],
    }


async def _own_order(claims: dict, order_id: int):
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.trade import Order, OrderItem

    async with AsyncSessionFactory() as session:
        order = (
            await session.scalars(
                select(Order).where(
                    Order.id == order_id,
                    Order.tenant_id == int(claims["tenant_id"]),
                    Order.store_id == int(claims["store_id"]),
                )
            )
        ).first()
        if order is None or (order.raw or {}).get("cid") != claims["cid"]:
            raise HTTPException(404, "订单不存在")
        items = (
            await session.scalars(
                select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.id)
            )
        ).all()
    return order, items


@router.get("/orders/{order_id}", summary="查询本桌订单状态")
async def get_order(order_id: int, claims: Annotated[dict, Depends(customer_session)]) -> dict:
    order, items = await _own_order(claims, order_id)
    return {
        "id": order.id,
        "order_no": order.order_no or order.platform_order_id,
        "status": order.status,
        "status_label": _STATUS_LABEL.get(order.status, order.status),
        "pay_amount": str(order.pay_amount),
        "table_no": (order.raw or {}).get("table_no"),
        "placed_at": order.placed_at.isoformat() if order.placed_at else None,
        "paid_at": order.paid_at.isoformat() if order.paid_at else None,
        "items": [
            {
                "name": i.name,
                "quantity": i.quantity,
                "unit_price": str(i.unit_price),
                "subtotal": str(i.subtotal),
            }
            for i in items
        ],
    }


@router.post("/orders/{order_id}/payment", summary="发起支付（微信 JSAPI / 支付宝当面付 / 演示 mock）")
async def create_order_payment(
    order_id: int,
    body: dict,
    claims: Annotated[dict, Depends(customer_session)],
) -> dict:
    from app.service.pay_svc import create_payment

    channel = str(body.get("channel") or "wechat")
    order, _ = await _own_order(claims, order_id)
    if order.status == "paid":
        return {"status": "paid", "order_id": order.id, "channel": channel}
    try:
        return await create_payment(
            order.id,
            tenant_id=int(claims["tenant_id"]),
            channel=channel,
            # 微信 JSAPI 需要 payer.openid：微信小程序会话（wx_openid claim）自动带入，H5 可从入参带入
            openid=str(body.get("openid") or claims.get("wx_openid") or "") or None,
            # 支付宝小程序支付需要 buyer_id（user_id）：支付宝小程序会话（alipay_user_id claim）自动带入
            buyer_id=str(body.get("buyer_id") or claims.get("alipay_user_id") or "") or None,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from None


@router.post("/orders/{order_id}/payment/confirm", summary="主动查单确认支付结果（回调不可达时兜底）")
async def confirm_order_payment(
    order_id: int, claims: Annotated[dict, Depends(customer_session)]
) -> dict:
    from app.service.pay_svc import sync_payment_status

    order, _ = await _own_order(claims, order_id)
    try:
        return await sync_payment_status(order.id, tenant_id=int(claims["tenant_id"]))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from None


@router.post("/orders/{order_id}/pay", summary="模拟支付（演示态；生产需接真实支付回调）")
async def pay_order(order_id: int, claims: Annotated[dict, Depends(customer_session)]) -> dict:
    from app.service.pay_svc import mock_pay

    if settings.is_prod:
        raise HTTPException(501, "生产支付需接入微信/支付宝预支付与回调，当前未配置")

    order, _ = await _own_order(claims, order_id)
    try:
        result = await mock_pay(order.id, tenant_id=int(claims["tenant_id"]))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {
        "id": order.id,
        "status": "paid",
        "status_label": _STATUS_LABEL["paid"],
        "mock_pay": True,
        "print": result.get("print"),
    }
