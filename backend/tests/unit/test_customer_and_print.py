"""顾客端扫码点餐 + 云打印小票 + 微信 code2session 登录。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest_asyncio
from httpx import ASGITransport, AsyncClient


@pytest_asyncio.fixture
async def client(db_session) -> AsyncIterator[AsyncClient]:  # type: ignore[no-untyped-def]
    from app.db.session import get_db
    from app.main import app

    async def _override_db() -> AsyncIterator:  # type: ignore[no-untyped-def]
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


async def _seed_store(session, tenant_id: int) -> None:  # type: ignore[no-untyped-def]
    from sqlalchemy import text

    await session.execute(
        text(
            "INSERT INTO stores (id, tenant_id, name, status, timezone) "
            "OVERRIDING SYSTEM VALUE VALUES (1, :t, '中山路店', 'open', 'Asia/Shanghai') "
            "ON CONFLICT (id) DO NOTHING"
        ),
        {"t": tenant_id},
    )
    await session.commit()


async def _seed_menu(session, tenant_id: int):  # type: ignore[no-untyped-def]
    from app.models.kb import MenuItem

    beef = MenuItem(
        tenant_id=tenant_id, store_id=1, name="招牌牛肉面", category="主食",
        price=28, cost=9, is_available=True,
    )
    fish = MenuItem(
        tenant_id=tenant_id, store_id=1, name="酸菜鱼", category="热菜",
        price=68, cost=24, is_available=True,
    )
    sold = MenuItem(
        tenant_id=tenant_id, store_id=1, name="售罄小菜", category="凉菜",
        price=12, is_available=False,
    )
    session.add_all([beef, fish, sold])
    await session.commit()
    return beef, fish, sold


async def _admin_headers(db_session, tenants):  # type: ignore[no-untyped-def]
    from app.core.security import create_access_token, hash_password
    from app.models.tenant import User

    user = User(
        tenant_id=tenants["t1"].id, user_type="admin", name="店长老王",
        phone_mac="boss", password_hash=hash_password("BossPass2026!"),
        status="active", token_version=1,
    )
    db_session.add(user)
    await db_session.commit()
    token = create_access_token(
        str(user.id),
        claims={"tenant_id": tenants["t1"].id, "role": "tenant_admin", "scope": "admin", "tv": 1},
    )
    return {"X-Access-Token": token}, user


async def _device_headers(client) -> dict:  # type: ignore[no-untyped-def]
    r = await client.post("/api/v1/miniapp/auth/login", json={"code": "demo"})
    assert r.status_code == 200
    return {"X-Access-Token": r.json()["access_token"]}


async def test_customer_scan_order_and_pay(client, db_session, tenants):  # type: ignore[no-untyped-def]
    from app.models.audit import AuditLog
    from app.models.trade import Order, OrderItem
    from sqlalchemy import select

    await _seed_store(db_session, tenants["t1"].id)
    beef, fish, _sold = await _seed_menu(db_session, tenants["t1"].id)

    # 公开菜单：仅在售菜品
    menu = await client.get("/api/v1/customer/menu?store_id=1")
    assert menu.status_code == 200
    names = [i["name"] for c in menu.json()["categories"] for i in c["items"]]
    assert "招牌牛肉面" in names and "售罄小菜" not in names

    session = await client.post(
        "/api/v1/customer/session", json={"store_id": 1, "table_no": "A08"}
    )
    assert session.status_code == 200
    token = session.json()["access_token"]
    headers = {"X-Access-Token": token}

    created = await client.post(
        "/api/v1/customer/orders",
        json={"items": [{"id": beef.id, "quantity": 2}, {"id": fish.id, "quantity": 1}]},
        headers=headers,
    )
    assert created.status_code == 200, created.text
    order = created.json()
    assert order["pay_amount"] == "124.00"
    assert order["table_no"] == "A08"

    detail = await client.get(f"/api/v1/customer/orders/{order['id']}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["status"] == "placed"

    paid = await client.post(f"/api/v1/customer/orders/{order['id']}/pay", headers=headers)
    assert paid.status_code == 200 and paid.json()["status"] == "paid"
    again = await client.post(f"/api/v1/customer/orders/{order['id']}/pay", headers=headers)
    assert again.status_code == 200 and again.json()["status"] == "paid"

    db_order = (
        await db_session.execute(select(Order).where(Order.id == order["id"]))
    ).scalar_one()
    assert db_order.status == "paid" and db_order.paid_at is not None
    item_count = len(
        (await db_session.execute(select(OrderItem).where(OrderItem.order_id == db_order.id))).scalars().all()
    )
    assert item_count == 2

    audits = (
        await db_session.execute(select(AuditLog).where(AuditLog.action.in_(["order.create", "order.pay"])))
    ).scalars().all()
    assert {a.action for a in audits} == {"order.create", "order.pay"}

    # 另一桌会话看不到该订单
    other = await client.post("/api/v1/customer/session", json={"store_id": 1})
    other_headers = {"X-Access-Token": other.json()["access_token"]}
    hidden = await client.get(f"/api/v1/customer/orders/{order['id']}", headers=other_headers)
    assert hidden.status_code == 404

    # 售罄菜品直接下单被拒（先恢复在售再校验下单参数更直接：用不存在的菜品）
    bad = await client.post(
        "/api/v1/customer/orders",
        json={"items": [{"id": 99999, "quantity": 1}]},
        headers=headers,
    )
    assert bad.status_code == 400


async def test_print_receipt_with_mock_printer(client, db_session, tenants):  # type: ignore[no-untyped-def]
    from app.models.print import PrintJob
    from app.models.trade import Order, OrderItem
    from sqlalchemy import select

    await _seed_store(db_session, tenants["t1"].id)
    beef, _, _ = await _seed_menu(db_session, tenants["t1"].id)
    order = Order(
        tenant_id=tenants["t1"].id, store_id=1, platform="扫码点餐",
        platform_order_id="SC-PRINT-1", status="paid", pay_amount=56,
        pickup_type="dine_in", placed_at=datetime.now(UTC), raw={"table_no": "A08"},
    )
    db_session.add(order)
    await db_session.flush()
    db_session.add(
        OrderItem(
            tenant_id=tenants["t1"].id, order_id=order.id, menu_item_id=beef.id,
            name=beef.name, quantity=2, unit_price=28, subtotal=56,
        )
    )
    await db_session.commit()

    device = await _device_headers(client)
    # 设备令牌可打印（门店日常操作），但不能改打印机配置
    assert (
        await client.post(
            "/api/v1/miniapp/printers",
            json={"store_id": 1, "name": "前台小票机", "provider": "mock"},
            headers=device,
        )
    ).status_code == 403

    admin, _ = await _admin_headers(db_session, tenants)
    created = await client.post(
        "/api/v1/miniapp/printers",
        json={"store_id": 1, "name": "前台小票机", "provider": "mock", "sn": "MOCK-001"},
        headers=admin,
    )
    assert created.status_code == 200 and created.json()["is_default"] is True
    dup = await client.post(
        "/api/v1/miniapp/printers",
        json={"store_id": 1, "name": "前台小票机", "provider": "mock"},
        headers=admin,
    )
    assert dup.status_code == 409

    printed = await client.post(f"/api/v1/miniapp/orders/{order.id}/print", headers=device)
    assert printed.status_code == 200, printed.text
    body = printed.json()
    assert body["status"] == "printed"
    assert "招牌牛肉面" in body["content"] and "56.00" in body["content"]
    assert body["printer"] == "前台小票机"

    jobs = await client.get("/api/v1/miniapp/print-jobs?store_id=1", headers=device)
    assert jobs.status_code == 200
    assert any(j["status"] == "printed" and j["order_id"] == order.id for j in jobs.json()["items"])
    stored = (
        await db_session.execute(select(PrintJob).where(PrintJob.order_id == order.id))
    ).scalars().all()
    assert stored and stored[0].attempts == 1


async def test_mock_payment_records_payment_and_prints(client, db_session, tenants):  # type: ignore[no-untyped-def]
    from app.models.payment import Payment
    from app.models.print import PrintJob
    from app.models.trade import Order
    from sqlalchemy import select

    await _seed_store(db_session, tenants["t1"].id)
    beef, _, _ = await _seed_menu(db_session, tenants["t1"].id)
    admin, _ = await _admin_headers(db_session, tenants)
    assert (
        await client.post(
            "/api/v1/miniapp/printers",
            json={"store_id": 1, "name": "前台小票机", "provider": "mock"},
            headers=admin,
        )
    ).status_code == 200

    session = await client.post("/api/v1/customer/session", json={"store_id": 1, "table_no": "B02"})
    headers = {"X-Access-Token": session.json()["access_token"]}
    order = (
        await client.post(
            "/api/v1/customer/orders",
            json={"items": [{"id": beef.id, "quantity": 2}]},
            headers=headers,
        )
    ).json()

    # 未配置商户凭据 → 降级 mock，返回支付单号
    payment = await client.post(
        f"/api/v1/customer/orders/{order['id']}/payment",
        json={"channel": "wechat"},
        headers=headers,
    )
    assert payment.status_code == 200, payment.text
    body = payment.json()
    assert body["mock"] is True and body["amount"] == "56.00"
    out_trade_no = body["out_trade_no"]

    paid = await client.post(f"/api/v1/customer/orders/{order['id']}/pay", headers=headers)
    assert paid.status_code == 200
    assert paid.json()["status"] == "paid" and paid.json()["print"] == "printed"

    row = (
        await db_session.execute(select(Payment).where(Payment.out_trade_no == out_trade_no))
    ).scalar_one()
    assert row.status == "paid" and row.channel == "mock" and row.transaction_id
    assert (
        await db_session.execute(select(Order).where(Order.id == order["id"]))
    ).scalar_one().status == "paid"
    jobs = (
        await db_session.execute(select(PrintJob).where(PrintJob.order_id == order["id"]))
    ).scalars().all()
    assert jobs and jobs[0].status == "printed"

    # 幂等：重复模拟支付 / 重复 mock 回调都不重复生效
    assert (
        await client.post(f"/api/v1/customer/orders/{order['id']}/pay", headers=headers)
    ).status_code == 200
    replay = await client.post("/api/v1/pay/mock/notify", json={"out_trade_no": out_trade_no})
    assert replay.status_code == 200 and replay.json()["duplicated"] is True


async def test_wechat_notify_signature_and_replay(client, db_session, tenants, monkeypatch):  # type: ignore[no-untyped-def]
    import base64
    import json
    import time

    import app.service.pay_svc as pay_svc
    from app.models.payment import Payment
    from app.models.trade import Order
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    await _seed_store(db_session, tenants["t1"].id)
    order = Order(
        tenant_id=tenants["t1"].id, store_id=1, platform="扫码点餐",
        platform_order_id="SC-WX-1", order_no="SC-WX-1", status="placed",
        pay_amount=56, pickup_type="dine_in", placed_at=datetime.now(UTC),
        raw={"cid": "c1", "table_no": "A01"},
    )
    db_session.add(order)
    await db_session.flush()
    payment = Payment(
        tenant_id=tenants["t1"].id, store_id=1, order_id=order.id, channel="wechat",
        out_trade_no="P-WX-NOTIFY-1", amount=56, status="created",
    )
    db_session.add(payment)
    await db_session.commit()

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    api_v3 = "0123456789abcdef0123456789abcdef"
    monkeypatch.setattr(pay_svc.settings, "wechat_pay_platform_public_key", pub_pem)
    monkeypatch.setattr(pay_svc.settings, "wechat_pay_api_v3_key", api_v3)

    resource = {
        "out_trade_no": "P-WX-NOTIFY-1",
        "transaction_id": "4200000000201",
        "trade_state": "SUCCESS",
        "amount": {"total": 5600, "currency": "CNY"},
    }
    nonce = b"0123456789ab"
    aad = b"transaction"
    ciphertext = base64.b64encode(
        AESGCM(api_v3.encode()).encrypt(nonce, json.dumps(resource).encode(), aad)
    ).decode()
    body = json.dumps(
        {
            "id": "evt-1",
            "event_type": "TRANSACTION.SUCCESS",
            "resource": {
                "algorithm": "AEAD_AES_256_GCM",
                "ciphertext": ciphertext,
                "nonce": nonce.decode(),
                "associated_data": aad.decode(),
            },
        }
    )

    def _headers(ts: str, nonce_str: str, payload: str) -> dict:
        signature = base64.b64encode(
            key.sign(f"{ts}\n{nonce_str}\n{payload}\n".encode(), padding.PKCS1v15(), hashes.SHA256())
        ).decode()
        return {
            "Wechatpay-Timestamp": ts,
            "Wechatpay-Nonce": nonce_str,
            "Wechatpay-Signature": signature,
            "Content-Type": "application/json",
        }

    ts = str(int(time.time()))
    resp = await client.post(
        "/api/v1/pay/wechat/notify", content=body.encode(), headers=_headers(ts, "n-1", body)
    )
    assert resp.status_code == 200 and resp.json()["code"] == "SUCCESS"

    # 回调在独立会话落库：用原生 SQL 读取，绕开当前会话的身份映射快照
    from sqlalchemy import text

    row = (
        await db_session.execute(
            text("SELECT status, transaction_id FROM payments WHERE out_trade_no = :no"),
            {"no": "P-WX-NOTIFY-1"},
        )
    ).first()
    assert row is not None and row[0] == "paid" and row[1] == "4200000000201"
    order_status = (
        await db_session.execute(
            text("SELECT status FROM orders WHERE id = :id"), {"id": order.id}
        )
    ).scalar_one()
    assert order_status == "paid"

    # 重放同一回调：仍 200，但不重复处理
    replay = await client.post(
        "/api/v1/pay/wechat/notify", content=body.encode(), headers=_headers(ts, "n-2", body)
    )
    assert replay.status_code == 200

    # 篡改 body 后签名失效 → 400
    bad = await client.post(
        "/api/v1/pay/wechat/notify",
        content=(body + " ").encode(),
        headers=_headers(ts, "n-3", body),
    )
    assert bad.status_code == 400


async def test_alipay_notify_signature(client, db_session, tenants, monkeypatch):  # type: ignore[no-untyped-def]
    import base64

    import app.service.pay_svc as pay_svc
    from app.models.payment import Payment
    from app.models.trade import Order
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    await _seed_store(db_session, tenants["t1"].id)
    order = Order(
        tenant_id=tenants["t1"].id, store_id=1, platform="扫码点餐",
        platform_order_id="SC-ALI-1", order_no="SC-ALI-1", status="placed",
        pay_amount=30, pickup_type="dine_in", placed_at=datetime.now(UTC),
        raw={"cid": "c2"},
    )
    db_session.add(order)
    await db_session.flush()
    db_session.add(
        Payment(
            tenant_id=tenants["t1"].id, store_id=1, order_id=order.id, channel="alipay",
            out_trade_no="P-ALI-NOTIFY-1", amount=30, status="created",
        )
    )
    await db_session.commit()

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    monkeypatch.setattr(pay_svc.settings, "alipay_public_key", pub_pem)

    payload = {
        "app_id": "2021000000000001",
        "out_trade_no": "P-ALI-NOTIFY-1",
        "trade_no": "2026122922001",
        "trade_status": "TRADE_SUCCESS",
        "total_amount": "30.00",
    }
    content = "&".join(f"{k}={payload[k]}" for k in sorted(payload))
    signature = base64.b64encode(
        key.sign(content.encode(), padding.PKCS1v15(), hashes.SHA256())
    ).decode()
    form = {**payload, "sign_type": "RSA2", "sign": signature}

    resp = await client.post("/api/v1/pay/alipay/notify", data=form)
    assert resp.status_code == 200 and resp.text == "success"
    from sqlalchemy import text

    row = (
        await db_session.execute(
            text("SELECT status, transaction_id FROM payments WHERE out_trade_no = :no"),
            {"no": "P-ALI-NOTIFY-1"},
        )
    ).first()
    assert row is not None and row[0] == "paid" and row[1] == "2026122922001"

    # 签名错误：拒绝并返回 failure，订单不被置为已支付
    bad_form = {**form, "sign": "aW52YWxpZA=="}
    bad = await client.post("/api/v1/pay/alipay/notify", data=bad_form)
    assert bad.status_code == 400 and bad.text == "failure"


async def test_wechat_code2session_login(client, db_session, tenants, monkeypatch):  # type: ignore[no-untyped-def]
    from app.models.tenant import User
    from sqlalchemy import select

    await _seed_store(db_session, tenants["t1"].id)

    async def _fake_code2session(code: str) -> dict:
        return {"openid": "oid-demo-001", "mock": False}

    monkeypatch.setattr("app.service.wechat_svc.code2session", _fake_code2session)

    first = await client.post("/api/v1/miniapp/auth/login", json={"code": "wx-code"})
    assert first.status_code == 200, first.text
    data = first.json()
    assert data["role"] == "tenant_staff"
    assert data["stores"][0]["store_id"] == 1
    headers = {"X-Access-Token": data["access_token"]}

    user = (
        await db_session.execute(select(User).where(User.wechat_openid == "oid-demo-001"))
    ).scalar_one()
    assert user.tenant_id == tenants["t1"].id and user.status == "active"
    # 已绑定账号可直接干门店活
    assert (
        await client.get("/api/v1/miniapp/orders?store_id=1", headers=headers)
    ).status_code == 200

    second = await client.post("/api/v1/miniapp/auth/login", json={"code": "wx-code-2"})
    assert second.status_code == 200
    users = (
        await db_session.execute(select(User).where(User.wechat_openid == "oid-demo-001"))
    ).scalars().all()
    assert len(users) == 1, "同一 openid 只应绑定一个员工账号"


def test_alipay_page_pay_builds_cashier_url(monkeypatch):  # type: ignore[no-untyped-def]
    """电脑网站支付：默认标准收银台（扫码+登录付款），配置 qr_pay_mode=4 才纯二维码。"""
    import json
    import urllib.parse
    from types import SimpleNamespace

    import app.service.pay_svc as pay_svc
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()
    monkeypatch.setattr(pay_svc.settings, "alipay_app_id", "2021000000000001")
    monkeypatch.setattr(pay_svc.settings, "alipay_private_key", pem)
    monkeypatch.setattr(pay_svc.settings, "alipay_return_url", "")

    payment = SimpleNamespace(out_trade_no="P-PAGE-1", amount=68)
    order = SimpleNamespace(order_no="SC-PAGE-1", platform_order_id="SC-PAGE-1")

    monkeypatch.setattr(pay_svc.settings, "alipay_qr_pay_mode", "")
    out = pay_svc._alipay_page_pay(payment, order)
    url = out["pay_url"]
    assert "method=alipay.trade.page.pay" in url
    params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    biz = json.loads(params["biz_content"])
    assert biz["product_code"] == "FAST_INSTANT_TRADE_PAY"
    assert "qr_pay_mode" not in biz and "qrcode_width" not in biz
    assert out["out_trade_no"] == "P-PAGE-1" and "sign" in params

    monkeypatch.setattr(pay_svc.settings, "alipay_qr_pay_mode", "4")
    out_qr = pay_svc._alipay_page_pay(payment, order)
    params_qr = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(out_qr["pay_url"]).query))
    biz_qr = json.loads(params_qr["biz_content"])
    assert biz_qr["qr_pay_mode"] == "4" and biz_qr["qrcode_width"] == "240"
    assert "sign" in params_qr
