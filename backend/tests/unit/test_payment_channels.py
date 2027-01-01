"""支付渠道扩展：支付宝小程序登录/支付、微信 Native 扫码收款/小程序 JSAPI 会话、主动查单。"""

from __future__ import annotations

from collections.abc import AsyncIterator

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
    session.add(beef)
    await session.commit()
    return beef


async def _create_order(client, headers: dict, menu_id: int) -> dict:  # type: ignore[no-untyped-def]
    resp = await client.post(
        "/api/v1/customer/orders",
        json={"items": [{"id": menu_id, "quantity": 2}]},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _payment_row(db_session, out_trade_no: str):  # type: ignore[no-untyped-def]
    from sqlalchemy import text

    return (
        await db_session.execute(
            text("SELECT status, channel, payer_openid, transaction_id FROM payments WHERE out_trade_no = :no"),
            {"no": out_trade_no},
        )
    ).first()


async def _order_status(db_session, order_id: int):  # type: ignore[no-untyped-def]
    from sqlalchemy import text

    return (
        await db_session.execute(
            text("SELECT status FROM orders WHERE id = :id"), {"id": order_id}
        )
    ).scalar_one()


async def test_alipay_mini_login_trade_create_and_confirm(
    client, db_session, tenants, monkeypatch
):  # type: ignore[no-untyped-def]
    import app.service.pay_svc as pay_svc
    from sqlalchemy import text

    await _seed_store(db_session, tenants["t1"].id)
    menu = await _seed_menu(db_session, tenants["t1"].id)

    async def _fake_oauth(code: str) -> dict:
        return {"user_id": "2088102199990001", "access_token": "ali-token"}

    monkeypatch.setattr(pay_svc, "alipay_ready", lambda: True)
    monkeypatch.setattr(pay_svc, "alipay_oauth_token", _fake_oauth)
    monkeypatch.setattr(pay_svc.settings, "alipay_pay_mode", "mini")

    # 支付宝小程序登录：authCode → user_id → 顾客会话（带 alipay_user_id claim）
    login = await client.post(
        "/api/v1/customer/alipay/session",
        json={"store_id": 1, "table_no": "A01", "auth_code": "ali-auth-code"},
    )
    assert login.status_code == 200, login.text
    body = login.json()
    assert body["alipay_user_id"] == "2088102199990001" and body["mock"] is False
    headers = {"X-Access-Token": body["access_token"]}

    order = await _create_order(client, headers, menu.id)

    captured: dict = {}

    async def _fake_trade_create(payment, order_, buyer_id: str) -> dict:
        captured["buyer_id"] = buyer_id
        captured["out_trade_no"] = payment.out_trade_no
        captured["amount"] = str(payment.amount)
        return {"trade_no": "2026123022001000001", "out_trade_no": payment.out_trade_no}

    monkeypatch.setattr(pay_svc, "_alipay_trade_create", _fake_trade_create)

    # 不传 buyer_id：由服务端从顾客会话 claim 自动带入
    pay = await client.post(
        f"/api/v1/customer/orders/{order['id']}/payment",
        json={"channel": "alipay"},
        headers=headers,
    )
    assert pay.status_code == 200, pay.text
    p = pay.json()
    assert p["mock"] is False and p["mode"] == "mini"
    assert p["trade_no"] == "2026123022001000001"
    assert captured["buyer_id"] == "2088102199990001"
    assert captured["amount"] == "56.00"

    row = await _payment_row(db_session, p["out_trade_no"])
    assert row is not None and row[0] == "created" and row[1] == "alipay"
    assert row[2] == "2088102199990001"

    # 主动查单：alipay.trade.query 返回 TRADE_SUCCESS → 幂等落库 paid
    async def _fake_query(out_trade_no: str) -> dict:
        assert out_trade_no == p["out_trade_no"]
        return {
            "trade_status": "TRADE_SUCCESS",
            "trade_no": "2026123022001000001",
            "total_amount": "56.00",
        }

    monkeypatch.setattr(pay_svc, "alipay_query", _fake_query)
    confirm = await client.post(
        f"/api/v1/customer/orders/{order['id']}/payment/confirm", headers=headers
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["status"] == "paid"

    row = await _payment_row(db_session, p["out_trade_no"])
    assert row is not None and row[0] == "paid" and row[3] == "2026123022001000001"
    assert await _order_status(db_session, order["id"]) == "paid"

    again = await client.post(
        f"/api/v1/customer/orders/{order['id']}/payment/confirm", headers=headers
    )
    assert again.status_code == 200 and again.json()["status"] == "paid"

    # 支付成功后不可再次发起支付
    paid = await client.post(
        f"/api/v1/customer/orders/{order['id']}/payment", json={"channel": "alipay"}, headers=headers
    )
    assert paid.status_code == 200 and paid.json()["status"] == "paid"

    audits = (
        await db_session.execute(
            text("SELECT count(*) FROM audit_logs WHERE action = 'order.pay' AND resource_id = :id"),
            {"id": order["id"]},
        )
    ).scalar_one()
    assert audits == 1, "重复确认不应重复写审计"


async def test_wechat_customer_session_native_and_jsapi(
    client, db_session, tenants, monkeypatch
):  # type: ignore[no-untyped-def]
    import app.service.pay_svc as pay_svc
    from app.service import wechat_svc

    await _seed_store(db_session, tenants["t1"].id)
    menu = await _seed_menu(db_session, tenants["t1"].id)

    async def _fake_code2session(code: str) -> dict:
        return {"openid": "wx-oid-customer-1", "mock": False}

    monkeypatch.setattr(wechat_svc, "code2session", _fake_code2session)
    login = await client.post(
        "/api/v1/customer/wechat/session",
        json={"store_id": 1, "table_no": "B02", "code": "wx-code-1"},
    )
    assert login.status_code == 200, login.text
    headers = {"X-Access-Token": login.json()["access_token"]}

    monkeypatch.setattr(pay_svc, "wechat_pay_ready", lambda: True)

    # --- Native 扫码收款（H5 展示二维码） ---
    monkeypatch.setattr(pay_svc.settings, "wechat_pay_mode", "native")
    native_calls: list[dict] = []

    async def _fake_native(payment, order) -> dict:
        native_calls.append({"out_trade_no": payment.out_trade_no, "amount": str(payment.amount)})
        return {
            "code_url": "weixin://wxpay/bizpayurl?pr=test123",
            "qr_data_uri": "data:image/png;base64,AAAA",
        }

    monkeypatch.setattr(pay_svc, "_wechat_native_params", _fake_native)

    order = await _create_order(client, headers, menu.id)
    pay = await client.post(
        f"/api/v1/customer/orders/{order['id']}/payment", json={"channel": "wechat"}, headers=headers
    )
    assert pay.status_code == 200, pay.text
    p = pay.json()
    assert p["mock"] is False and p["mode"] == "native"
    assert p["code_url"].startswith("weixin://") and p["qr_data_uri"].startswith("data:image/png")
    assert native_calls and native_calls[0]["out_trade_no"] == p["out_trade_no"]
    assert native_calls[0]["amount"] == "56.00"

    # 主动查单：微信返回 SUCCESS → 落库 paid
    async def _fake_wechat_query(out_trade_no: str) -> dict:
        assert out_trade_no == p["out_trade_no"]
        return {
            "trade_state": "SUCCESS",
            "transaction_id": "420000000020261230",
            "amount": {"total": 5600},
        }

    monkeypatch.setattr(pay_svc, "wechat_query", _fake_wechat_query)
    confirm = await client.post(
        f"/api/v1/customer/orders/{order['id']}/payment/confirm", headers=headers
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["status"] == "paid"
    row = await _payment_row(db_session, p["out_trade_no"])
    assert row is not None and row[0] == "paid" and row[3] == "420000000020261230"

    # --- JSAPI（微信小程序内）：openid 由顾客会话自动带入 ---
    monkeypatch.setattr(pay_svc.settings, "wechat_pay_mode", "jsapi")
    jsapi_calls: list[str] = []

    async def _fake_jsapi(payment, order_, openid: str) -> dict:
        jsapi_calls.append(openid)
        return {"appId": "wx-test", "package": "prepay_id=wx-prepay-1", "paySign": "sig"}

    monkeypatch.setattr(pay_svc, "_wechat_jsapi_params", _fake_jsapi)

    order2 = await _create_order(client, headers, menu.id)
    pay2 = await client.post(
        f"/api/v1/customer/orders/{order2['id']}/payment",
        json={"channel": "wechat"},
        headers=headers,
    )
    assert pay2.status_code == 200, pay2.text
    p2 = pay2.json()
    assert p2["mode"] == "jsapi" and p2["pay_params"]["package"] == "prepay_id=wx-prepay-1"
    assert jsapi_calls == ["wx-oid-customer-1"]


async def test_alipay_confirm_without_payment_returns_400(client, db_session, tenants):  # type: ignore[no-untyped-def]
    await _seed_store(db_session, tenants["t1"].id)
    menu = await _seed_menu(db_session, tenants["t1"].id)
    session = await client.post("/api/v1/customer/session", json={"store_id": 1})
    headers = {"X-Access-Token": session.json()["access_token"]}
    order = await _create_order(client, headers, menu.id)
    resp = await client.post(
        f"/api/v1/customer/orders/{order['id']}/payment/confirm", headers=headers
    )
    assert resp.status_code == 400 and "支付单" in resp.json()["detail"]


def test_wechat_native_signature_header(monkeypatch):  # type: ignore[no-untyped-def]
    import base64

    import app.service.pay_svc as pay_svc
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()
    monkeypatch.setattr(pay_svc.settings, "wechat_pay_mchid", "1900000001")
    monkeypatch.setattr(pay_svc.settings, "wechat_pay_serial_no", "SERIAL001")
    monkeypatch.setattr(pay_svc.settings, "wechat_pay_private_key", pem)

    body = '{"out_trade_no":"P-1"}'
    headers = pay_svc._wechat_auth_headers("POST", pay_svc.WECHAT_NATIVE_PATH, body)
    auth = headers["Authorization"]
    assert auth.startswith("WECHATPAY2-SHA256-RSA2048 ")
    attrs = dict(
        part.strip().split("=", 1)
        for part in auth[len("WECHATPAY2-SHA256-RSA2048 ") :].split(",")
    )
    attrs = {k: v.strip('"') for k, v in attrs.items()}
    assert attrs["mchid"] == "1900000001" and attrs["serial_no"] == "SERIAL001"
    message = (
        f"POST\n{pay_svc.WECHAT_NATIVE_PATH}\n{attrs['timestamp']}\n{attrs['nonce_str']}\n{body}\n"
    )
    key.public_key().verify(
        base64.b64decode(attrs["signature"]),
        message.encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_qr_data_uri_png():  # type: ignore[no-untyped-def]
    import app.service.pay_svc as pay_svc

    uri = pay_svc._qr_data_uri("weixin://wxpay/bizpayurl?pr=demo")
    assert uri.startswith("data:image/png;base64,")
    assert len(uri) > 200


def test_decode_json_handles_gbk_and_utf8():  # type: ignore[no-untyped-def]
    """支付宝网关可能返回 GBK 编码，httpx resp.json() 会按 UTF-8 解码失败。"""
    from types import SimpleNamespace

    import app.service.pay_svc as pay_svc

    gbk = SimpleNamespace(content='{"msg":"业务处理失败"}'.encode("gb18030"))
    assert pay_svc._decode_json(gbk)["msg"] == "业务处理失败"

    utf8 = SimpleNamespace(content='{"msg":"成功"}'.encode())
    assert pay_svc._decode_json(utf8)["msg"] == "成功"

    bad = SimpleNamespace(content=b"not json")
    assert pay_svc._decode_json(bad) == {}


async def test_alipay_trade_create_biz_content(monkeypatch):  # type: ignore[no-untyped-def]
    import json
    from types import SimpleNamespace

    import app.service.pay_svc as pay_svc

    captured: dict = {}

    async def _fake_post(method: str, params: dict, response_key: str):  # type: ignore[no-untyped-def]
        captured["method"] = method
        captured["params"] = params
        captured["response_key"] = response_key
        return {"code": "10000", "trade_no": "2026TRADE001"}, {}

    monkeypatch.setattr(pay_svc, "_alipay_post", _fake_post)
    payment = SimpleNamespace(out_trade_no="P-MINI-1", amount=56)
    order = SimpleNamespace(order_no="SC-MINI-1", platform_order_id="SC-MINI-1")
    out = await pay_svc._alipay_trade_create(payment, order, "2088102199990001")
    assert out == {"trade_no": "2026TRADE001", "out_trade_no": "P-MINI-1"}
    assert captured["method"] == "alipay.trade.create"
    biz = json.loads(captured["params"]["biz_content"])
    assert biz["buyer_id"] == "2088102199990001"
    assert biz["total_amount"] == "56.00" and biz["out_trade_no"] == "P-MINI-1"


async def test_alipay_mini_user_fallback_and_error(monkeypatch):  # type: ignore[no-untyped-def]
    import app.service.pay_svc as pay_svc

    monkeypatch.setattr(pay_svc, "alipay_ready", lambda: False)
    monkeypatch.setattr(pay_svc.settings, "env", "dev")
    ident = await pay_svc.alipay_mini_user("auth-code")
    assert ident["mock"] is True and ident["user_id"].startswith("mock_")

    monkeypatch.setattr(pay_svc.settings, "env", "prod")
    try:
        await pay_svc.alipay_mini_user("auth-code")
        raise AssertionError("生产未配置凭据应抛错")
    except RuntimeError as exc:
        assert "未配置支付宝小程序" in str(exc)


async def test_alipay_precreate_and_pending_confirm(client, db_session, tenants, monkeypatch):  # type: ignore[no-untyped-def]
    import app.service.pay_svc as pay_svc

    await _seed_store(db_session, tenants["t1"].id)
    menu = await _seed_menu(db_session, tenants["t1"].id)

    monkeypatch.setattr(pay_svc, "alipay_ready", lambda: True)
    monkeypatch.setattr(pay_svc.settings, "alipay_pay_mode", "precreate")

    async def _fake_precreate(payment, order) -> dict:
        return {"qr_code": "https://qr.alipay.com/demo", "out_trade_no": payment.out_trade_no}

    monkeypatch.setattr(pay_svc, "_alipay_precreate", _fake_precreate)

    session = await client.post("/api/v1/customer/session", json={"store_id": 1})
    headers = {"X-Access-Token": session.json()["access_token"]}
    order = await _create_order(client, headers, menu.id)
    pay = await client.post(
        f"/api/v1/customer/orders/{order['id']}/payment",
        json={"channel": "alipay"},
        headers=headers,
    )
    assert pay.status_code == 200, pay.text
    p = pay.json()
    assert p["qr_code"] == "https://qr.alipay.com/demo"
    assert p["qr_data_uri"].startswith("data:image/png;base64,")

    async def _query_wait(out_trade_no: str) -> dict:
        return {"trade_status": "WAIT_BUYER_PAY", "out_trade_no": out_trade_no}

    monkeypatch.setattr(pay_svc, "alipay_query", _query_wait)
    confirm = await client.post(
        f"/api/v1/customer/orders/{order['id']}/payment/confirm", headers=headers
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["status"] == "pending"
    assert await _order_status(db_session, order["id"]) == "placed"


async def test_alipay_form_post_utf8_charset(monkeypatch):  # type: ignore[no-untyped-def]
    """含中文的 biz_content 走 POST 时必须声明 charset=utf-8，避免网关 Latin-1 解码导致验签失败。"""
    import json
    import urllib.parse
    from types import SimpleNamespace

    import app.service.pay_svc as pay_svc
    import httpx

    captured: dict = {}

    class _Resp:
        content = json.dumps(
            {
                "alipay_trade_create_response": {"code": "10000"},
                "alipay_trade_precreate_response": {"code": "10000", "qr_code": "https://qr/demo"},
            }
        ).encode("utf-8")

    class _Client:
        def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        async def __aenter__(self):  # type: ignore[no-untyped-def]
            return self

        async def __aexit__(self, *args) -> None:  # type: ignore[no-untyped-def]
            return None

        async def post(self, url, content=None, headers=None, data=None):  # type: ignore[no-untyped-def]
            captured.update({"url": url, "content": content, "headers": headers, "data": data})
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    monkeypatch.setattr(pay_svc, "_alipay_sign", lambda params: "SIGN_BASE64")

    biz = json.dumps({"subject": "A001 餐费"}, ensure_ascii=False, separators=(",", ":"))
    node, _ = await pay_svc._alipay_post("alipay.trade.create", {"biz_content": biz}, "alipay_trade_create_response")
    assert node["code"] == "10000"
    assert captured["data"] is None
    assert captured["headers"]["Content-Type"] == "application/x-www-form-urlencoded; charset=utf-8"
    form = urllib.parse.parse_qs(captured["content"].decode("utf-8"))
    assert json.loads(form["biz_content"][0])["subject"] == "A001 餐费"
    assert form["sign"] == ["SIGN_BASE64"]

    payment = SimpleNamespace(out_trade_no="P1", amount=0.01)
    order = SimpleNamespace(order_no="SC1", platform_order_id="SC1")
    pre = await pay_svc._alipay_precreate(payment, order)
    assert pre["qr_code"] == "https://qr/demo"
    biz2 = json.loads(urllib.parse.parse_qs(captured["content"].decode("utf-8"))["biz_content"][0])
    assert biz2["subject"] == "SC1 餐费"


async def test_alipay_refund_success_and_error(monkeypatch):  # type: ignore[no-untyped-def]
    import json

    import app.service.pay_svc as pay_svc

    captured: dict = {}

    async def _fake_post(method: str, params: dict, response_key: str):  # type: ignore[no-untyped-def]
        captured.update({"method": method, "params": params, "response_key": response_key})
        return (
            {
                "code": "10000",
                "trade_no": "2027010122001415400509245493",
                "out_trade_no": "P-REFUND-1",
                "fund_change": "Y",
                "gmt_refund_pay": "2027-01-01 20:00:00",
            },
            {},
        )

    monkeypatch.setattr(pay_svc, "_alipay_post", _fake_post)
    out = await pay_svc.alipay_refund(
        "P-REFUND-1", 0.01, refund_reason="测试退款", out_request_no="RF_FIXED_1"
    )
    assert out["fund_change"] == "Y" and out["trade_no"] == "2027010122001415400509245493"
    assert out["out_request_no"] == "RF_FIXED_1"
    assert captured["method"] == "alipay.trade.refund"
    assert captured["response_key"] == "alipay_trade_refund_response"
    biz = json.loads(captured["params"]["biz_content"])
    assert biz == {
        "out_trade_no": "P-REFUND-1",
        "refund_amount": "0.01",
        "out_request_no": "RF_FIXED_1",
        "refund_reason": "测试退款",
    }

    async def _fail_post(method: str, params: dict, response_key: str):  # type: ignore[no-untyped-def]
        return {"code": "40004", "sub_code": "ACQ.TRADE_HAS_CLOSE", "sub_msg": "交易已经关闭"}, {}

    monkeypatch.setattr(pay_svc, "_alipay_post", _fail_post)
    import pytest

    with pytest.raises(RuntimeError, match="交易已经关闭"):
        await pay_svc.alipay_refund("P-REFUND-1", "0.01")
