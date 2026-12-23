"""触达编排服务（spec 01 §2.3 notify_svc；方案 5.6/9.3 配额）。"""

from __future__ import annotations

from app.config import get_settings
from app.core.logging import get_logger
from app.core.redis import get_redis

logger = get_logger("app.service.notify")
settings = get_settings()

# 触达配额（方案 9.3）：微信模板消息 200 条/店/日，短信 20 条/店/日
WECHAT_TPL_DAILY = 200
SMS_DAILY = 20


async def _left_today(store_id: int, channel: str, limit: int) -> int:
    redis = get_redis()
    from datetime import date

    key = f"ra:notify:{store_id}:{channel}:{date.today().isoformat()}"
    used = int(await redis.get(key) or 0)
    return max(0, limit - used)


async def _incr(store_id: int, channel: str) -> None:
    redis = get_redis()
    from datetime import date

    key = f"ra:notify:{store_id}:{channel}:{date.today().isoformat()}"
    pipe = redis.pipeline()
    pipe.incr(key)
    pipe.expire(key, 86400)
    await pipe.execute()


async def send_template_message(
    store_id: int, openid: str, template_id: str, data: dict, miniprogram: dict | None = None
) -> bool:
    """微信模板消息推送（简报/预警/差评提醒）。配额内才发送。"""
    if await _left_today(store_id, "wechat_tpl", WECHAT_TPL_DAILY) <= 0:
        logger.warning("模板消息触达配额已用尽", store_id=store_id)
        return False
    # 真实下发由 platforms 适配器注入（避免 service 反向依赖 platforms）
    sender = _tpl_sender.get("sender")
    if sender is None:
        logger.info("模板消息发送（dev 无适配器，仅记录）", store_id=store_id, template_id=template_id)
        await _incr(store_id, "wechat_tpl")
        return True
    ok = await sender(store_id, openid, template_id, data, miniprogram)
    if ok:
        await _incr(store_id, "wechat_tpl")
    return ok


async def send_sms(store_id: int, phone_enc: str, content: str) -> bool:
    """短信：仅用于微信触达失败的关键预警（单价 0.045 元/条）。"""
    if await _left_today(store_id, "sms", SMS_DAILY) <= 0:
        return False
    await _incr(store_id, "sms")
    logger.info("短信发送（占位实现，接入短信服务商后替换）", store_id=store_id)
    return True


# 注入点：webhook 接入层在启动时设置真实发送器
_tpl_sender: dict = {}
