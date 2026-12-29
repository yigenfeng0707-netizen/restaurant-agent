"""支付服务：微信支付 V3（JSAPI）/ 支付宝当面付 / mock 演示。

设计：
- 支付单（payments）与订单解耦：out_trade_no 全局唯一，回调按它幂等更新；
- 未配置商户凭据时，非生产环境降级 mock（前端走「模拟支付」），生产直接报错；
- 回调验签/解密在服务层完成（微信平台公钥 + APIv3 密钥；支付宝公钥 RSA2）；
- 支付成功即置订单 paid，并自动补打小票（复用 print_svc，失败不影响支付结果）。
"""

from __future__ import annotations

import base64
import json
import secrets
import time
import urllib.parse
from datetime import UTC, datetime

from app.config import get_settings
from app.core.logging import get_logger

logger = get_logger("app.service.pay")
settings = get_settings()

WECHAT_API_BASE = "https://api.mch.weixin.qq.com"
WECHAT_JSAPI_PATH = "/v3/pay/transactions/jsapi"
NOTIFY_TOLERANCE_SEC = 300


def _pem(value: str | None) -> str:
    return (value or "").replace("\\n", "\n").strip()


def wechat_pay_ready() -> bool:
    return all(
        [
            settings.wechat_pay_mchid,
            settings.wechat_pay_serial_no,
            settings.wechat_pay_private_key,
            settings.wechat_pay_api_v3_key,
            settings.wechat_mini_appid,
        ]
    )


def alipay_ready() -> bool:
    return all([settings.alipay_app_id, settings.alipay_private_key, settings.alipay_public_key])


