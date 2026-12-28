"""微信小程序登录：code2session 换取 openid。

- 配置了 RA_WECHAT_MINI_APPID / RA_WECHAT_MINI_SECRET 时走真实微信接口；
- 未配置时：非生产返回 mock openid（供演示/联调，保持设备级登录体验），
  生产直接报错（避免用假 openid 绕过微信身份校验）；
- session_key 只在服务端使用，绝不返回给客户端。
"""

from __future__ import annotations

import hashlib

from app.config import get_settings
from app.core.logging import get_logger

logger = get_logger("app.service.wechat")

WECHAT_CODE2SESSION_URL = "https://api.weixin.qq.com/sns/jscode2session"


async def code2session(code: str) -> dict:
    """返回 {openid, session_key?, mock}；失败抛 RuntimeError（由 API 层映射 401/503）。"""
    settings = get_settings()
    appid = settings.wechat_mini_appid.strip()
    secret = settings.wechat_mini_secret.strip()
    if not appid or not secret:
        if settings.is_prod:
            raise RuntimeError("未配置微信小程序 AppID/Secret，无法进行小程序登录")
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()[:20]
        return {"openid": f"mock_{digest}", "mock": True}

    import httpx

    params = {
        "appid": appid,
        "secret": secret,
        "js_code": code,
        "grant_type": "authorization_code",
    }
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(WECHAT_CODE2SESSION_URL, params=params)
        data = resp.json()
    except Exception as exc:
        logger.warning("code2session 调用异常", error=str(exc))
        raise RuntimeError("微信登录服务暂不可用，请稍后重试") from exc

    if data.get("errcode"):
        logger.warning("code2session 返回错误", errcode=data.get("errcode"), errmsg=data.get("errmsg"))
        raise RuntimeError(f"微信登录失败（{data.get('errcode')}）")
    openid = str(data.get("openid") or "")
    if not openid:
        raise RuntimeError("微信登录失败：未返回 openid")
    return {"openid": openid, "session_key": data.get("session_key") or "", "mock": False}


__all__ = ["code2session"]
