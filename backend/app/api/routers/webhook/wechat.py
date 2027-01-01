"""微信公众号回调（spec 04 §2.1/§3）。

主流程：验签 → 幂等 → 解析为统一模型 → 写消息表 → 投会话队列 → 5 秒内 ACK（策略 A）。
异步处理完成后由 worker 经客服消息补发。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse

from app.config import get_settings
from app.core.logging import get_logger
from app.core.security import verify_wechat_signature
from app.service.session_svc import (
    check_idempotent,
    customer_hash,
    get_or_create_session,
    save_inbound_message,
)

logger = get_logger("app.api.webhook.wechat")
settings = get_settings()

router = APIRouter(prefix="/webhook/wechat", tags=["webhook"])


def _wechat_token_ready() -> bool:
    """评审 A4：token 未配置时验签 fail-closed（空 token 的 sha1 任何人可算）。"""
    if not settings.wechat_token:
        logger.error("微信回调验签密钥未配置（RA_WECHAT_TOKEN），拒绝服务")
        return False
    return True


@router.get("", response_class=PlainTextResponse, summary="微信服务器配置校验（echostr）")
async def verify(signature: str, timestamp: str, nonce: str, echostr: str) -> str:
    if not _wechat_token_ready() or not verify_wechat_signature(
        settings.wechat_token, timestamp, nonce, signature
    ):
        logger.warning("微信配置校验验签失败")
        return PlainTextResponse("invalid signature", status_code=401)  # type: ignore[return-value]
    return echostr


@router.post("", response_class=PlainTextResponse, summary="微信消息/事件回调")
async def message(request: Request) -> str:
    query = request.query_params
    signature = query.get("signature", "")
    timestamp = query.get("timestamp", "")
    nonce = query.get("nonce", "")
    if not _wechat_token_ready() or not verify_wechat_signature(
        settings.wechat_token, timestamp, nonce, signature
    ):
        logger.warning("微信回调验签失败")
        return PlainTextResponse("invalid signature", status_code=401)  # type: ignore[return-value]

    body = await request.body()
    xml_text = body.decode("utf-8", errors="ignore")
    parsed = _parse_xml(xml_text)
    if parsed is None:
        return ""  # 无法解析：ACK（不丢失，原始报文留档）

    msg_type = parsed.get("MsgType", "text")
    event = parsed.get("Event")
    if msg_type == "event" and event == "subscribe":
        return _ack_event(parsed, "FOLLOW")
    if msg_type == "event" and event == "unsubscribe":
        return _ack_event(parsed, "UNFOLLOW")
    return await _handle_text(parsed)


def _ack_event(parsed: dict, event_name: str) -> str:
    """事件类：记录后直接 ACK。"""
    logger.info("微信事件回调", event=event_name, from_user=parsed.get("FromUserName", "")[:8])
    return ""


async def _handle_text(parsed: dict) -> str:
    from app.core.redis import get_redis
    from app.tasks.queue import enqueue_session_message

    route = await _route_store(parsed.get("ToUserName", ""))
    if route is None:
        logger.warning("微信回调来源账号未登记，拒绝处理", to_user=parsed.get("ToUserName", "")[:24])
        return PlainTextResponse("unknown account", status_code=404)  # type: ignore[return-value]
    tenant_id, store_id = route
    platform_msg_id = parsed.get("MsgId", "")
    if not platform_msg_id:
        return ""

    # 限流闸口（验签后、幂等前）：顾客滑窗 + 租户 QPS（spec 06 Q1）
    from app.api.routers.webhook.ratelimit import check_callback_rate_limit

    limited = await check_callback_rate_limit(tenant_id, store_id, parsed.get("FromUserName", ""))
    if limited is not None:
        return limited  # type: ignore[return-value]

    idem = f"wechat_mp:{platform_msg_id}"
    if not await check_idempotent(idem, handler="wechat_msg"):
        return ""  # 重复投递：ACK

    openid = parsed.get("FromUserName", "")
    ch = customer_hash(tenant_id, "wechat_mp", openid, _customer_salt())
    sess = await get_or_create_session(tenant_id, store_id, "wechat_mp", ch)
    content = parsed.get("Content", "")
    row = await save_inbound_message(
        tenant_id=tenant_id,
        store_id=store_id,
        session_id=sess.id,
        customer_id=sess.customer_id,
        platform="wechat_mp",
        platform_message_id=platform_msg_id,
        content_type="text",
        content=content,
    )
    if row is not None:
        await enqueue_session_message(get_redis(), {
            "msg_id": idem,
            "message_id": row.id,  # 评审 E2E：编排层 AgentReply 落库需要 DB 主键
            "session_id": sess.id,  # 多轮会话键（同一会话跨消息稳定，不再回退 msg_id）
            "session_key": f"sess-{sess.id}",
            "trace_id": f"wx-{platform_msg_id}",
            "tenant_id": tenant_id,
            "store_id": store_id,
            "channel": "wechat_mp",
            "event_type": "msg",
            "customer": {"customer_hash": ch, "openid": openid},  # openid 仅内存/队列流转，不落库
            "content": {"text": content},
            "platform_msg_id": platform_msg_id,
            "received_at": datetime.now(UTC).isoformat(),
            "attempt": 1,
            "priority": "core",
        })
    # 策略 A：立即 ACK 空串，异步处理后客服消息补发
    return ""


async def _route_store(to_user: str) -> tuple[int, int] | None:
    """按接收方账号（ToUserName = 公众号原始 ID）路由到租户/门店。

    查 platform_accounts(platform='wechat_mp', app_id=ToUserName)；未登记时非生产回退 (1,1)，
    生产 fail-closed 返回 None。
    """
    from app.platforms.route import resolve_webhook_store

    return await resolve_webhook_store("wechat_mp", to_user)


def _customer_salt() -> str:
    return settings.jwt_secret


def _parse_xml(xml_text: str) -> dict | None:
    """解析微信 XML 报文（明文模式；兼容模式解密见适配器）。"""
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    return {child.tag: child.text or "" for child in root}


@router.get("/ping", summary="webhook 自检")
async def ping() -> dict:
    return {"ok": True, "ts": int(time.time())}
