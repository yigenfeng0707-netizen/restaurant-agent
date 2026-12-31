"""美团外卖回调（spec 04 §2.2/§3）。验签 HMAC-SHA256 + Base64，5s 内 ACK。"""

from __future__ import annotations

import hmac
import json
import time
from datetime import UTC, datetime

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.core.logging import get_logger
from app.core.security import hmac_sha256_base64

logger = get_logger("app.api.webhook.meituan")
settings = get_settings()

router = APIRouter(prefix="/webhook/meituan", tags=["webhook"])


@router.post("", summary="美团订单/评价/消息回调")
async def callback(
    request: Request,
    x_sign: str | None = Header(None, alias="X-Sign"),
    x_app_id: str | None = Header(None, alias="X-App-Id"),
) -> JSONResponse:
    body = await request.body()
    if not x_sign:
        return JSONResponse({"code": 1, "message": "missing sign"}, status_code=401)
    # 评审 A4：secret 未配置时 fail-closed（空密钥的 HMAC 任何人可算）
    if not settings.meituan_app_secret:
        logger.error("美团回调验签密钥未配置（RA_MEITUAN_APP_SECRET），拒绝服务")
        return JSONResponse({"code": 1, "message": "service unavailable"}, status_code=503)
    # 时间戳防重放（偏差 > 300s 拒绝）
    try:
        payload = json.loads(body.decode("utf-8"))
    except json.JSONDecodeError:
        return JSONResponse({"code": 1, "message": "bad payload"}, status_code=400)
    ts = payload.get("timestamp") or 0
    try:
        if abs(time.time() - int(ts)) > 300:
            logger.warning("美团回调时间戳越界")
            return JSONResponse({"code": 1, "message": "timestamp skew"}, status_code=401)
    except (TypeError, ValueError):
        return JSONResponse({"code": 1, "message": "bad timestamp"}, status_code=400)

    expected = hmac_sha256_base64(settings.meituan_app_secret, body)
    if not hmac.compare_digest(x_sign, expected):
        logger.warning("美团回调验签失败")
        return JSONResponse({"code": 1, "message": "bad sign"}, status_code=401)

    # 幂等 + 入队（与微信同构；订单/评价类事件写统一库由适配器解析）
    from app.core.redis import get_redis
    from app.service.session_svc import check_idempotent
    from app.tasks.queue import enqueue_session_message

    msg_id = payload.get("msg_id") or payload.get("order_id") or payload.get("review_id") or ""
    if not msg_id:
        return JSONResponse({"code": 0, "message": "ok"})
    idem = f"meituan:{msg_id}"
    if not await check_idempotent(idem, handler="meituan_callback"):
        return JSONResponse({"code": 0, "message": "ok"})  # 重复投递：ACK

    event_type = payload.get("event_type", "order_new")
    from app.platforms.route import resolve_webhook_store

    app_id = x_app_id or str(payload.get("app_id") or "")
    route = await resolve_webhook_store("meituan", app_id)
    if route is None:
        logger.warning("美团回调来源账号未登记，拒绝处理", app_id=app_id[:24])
        return JSONResponse({"code": 1, "message": "unknown app"}, status_code=404)
    tenant_id, store_id = route
    await enqueue_session_message(get_redis(), {
        "msg_id": idem,
        "trace_id": f"mt-{msg_id}",
        "tenant_id": tenant_id,
        "store_id": store_id,
        "channel": "meituan",
        "event_type": event_type,
        "customer": {"customer_hash": ""},
        "content": {"text": None, "structured": payload.get("data", {})},
        "platform_msg_id": str(msg_id),
        "received_at": datetime.now(UTC).isoformat(),
        "attempt": 1,
        "priority": "core",
    })
    return JSONResponse({"code": 0, "message": "ok"})
