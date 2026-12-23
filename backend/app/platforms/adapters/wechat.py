"""微信公众号适配器（spec 04 §2.1）。

- 验签复用 `app.core.security.verify_wechat_signature`（字典序排序 + sha1）。
- XML 解析（xml.etree）：text/image/voice/event 归一为 UnifiedMessage；
  FromUserName(openid) 仅入内存字段，落库一律 customer_hash。
- access_token 双级缓存（Redis -> DB 凭证表），SETNX 锁防并发刷新。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.config import get_settings
from app.core.logging import get_logger
from app.core.redis import get_redis
from app.core.security import verify_wechat_signature
from app.platforms.adapters.base import (
    TenantContext,
    customer_hash,
    header_get,
)
from app.platforms.creds import CredentialVault
from app.platforms.models import (
    Channel,
    CredentialData,
    Customer,
    MessageContent,
    RawRef,
    UnifiedMessage,
    UnifiedOrder,
)

logger = get_logger(__name__)
settings = get_settings()

WECHAT_API = "https://api.weixin.qq.com"
SHANGHAI = ZoneInfo("Asia/Shanghai")

_MSG_TYPE_MAP: dict[str, str] = {
    "text": "text",
    "image": "image",
    "voice": "voice",
    "video": "video",
    "shortvideo": "video",
}


class WechatOfficialAdapter:
    """微信公众号（订阅号/服务号）适配器。channel=wechat_official。"""

    channel = Channel.WECHAT_OFFICIAL

    def __init__(self, vault: CredentialVault | None = None) -> None:
        self._vault = vault
        self._http_timeout = settings.platform_http_timeout_sec

    # ---- 验签 ----

    def verify_callback_signature(
        self,
        token: str,
        timestamp: str,
        nonce: str,
        signature: str,
        echostr: str | None = None,
    ) -> bool:
        """GET /wx/callback 服务器配置校验：[token,timestamp,nonce] 字典序 -> sha1 比对。

        echostr 非空时为服务器配置校验场景，接入层原样返回 echostr 即可（本处仅判定合法性）。
        """
        return verify_wechat_signature(token, timestamp, nonce, signature)

    def decrypt_msg(
        self,
        encrypt_type: str,
        msg_signature: str,
        timestamp: str,
        nonce: str,
        post_data: str,
        encoding_aes_key: bytes,
        token: str | None = None,
    ) -> str:
        """安全模式/兼容模式解密：AES-CBC-256 + sha1 签名校验。明文模式直接返回 post_data。

        encoding_aes_key 为 43 位 base64（需在末尾补 '=' 解码为 32 字节密钥）。
        """
        if encrypt_type not in ("aes", "safe"):
            # 明文模式
            return post_data

        # 兼容模式/安全模式：报文为含 <Encrypt> 节点的 XML
        try:
            root = ET.fromstring(post_data)
            encrypted = root.findtext("Encrypt") or ""
        except ET.ParseError:
            encrypted = post_data.strip()

        # 签名校验：sorted([token, timestamp, nonce, encrypted]) -> sha1
        if token:
            parts = sorted([token, timestamp, nonce, encrypted])
            digest = hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()
            if not hmac.compare_digest(digest, msg_signature):
                raise ValueError("微信消息体签名校验失败")

        key = base64.b64decode(encoding_aes_key + "=" if isinstance(encoding_aes_key, str) else encoding_aes_key)
        raw = base64.b64decode(encrypted)
        cipher = Cipher(algorithms.AES(key), modes.CBC(b"\x00" * 16))
        decryptor = cipher.decryptor()
        plain = decryptor.update(raw) + decryptor.finalize()
        pad_len = plain[-1]
        plain = plain[:-pad_len]
        # 明文格式：16 字节随机串 + 4 字节大端消息长度 + 消息体 + appid
        msg_len = int.from_bytes(plain[16:20], "big")
        return plain[20 : 20 + msg_len].decode("utf-8")

    async def verify_callback(self, ctx: TenantContext, body: bytes, headers: dict) -> bool:
        """POST 回调验签入口。headers 为查询参数与请求头的合并字典。"""
        token = settings.wechat_token or (ctx.credential.app_secret if ctx.credential else "") or ""
        timestamp = header_get(headers, "timestamp", "x-wx-timestamp") or ""
        nonce = header_get(headers, "nonce", "x-wx-nonce") or ""
        signature = header_get(headers, "signature", "msg_signature", "x-wx-signature") or ""
        if not (timestamp and nonce and signature):
            logger.warning("微信回调缺少验签字段", channel=ctx.channel.value)
            return False
        return self.verify_callback_signature(token, timestamp, nonce, signature)

    # ---- 消息解析 ----

    def parse_message(self, xml: str, tenant_id: int = 0, platform_shop_id: str = "") -> UnifiedMessage:
        """解析微信回调 XML 为 UnifiedMessage。

        - MsgId -> platform_msg_id；CreateTime（秒）-> occurred_at（UTC）。
        - FromUserName(openid) 仅保留在内存字段 platform_customer_id，落库用 customer_hash。
        - event 类型：subscribe -> FOLLOW，unsubscribe -> UNFOLLOW；EventKey(场景)入 ext。
        """
        root = ET.fromstring(xml)
        msg_type = (root.findtext("MsgType") or "raw").lower()
        from_user = root.findtext("FromUserName") or ""
        to_user = root.findtext("ToUserName") or ""
        create_time = root.findtext("CreateTime")
        msg_id = root.findtext("MsgId") or f"{from_user}:{create_time or int(time.time())}"

        now = datetime.now(timezone.utc)
        if create_time and create_time.isdigit():
            occurred_at = datetime.fromtimestamp(int(create_time), tz=timezone.utc)
        else:
            occurred_at = now

        content = MessageContent(msg_type="raw")
        event_type = None

        if msg_type in _MSG_TYPE_MAP:
            content = MessageContent(
                msg_type=_MSG_TYPE_MAP[msg_type],
                text=root.findtext("Content"),
                media_url=root.findtext("PicUrl") or root.findtext("MediaId"),
                ext={"lang": "zh"} if msg_type == "text" else {},
            )
            event_type = "msg"
        elif msg_type == "event":
            event = (root.findtext("Event") or "").lower()
            event_key = root.findtext("EventKey") or ""
            content = MessageContent(
                msg_type="event",
                ext={"event_detail": {"action": event, "scene": event_key}},
            )
            if event == "subscribe":
                event_type = "follow"
            elif event == "unsubscribe":
                event_type = "unfollow"
            else:
                event_type = "msg"
        else:
            content = MessageContent(msg_type="raw", text=None, ext={"raw_type": msg_type})
            event_type = "msg"

        customer = Customer(
            customer_hash=customer_hash(tenant_id, self.channel, from_user),
            platform_customer_id=from_user,  # 仅内存/缓存，不落库
            nickname=None,
        )

        return UnifiedMessage(
            msg_id=f"{self.channel.value}:{msg_id}",
            tenant_id=tenant_id,
            store_id=0,  # 由接入层按 to_user 映射门店后回填
            channel=self.channel,
            event_type=event_type,  # type: ignore[arg-type]
            platform_msg_id=msg_id,
            platform_shop_id=platform_shop_id or to_user,
            customer=customer,
            content=content,
            occurred_at=occurred_at,
            received_at=now,
            raw_ref=RawRef(
                storage="db",
                key=xml[:64],  # 接入层落库后替换为 raw_messages 主键
                signature=hashlib.sha256(xml.encode("utf-8")).hexdigest(),
            ),
            metadata={"msg_type": msg_type, "to_user": to_user},
        )

    async def parse(
        self, ctx: TenantContext, body: bytes, headers: dict
    ) -> list[UnifiedMessage] | list[UnifiedOrder]:
        """接入层 parse 入口：解密（如需）后解析为统一消息。"""
        text = body.decode("utf-8", errors="replace")
        encrypt_type = (header_get(headers, "encrypt_type") or "").lower()
        msg_signature = header_get(headers, "msg_signature") or ""
        timestamp = header_get(headers, "timestamp") or ""
        nonce = header_get(headers, "nonce") or ""
        if encrypt_type in ("aes", "safe"):
            if not settings.wechat_aes_key:
                raise ValueError("安全模式回调需要配置 wechat_aes_key")
            text = self.decrypt_msg(
                encrypt_type,
                msg_signature,
                timestamp,
                nonce,
                text,
                settings.wechat_aes_key,
                token=settings.wechat_token or None,
            )
        msg = self.parse_message(text, tenant_id=ctx.tenant_id, platform_shop_id=ctx.platform_shop_id)
        msg.store_id = ctx.store_id
        return [msg]

    # ---- 被动回复与客服消息 ----

    def build_passive_reply(self, in_msg: UnifiedMessage, text: str) -> str:
        """组装被动回复 XML（5 秒内同步返回）：ToUserName/FromUserName 对调、MsgType=text。"""
        to_user = in_msg.customer.platform_customer_id or in_msg.customer.customer_hash
        from_user = in_msg.metadata.get("to_user") or in_msg.platform_shop_id
        create_time = int(time.time())

        def cdata(value: str) -> str:
            # 评审 P1：内容含 "]]>" 会破坏 CDATA 结构（注入/回复失败），分段转义
            return "<![CDATA[" + value.replace("]]>", "]]]]><![CDATA[>") + "]]>"

        return (
            "<xml>"
            f"<ToUserName>{cdata(to_user)}</ToUserName>"
            f"<FromUserName>{cdata(from_user)}</FromUserName>"
            f"<CreateTime>{create_time}</CreateTime>"
            "<MsgType><![CDATA[text]]></MsgType>"
            f"<Content>{cdata(text)}</Content>"
            "</xml>"
        )

    async def send_custom_message(self, accesstoken: str, openid: str, msg: MessageContent) -> str:
        """POST /cgi-bin/message/custom/send：被动回复超时后的补发通道，返回平台 msgid。"""
        payload: dict = {"touser": openid}
        if msg.msg_type == "text":
            payload["msgtype"] = "text"
            payload["text"] = {"content": msg.text or ""}
        elif msg.msg_type == "image":
            payload["msgtype"] = "image"
            payload["image"] = {"media_id": msg.media_oss_key or msg.media_url or ""}
        else:
            payload["msgtype"] = "text"
            payload["text"] = {"content": msg.text or "[暂不支持的消息类型]"}

        async with httpx.AsyncClient(timeout=self._http_timeout) as client:
            resp = await client.post(
                f"{WECHAT_API}/cgi-bin/message/custom/send",
                params={"access_token": accesstoken},
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
        if data.get("errcode"):
            raise RuntimeError(f"微信客服消息下发失败: {data}")
        return str(data.get("msgid") or "")

    async def send_template_message(
        self,
        accesstoken: str,
        openid: str,
        template_id: str,
        data: dict,
        miniprogram: dict | None = None,
    ) -> str:
        """模板消息：每日简报 / 差评预警。data 键 first/keyword1-4/remark，内容经护栏过滤。"""
        payload: dict = {
            "touser": openid,
            "template_id": template_id,
            "data": data,
        }
        if miniprogram:
            payload["miniprogram"] = miniprogram
        async with httpx.AsyncClient(timeout=self._http_timeout) as client:
            resp = await client.post(
                f"{WECHAT_API}/cgi-bin/message/template/send",
                params={"access_token": accesstoken},
                json=payload,
            )
            resp.raise_for_status()
            result = resp.json()
        if result.get("errcode"):
            raise RuntimeError(f"微信模板消息下发失败: {result}")
        return str(result.get("msgid") or "")

    async def send(self, ctx: TenantContext, target: Customer, content: MessageContent) -> str:
        """协议方法：主动下发客服消息。"""
        token = await self.get_access_token(ctx)
        openid = target.platform_customer_id or ""
        if not openid:
            raise ValueError("微信下发缺少 openid（platform_customer_id 仅存在内存/缓存）")
        return await self.send_custom_message(token, openid, content)

    # ---- access_token 管理 ----

    def _redis_key(self, tenant_id: int) -> tuple[str, str]:
        return f"wechat:at:{tenant_id}", f"wechat:at:lock:{tenant_id}"

    async def _fetch_token(self, ctx: TenantContext) -> str:
        """调用 /cgi-bin/token 获取 access_token，写 Redis 再落 DB。"""
        cred = ctx.credential or CredentialData(
            app_id=settings.wechat_appid, app_secret=settings.wechat_secret
        )
        if not (cred.app_id and cred.app_secret):
            raise ValueError("微信凭证缺失：app_id/app_secret 未配置")
        async with httpx.AsyncClient(timeout=self._http_timeout) as client:
            resp = await client.get(
                f"{WECHAT_API}/cgi-bin/token",
                params={"grant_type": "client_credential", "appid": cred.app_id, "secret": cred.app_secret},
            )
            resp.raise_for_status()
            data = resp.json()
        if "access_token" not in data:
            raise RuntimeError(f"微信 access_token 获取失败: {data}")
        token = data["access_token"]
        expires_in = int(data.get("expires_in") or 7200)
        redis = get_redis()
        key, _ = self._redis_key(ctx.tenant_id)
        await redis.set(key, token, ex=max(expires_in - 300, 60))

        # 落 DB 凭证表（密文）
        if self._vault is not None and ctx.credential is not None:
            from datetime import timedelta

            cred.access_token = token
            cred.expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
            await self._vault.put(ctx.tenant_id, ctx.store_id, self.channel, cred)
        logger.info("微信 access_token 已刷新", tenant_id=ctx.tenant_id)
        return token

    async def get_access_token(self, ctx: TenantContext) -> str:
        """双级缓存：Redis(key=wechat:at:{tenant_id},TTL=expires_in-300) -> DB -> 远端。

        并发刷新用 SETNX 锁 wechat:at:lock:{tenant_id}（10s）。
        """
        redis = get_redis()
        key, lock_key = self._redis_key(ctx.tenant_id)
        cached = await redis.get(key)
        if cached:
            return str(cached)

        # DB 层兜底
        if self._vault is not None:
            cred = await self._vault.get(ctx.tenant_id, ctx.store_id, self.channel)
            if cred and cred.access_token and cred.expires_at:
                if cred.expires_at > datetime.now(timezone.utc):
                    return cred.access_token

        acquired = await redis.set(lock_key, "1", nx=True, ex=10)
        if acquired:
            try:
                return await self._fetch_token(ctx)
            finally:
                await redis.delete(lock_key)

        # 未抢到锁：等待其他刷新者写入，最多 4s
        for _ in range(20):
            await asyncio.sleep(0.2)
            cached = await redis.get(key)
            if cached:
                return str(cached)
        # 锁持有者异常未写回，自我兜底强制刷新
        logger.warning("微信 access_token 锁等待超时，强制刷新", tenant_id=ctx.tenant_id)
        return await self._fetch_token(ctx)

    async def refresh_access_token(self, ctx: TenantContext) -> None:
        """强制刷新：先写 Redis 再落 DB，记录刷新时间戳。"""
        await self._fetch_token(ctx)

    # ---- 探针 ----

    async def health_probe(self, ctx: TenantContext) -> bool:
        """健康探针：校验 access_token 可用性（调 /cgi-bin/getcallbackip 轻量接口）。"""
        try:
            token = await self.get_access_token(ctx)
            async with httpx.AsyncClient(timeout=self._http_timeout) as client:
                resp = await client.get(
                    f"{WECHAT_API}/cgi-bin/getcallbackip", params={"access_token": token}
                )
                return resp.status_code == 200 and resp.json().get("errcode", 0) == 0
        except Exception as exc:  # noqa: BLE001
            logger.warning("微信健康探针失败", tenant_id=ctx.tenant_id, error=str(exc))
            return False
