"""抖音团购回调（spec 04 §2.3/§3）。验签 SHA256(timestamp+nonce+raw_body+token)。"""

from __future__ import annotations

import hmac
import json
import time
from datetime import UTC, datetime

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.core.logging import get_logger
from app.core.security import sha256_hex

logger = get_logger("app.api.webhook.douyin")
settings = get_settings()

router = APIRouter(prefix="/webhook/douyin", tags=["webhook"])


@router.post("", summary="抖音团购评价/消息回调")
async def callback(
    request: Request,
    x_signature: str | None = Header(None, alias="X-Signature"),
) -> JSONResponse:
    body = await request.body()
    if not body:
        return JSONResponse({"code": 1, "message": "empty body"}, status_code=400)
    if not x_signature:
        return JSONResponse({"code": 1, "message": "missing signature"}, status_code=401)
    # 评审 A4/P1：secret 未配置 fail-closed；签名常量时间比较；时间戳防重放
    if not settings.douyin_app_secret:
        logger.error("抖音回调验签密钥未配置（RA_DOUYIN_APP_SECRET），拒绝服务")
        return JSONResponse({"code": 1, "message": "service unavailable"}, status_code=503)
    nonce = request.query_params.get("nonce", "")
    timestamp = request.query_params.get("timestamp", "")
    try:
        if abs(time.time() - int(timestamp or 0)) > 300:
            logger.warning("抖音回调时间戳越界")
            return JSONResponse({"code": 1, "message": "timestamp skew"}, status_code=401)
    except ValueError:
        return JSONResponse({"code": 1, "message": "bad timestamp"}, status_code=400)
    expected = sha256_hex(timestamp + nonce + body.decode("utf-8", errors="ignore") + settings.douyin_app_secret)
    if not hmac.compare_digest(x_signature.lower(), expected.lower()):
        logger.warning("抖音回调验签失败")
        return JSONResponse({"code": 1, "message": "bad signature"}, status_code=401)

    try:
        payload = json.loads(body.decode("utf-8"))
    except json.JSONDecodeError:
        return JSONResponse({"code": 1, "message": "bad payload"}, status_code=400)

    from app.core.redis import get_redis
    from app.service.session_svc import check_idempotent
    from app.tasks.queue import enqueue_session_message

    data = payload.get("data", {})
    msg_id = data.get("review_id") or data.get("order_id") or payload.get("event_id") or ""
    if not msg_id:
        return JSONResponse({"code": 0, "message": ""})
    idem = f"douyin:{msg_id}"
    if not await check_idempotent(idem, handler="douyin_callback"):
        return JSONResponse({"code": 0, "message": ""})

    event_type = payload.get("event_type", "review")
    from app.platforms.route import resolve_webhook_store

    app_id = str(payload.get("app_id") or data.get("app_id") or request.headers.get("X-App-Id") or "")
    route = await resolve_webhook_store("douyin_wm", app_id)
    if route is None:
        logger.warning("抖音回调来源账号未登记，拒绝处理", app_id=app_id[:24])
        return JSONResponse({"code": 1, "message": "unknown app"}, status_code=404)
    tenant_id, store_id = route
    await enqueue_session_message(get_redis(), {
        "msg_id": idem,
        "trace_id": f"dy-{msg_id}",
        "tenant_id": tenant_id,
        "store_id": store_id,
        "channel": "douyin",
        "event_type": event_type,
        "customer": {"customer_hash": ""},
        "content": {"text": data.get("comment"), "structured": data},
        "platform_msg_id": str(msg_id),
        "received_at": datetime.now(UTC).isoformat(),
        "attempt": 1,
        "priority": "core",
    })
    return JSONResponse({"code": 0, "message": ""})