def _rsa_sign(private_key: str, message: str) -> str:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    key = serialization.load_pem_private_key(_pem(private_key).encode(), password=None)
    signature = key.sign(message.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(signature).decode()


def _rsa_verify(public_key: str, message: str, signature_b64: str) -> bool:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    try:
        key = serialization.load_pem_public_key(_pem(public_key).encode())
        key.verify(
            base64.b64decode(signature_b64),
            message.encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return True
    except Exception:
        return False


def _aes_gcm_decrypt(api_v3_key: str, nonce: str, ciphertext: str, aad: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    aesgcm = AESGCM(api_v3_key.encode())
    plain = aesgcm.decrypt(
        nonce.encode(), base64.b64decode(ciphertext), aad.encode() if aad else None
    )
    return plain.decode("utf-8")


# ---------- 微信支付 ----------


async def _wechat_jsapi_params(payment, order, openid: str) -> dict:
    import httpx

    body = json.dumps(
        {
            "appid": settings.wechat_mini_appid,
            "mchid": settings.wechat_pay_mchid,
            "description": f"{order.order_no or order.platform_order_id} 餐费",
            "out_trade_no": payment.out_trade_no,
            "notify_url": settings.wechat_pay_notify_url,
            "amount": {
                "total": round(float(payment.amount) * 100),
                "currency": "CNY",
            },
            "payer": {"openid": openid},
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    timestamp = str(int(time.time()))
    nonce = secrets.token_hex(16)
    message = f"POST\n{WECHAT_JSAPI_PATH}\n{timestamp}\n{nonce}\n{body}\n"
    authorization = (
        'WECHATPAY2-SHA256-RSA2048 '
        f'mchid="{settings.wechat_pay_mchid}",'
        f'nonce_str="{nonce}",timestamp="{timestamp}",'
        f'serial_no="{settings.wechat_pay_serial_no}",'
        f'signature="{_rsa_sign(settings.wechat_pay_private_key, message)}"'
    )
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            WECHAT_API_BASE + WECHAT_JSAPI_PATH,
            content=body.encode("utf-8"),
            headers={
                "Authorization": authorization,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
    data = resp.json()
    if resp.status_code >= 400 or "prepay_id" not in data:
        raise RuntimeError(
            f"微信下单失败：{data.get('code') or resp.status_code} {data.get('message') or ''}".strip()
        )
    prepay_id = data["prepay_id"]
    ts = str(int(time.time()))
    nonce2 = secrets.token_hex(16)
    package = f"prepay_id={prepay_id}"
    pay_sign = _rsa_sign(
        settings.wechat_pay_private_key,
        f"{settings.wechat_mini_appid}\n{ts}\n{nonce2}\n{package}\n",
    )
    return {
        "appId": settings.wechat_mini_appid,
        "timeStamp": ts,
        "nonceStr": nonce2,
        "package": package,
        "signType": "RSA",
        "paySign": pay_sign,
    }


def verify_wechat_notify(headers: dict, body: bytes) -> dict:
    """验签（平台公钥）并解密 resource，返回交易对象。"""
    timestamp = str(headers.get("wechatpay-timestamp") or "")
    nonce = str(headers.get("wechatpay-nonce") or "")
    signature = str(headers.get("wechatpay-signature") or "")
    if not (timestamp and nonce and signature):
        raise ValueError("缺少微信支付签名头")
    if abs(int(time.time()) - int(timestamp)) > NOTIFY_TOLERANCE_SEC:
        raise ValueError("回调时间戳过期")
    if not settings.wechat_pay_platform_public_key:
        raise ValueError("未配置微信支付平台公钥，无法验签")
    message = f"{timestamp}\n{nonce}\n{body.decode('utf-8')}\n"
    if not _rsa_verify(settings.wechat_pay_platform_public_key, message, signature):
        raise ValueError("微信支付回调签名校验失败")
    data = json.loads(body)
    resource = data.get("resource") or {}
    if resource.get("algorithm") != "AEAD_AES_256_GCM":
        raise ValueError("不支持的加密算法")
    raw = _aes_gcm_decrypt(
        settings.wechat_pay_api_v3_key,
        resource.get("nonce", ""),
        resource.get("ciphertext", ""),
        resource.get("associated_data", ""),
    )
    return json.loads(raw)


# ---------- 支付宝当面付 ----------


def _alipay_sign(params: dict) -> str:
    content = "&".join(f"{k}={params[k]}" for k in sorted(params) if params[k] not in (None, ""))
    return _rsa_sign(settings.alipay_private_key, content)


async def _alipay_precreate(payment, order) -> dict:
    import httpx

    biz = json.dumps(
        {
            "out_trade_no": payment.out_trade_no,
            "total_amount": f"{float(payment.amount):.2f}",
            "subject": f"{order.order_no or order.platform_order_id} 餐费",
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    params = {
        "app_id": settings.alipay_app_id,
        "method": "alipay.trade.precreate",
        "format": "JSON",
        "charset": "utf-8",
        "sign_type": "RSA2",
        "timestamp": datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"),
        "version": "1.0",
        "notify_url": settings.alipay_notify_url,
        "biz_content": biz,
    }
    params["sign"] = _alipay_sign(params)
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(settings.alipay_gateway, data=params)
    node = (resp.json() or {}).get("alipay_trade_precreate_response") or {}
    if node.get("code") != "10000":
        raise RuntimeError(f"支付宝下单失败：{node.get('sub_msg') or node.get('msg') or '未知错误'}")
    return {"qr_code": node.get("qr_code"), "out_trade_no": payment.out_trade_no}


def _alipay_page_pay(payment, order) -> dict:
    """电脑网站支付：返回签名后的收银台跳转地址（收银台自带扫码）。

    适用于未签约「当面付」但有「电脑网站支付」的商户；qr_pay_mode=4 让收银台
    直接展示订单码，用户用支付宝扫码即可完成支付。
    """
    biz = json.dumps(
        {
            "out_trade_no": payment.out_trade_no,
            "total_amount": f"{float(payment.amount):.2f}",
            "subject": f"{order.order_no or order.platform_order_id} 餐费",
            "product_code": "FAST_INSTANT_TRADE_PAY",
            "qr_pay_mode": "4",
            "qrcode_width": "240",
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    params = {
        "app_id": settings.alipay_app_id,
        "method": "alipay.trade.page.pay",
        "format": "JSON",
        "charset": "utf-8",
        "sign_type": "RSA2",
        "timestamp": datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"),
        "version": "1.0",
        "notify_url": settings.alipay_notify_url,
        "biz_content": biz,
    }
    if settings.alipay_return_url:
        params["return_url"] = settings.alipay_return_url
    params["sign"] = _alipay_sign(params)
    query = "&".join(f"{k}={urllib.parse.quote(str(v), safe='')}" for k, v in params.items())
    return {"pay_url": f"{settings.alipay_gateway}?{query}", "out_trade_no": payment.out_trade_no}


def verify_alipay_notify(form: dict) -> dict:
    signature = str(form.get("sign") or "")
    if not signature:
        raise ValueError("缺少 sign")
    payload = {k: v for k, v in form.items() if k not in ("sign", "sign_type")}
    content = "&".join(f"{k}={payload[k]}" for k in sorted(payload) if payload[k] not in (None, ""))
    if not settings.alipay_public_key:
        raise ValueError("未配置支付宝公钥，无法验签")
    if not _rsa_verify(settings.alipay_public_key, content, signature):
        raise ValueError("支付宝回调签名校验失败")
    return form


# ---------- 支付单生命周期 ----------


def _new_out_trade_no() -> str:
    return f"P{datetime.now(UTC):%y%m%d%H%M%S}{secrets.token_hex(3).upper()}"


async def create_payment(
    order_id: int, *, tenant_id: int, channel: str, openid: str | None = None
) -> dict:
    """创建支付单并返回前端拉起支付所需参数。"""
    from sqlalchemy import select

    from app.core.tenant import TenantContext, set_tenant_context
    from app.db.session import AsyncSessionFactory
    from app.models.payment import Payment
    from app.models.trade import Order

    if channel not in {"wechat", "alipay", "mock"}:
        raise ValueError("channel 仅支持 wechat / alipay / mock")

    async with AsyncSessionFactory() as session:
        order = (
            await session.scalars(
                select(Order).where(Order.id == order_id, Order.tenant_id == tenant_id)
            )
        ).first()
        if order is None:
            raise ValueError("订单不存在")
        set_tenant_context(TenantContext(tenant_id=int(tenant_id), role="staff"))
        if order.status == "paid":
            return {"status": "paid", "channel": channel, "order_id": order.id}
        if order.status != "placed":
            raise ValueError("当前订单状态不可支付")

        # 渠道未配置：非生产降级 mock，生产直接报错（避免假支付）
        if channel == "wechat" and not wechat_pay_ready():
            if settings.is_prod:
                raise RuntimeError("微信支付未配置（商户号/证书/APIv3 密钥）")
            channel = "mock"
        if channel == "alipay" and not alipay_ready():
            if settings.is_prod:
                raise RuntimeError("支付宝未配置（app_id/应用私钥/支付宝公钥）")
            channel = "mock"

        payment = Payment(
            tenant_id=tenant_id,
            store_id=order.store_id,
            order_id=order.id,
            channel=channel,
            out_trade_no=_new_out_trade_no(),
            amount=order.pay_amount,
            status="created",
            payer_openid=openid,
        )
        session.add(payment)
        await session.commit()
        snapshot = {
            "payment_id": payment.id,
            "order_id": order.id,
            "channel": channel,
            "out_trade_no": payment.out_trade_no,
            "amount": f"{float(payment.amount):.2f}",
        }

    if channel == "mock":
        return {**snapshot, "mock": True}

    try:
        if channel == "wechat":
            if not openid:
                raise RuntimeError("缺少微信 openid：请在微信小程序内登录后支付")
            pay_params = await _wechat_jsapi_params_for(payment_id=snapshot["payment_id"], openid=openid)
            return {**snapshot, "mock": False, "pay_params": pay_params}
        qr = await _alipay_precreate_for(payment_id=snapshot["payment_id"])
        if qr.get("pay_url"):
            return {**snapshot, "mock": False, "pay_url": qr["pay_url"]}
        return {**snapshot, "mock": False, "qr_code": qr.get("qr_code")}
    except Exception as exc:
        await _mark_failed(snapshot["payment_id"], str(exc))
        raise RuntimeError(str(exc)) from exc


async def _load_payment(payment_id: int):
    from app.db.session import AsyncSessionFactory
    from app.models.payment import Payment
    from app.models.trade import Order

    async with AsyncSessionFactory() as session:
        payment = await session.get(Payment, payment_id)
        if payment is None:
            raise ValueError("支付单不存在")
        order = await session.get(Order, payment.order_id)
        if order is None:
            raise ValueError("订单不存在")
    return payment, order


async def _wechat_jsapi_params_for(payment_id: int, openid: str) -> dict:
    payment, order = await _load_payment(payment_id)
    return await _wechat_jsapi_params(payment, order, openid)


async def _alipay_precreate_for(payment_id: int) -> dict:
    """按商户签约情况出码：当面付出 qr_code，电脑网站支付出 pay_url。"""
    payment, order = await _load_payment(payment_id)
    if settings.alipay_pay_mode == "page":
        return _alipay_page_pay(payment, order)
    return await _alipay_precreate(payment, order)


async def _mark_failed(payment_id: int, error: str) -> None:
    from app.core.tenant import TenantContext, set_tenant_context
    from app.db.session import AsyncSessionFactory
    from app.models.payment import Payment

    async with AsyncSessionFactory() as session:
        payment = await session.get(Payment, payment_id)
        if payment is not None:
            set_tenant_context(TenantContext(tenant_id=int(payment.tenant_id), role="staff"))
            payment.status = "failed"
            payment.last_error = error[:500]
            await session.commit()


async def mark_paid(
    out_trade_no: str,
    *,
    transaction_id: str | None = None,
    amount: float | None = None,
    channel: str | None = None,
) -> dict:
    """回调/模拟支付落库：幂等置 paid、订单置 paid、写审计并补打小票。"""
    from sqlalchemy import select

    from app.core.tenant import TenantContext, set_tenant_context
    from app.db.session import AsyncSessionFactory
    from app.models.payment import Payment
    from app.models.trade import Order
    from app.service.audit_svc import write_audit

    async with AsyncSessionFactory() as session:
        payment = (
            await session.scalars(select(Payment).where(Payment.out_trade_no == out_trade_no))
        ).first()
        if payment is None:
            raise ValueError("支付单不存在")
        # 公开回调没有登录态：显式建立租户上下文，满足多租户写入校验
        set_tenant_context(TenantContext(tenant_id=int(payment.tenant_id), role="staff"))
        if channel and payment.channel not in {channel, "mock"}:
            raise ValueError("支付渠道不匹配")
        if amount is not None and abs(float(payment.amount) - float(amount)) > 0.009:
            raise ValueError("支付金额与订单不一致")
        if payment.status == "paid":
            return {
                "status": "paid",
                "duplicated": True,
                "order_id": payment.order_id,
                "payment_id": payment.id,
            }

        now = datetime.now(UTC)
        payment.status = "paid"
        payment.paid_at = now
        if transaction_id:
            payment.transaction_id = transaction_id
        order = (
            await session.scalars(
                select(Order).where(Order.id == payment.order_id, Order.tenant_id == payment.tenant_id)
            )
        ).first()
        if order is not None and order.status in {"placed"}:
            order.status = "paid"
            order.paid_at = now
        order_id, tenant_id, store_id = payment.order_id, payment.tenant_id, payment.store_id
        payment_id = payment.id
        await session.commit()

    await write_audit(
        action="order.pay",
        resource="order",
        actor_id=None,
        actor_type="system",
        tenant_id=tenant_id,
        resource_id=order_id,
        detail={"order_no": out_trade_no, "result": "paid"},
    )
    printed = None
    try:
        from app.service.print_svc import enqueue_order_receipt

        job = await enqueue_order_receipt(order_id, tenant_id=tenant_id, store_id=store_id)
        printed = job.get("status")
    except Exception as exc:  # 小票失败不影响支付
        logger.warning("支付成功后打印小票失败", order_id=order_id, error=str(exc))
    return {
        "status": "paid",
        "duplicated": False,
        "order_id": order_id,
        "payment_id": payment_id,
        "print": printed,
    }


async def mock_pay(order_id: int, *, tenant_id: int) -> dict:
    """演示支付：复用/新建 mock 支付单并直接置 paid。"""
    from sqlalchemy import select

    from app.core.tenant import TenantContext, set_tenant_context
    from app.db.session import AsyncSessionFactory
    from app.models.payment import Payment
    from app.models.trade import Order

    async with AsyncSessionFactory() as session:
        order = (
            await session.scalars(
                select(Order).where(Order.id == order_id, Order.tenant_id == tenant_id)
            )
        ).first()
        if order is None:
            raise ValueError("订单不存在")
        set_tenant_context(TenantContext(tenant_id=int(tenant_id), role="staff"))
        payment = (
            await session.scalars(
                select(Payment).where(
                    Payment.order_id == order.id, Payment.channel == "mock"
                )
            )
        ).first()
        if payment is None:
            payment = Payment(
                tenant_id=tenant_id,
                store_id=order.store_id,
                order_id=order.id,
                channel="mock",
                out_trade_no=_new_out_trade_no(),
                amount=order.pay_amount,
                status="created",
            )
            session.add(payment)
            await session.flush()
        out_trade_no = payment.out_trade_no
        await session.commit()

    return await mark_paid(out_trade_no, transaction_id=f"MOCK{secrets.token_hex(6).upper()}")


__all__ = [
    "alipay_ready",
    "create_payment",
    "mark_paid",
    "mock_pay",
    "verify_alipay_notify",
    "verify_wechat_notify",
    "wechat_pay_ready",
]
