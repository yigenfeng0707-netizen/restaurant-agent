"""抖音团购适配器（spec 04 §2.3）。

- 回调验签：SHA256(timestamp + nonce + raw_body + token) 与 header X-Signature 比对。
- 团购评价分页拉取（毫秒时间戳游标）。
- 评价自动回复：差评（rating<=3）仅生成话术建议+人工确认；中好评自动回复需门店开关。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from app.config import get_settings
from app.core.logging import get_logger
from app.core.security import sha256_hex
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

BASE_URL = "https://open.douyin.com"
SHANGHAI = ZoneInfo("Asia/Shanghai")
PAGE_SIZE = 20
# 抖音评价回复时效（小时），超时记录不回放
REPLY_MAX_AGE_HOURS = 72


def _utc(value: str | int | datetime) -> datetime:
    """毫秒时间戳 / ISO 字符串 / datetime -> UTC datetime。"""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, int):
        dt = datetime.fromtimestamp(value / 1000, tz=UTC)
    elif str(value).isdigit():
        dt = datetime.fromtimestamp(int(str(value)) / 1000, tz=UTC)
    else:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI)
    return dt.astimezone(UTC)


def _seed_reviews() -> list[dict]:
    """抖音团购种子评价（dev/mock 联调用）。"""
    now = datetime.now(UTC)
    return [
        {
            "review_id": "dy_seed_001",
            "rating": 1,
            "content": "团购券到店不让用，服务态度差。",
            "reply_state": "pending",
            "tags": ["服务态度"],
            "create_time": int((now - timedelta(minutes=6)).timestamp() * 1000),
            "uid": "sec_uid_001",
            "order_id": "dy_order_001",
        },
        {
            "review_id": "dy_seed_002",
            "rating": 4,
            "content": "双人套餐划算，菜品新鲜。",
            "reply_state": "pending",
            "tags": ["性价比"],
            "create_time": int((now - timedelta(minutes=40)).timestamp() * 1000),
            "uid": "sec_uid_002",
            "order_id": "dy_order_002",
        },
    ]


class DouyinAdapter:
    """抖音团购适配器。channel=douyin。"""

    channel = Channel.DOUYIN

    def __init__(self, vault: CredentialVault | None = None, mock: bool | None = None) -> None:
        self._vault = vault
        if mock is None:
            mock = settings.env == "dev" and not (settings.douyin_app_id and settings.douyin_app_secret)
        self.mock = mock
        self._http_timeout = settings.platform_http_timeout_sec

    # ---- 验签 ----

    def verify_signature(self, token: str, timestamp: str, nonce: str, raw_body: bytes, signature: str) -> bool:
        """SHA256(timestamp + nonce + raw_body + token) 与回调签名比对。"""
        raw = f"{timestamp}{nonce}{raw_body.decode('utf-8', errors='replace')}{token}"
        expected = sha256_hex(raw)
        return expected == signature

    async def verify_callback(self, ctx: TenantContext, body: bytes, headers: dict) -> bool:
        signature = header_get(headers, "x-signature", "x-sign") or ""
        timestamp = header_get(headers, "timestamp", "x-tt-timestamp") or ""
        nonce = header_get(headers, "nonce", "x-tt-nonce") or ""
        if not (signature and timestamp and nonce):
            return False
        token = (ctx.credential.app_secret if ctx.credential else None) or settings.douyin_app_secret
        if not token:
            return False
        return self.verify_signature(token, timestamp, nonce, body, signature)

    # ---- 评价拉取 ----

    async def fetch_group_reviews(
        self, ctx: TenantContext, since: datetime, max_pages: int = 20
    ) -> list[UnifiedMessage]:
        """团购评价分页拉取（millis 时间戳游标），映射 review_ext.rating/review_id/reply_state。"""
        since_utc = since if since.tzinfo else since.replace(tzinfo=UTC)
        cursor = int(since_utc.timestamp() * 1000)
        reviews: list[dict] = []

        if self.mock:
            for rv in _seed_reviews():
                if rv["create_time"] >= cursor:
                    reviews.append(rv)
        else:
            for _ in range(max_pages):
                page, next_cursor, has_more = await self._fetch_review_page(ctx, cursor)
                reviews.extend(page)
                if not has_more or next_cursor <= cursor:
                    break
                cursor = next_cursor

        messages: list[UnifiedMessage] = []
        now = datetime.now(UTC)
        for rv in reviews:
            messages.append(
                UnifiedMessage(
                    msg_id=f"{self.channel.value}:{rv['review_id']}",
                    tenant_id=ctx.tenant_id,
                    store_id=ctx.store_id,
                    channel=self.channel,
                    event_type="review",
                    platform_msg_id=str(rv["review_id"]),
                    platform_shop_id=ctx.platform_shop_id,
                    customer=Customer(
                        customer_hash=customer_hash(
                            ctx.tenant_id, self.channel, str(rv.get("uid") or rv["review_id"])
                        ),
                        platform_customer_id=str(rv.get("uid") or ""),
                    ),
                    content=MessageContent(
                        msg_type="text",
                        text=rv.get("content"),
                        ext={
                            "rating": int(rv["rating"]),
                            "review_id": str(rv["review_id"]),
                            "order_ref": rv.get("order_id"),
                            "reply_state": rv.get("reply_state", "pending"),
                            "tags": rv.get("tags", []),
                        },
                    ),
                    occurred_at=_utc(rv["create_time"]),
                    received_at=now,
                    raw_ref=RawRef(storage="db", key=str(rv["review_id"]), signature=""),
                )
            )
        return messages

    async def _fetch_review_page(self, ctx: TenantContext, cursor_ms: int) -> tuple[list[dict], int, bool]:
        """单页拉取：返回 (评价列表, 下一页游标, 是否还有更多)。"""
        cred = ctx.credential or CredentialData(
            app_id=settings.douyin_app_id, app_secret=settings.douyin_app_secret
        )
        if not cred.access_token:
            raise ValueError("抖音凭证缺失：access_token 未获取")
        params = {"cursor": cursor_ms, "count": PAGE_SIZE}
        async with httpx.AsyncClient(timeout=self._http_timeout) as client:
            resp = await client.get(
                f"{BASE_URL}/api/v1/reviews",
                params=params,
                headers={"access-token": cred.access_token},
            )
            resp.raise_for_status()
            data = resp.json().get("data", {})
        return data.get("list", []), int(data.get("next_cursor", 0)), bool(data.get("has_more"))

    # ---- 评价回复 ----

    async def reply_review(
        self, ctx: TenantContext, review_id: str, text: str, rating: int | None = None
    ) -> str:
        """评价自动回复（spec 04 §2.3）。

        - 差评（rating<=3）：默认仅生成话术建议 + 人工确认，不下发。
        - 中好评：需门店开启 review_auto_reply 开关才自动回复。
        - 返回值：已回复时为平台回复 ID；人工确认场景返回 'manual:{review_id}'。
        """
        if rating is None:
            rating = await self._get_review_rating(ctx, review_id)

        if rating <= 3:
            # 差评：不自动回复，生成话术建议并走人工确认队列
            suggestion = self._build_bad_review_suggestion(rating)
            logger.info(
                "差评进入人工确认",
                tenant_id=ctx.tenant_id,
                review_id=review_id,
                rating=rating,
            )
            return f"manual:{review_id}:{suggestion}"

        if not ctx.review_auto_reply:
            logger.info("中好评自动回复未开启，跳过", tenant_id=ctx.tenant_id, review_id=review_id)
            return f"skipped:{review_id}"

        return await self._post_review_reply(ctx, review_id, text)

    async def publish_review_reply(self, ctx: TenantContext, review_id: str, text: str) -> str:
        """店长人工确认后的评价回复发布：差评/自动回复开关不再拦截。"""
        return await self._post_review_reply(ctx, review_id, text)

    def _build_bad_review_suggestion(self, rating: int) -> str:
        """差评话术建议（仅人工确认用，不下发顾客）。"""
        return (
            f"【差评处理建议 {rating} 星】建议门店电话回访致歉，核实问题后给出补救方案；"
            "回复话术参考：感谢您的反馈，非常抱歉给您带来不好的体验，店长已核实并整改，"
            "下次到店赠送一份饮品，希望能再给我们一次机会。"
        )

    async def _get_review_rating(self, ctx: TenantContext, review_id: str) -> int:
        """从评价数据中查评分（mock 走种子，真实走分页拉取命中即返回）。"""
        if self.mock:
            for rv in _seed_reviews():
                if rv["review_id"] == review_id:
                    return int(rv["rating"])
            return 3
        reviews = await self.fetch_group_reviews(
            ctx, datetime.now(UTC) - timedelta(days=7)
        )
        for msg in reviews:
            if msg.platform_msg_id == review_id:
                return int(msg.content.ext.get("rating", 3))
        return 3

    async def _post_review_reply(self, ctx: TenantContext, review_id: str, text: str) -> str:
        if self.mock:
            return f"mock:{review_id}"
        cred = ctx.credential
        if cred is None or not cred.access_token:
            raise ValueError("抖音凭证缺失：access_token 未获取")
        async with httpx.AsyncClient(timeout=self._http_timeout) as client:
            resp = await client.post(
                f"{BASE_URL}/api/v1/review/reply",
                json={"review_id": review_id, "content": text},
                headers={"access-token": cred.access_token},
            )
            resp.raise_for_status()
            data = resp.json()
        if int(data.get("err_no", 0)) != 0:
            raise RuntimeError(f"抖音评价回复失败: {data}")
        return str(data.get("data", {}).get("reply_id") or review_id)

    # ---- token / 下发 ----

    async def refresh_token(self, ctx: TenantContext) -> str:
        """client_token / auth_token 刷新，落 DB 凭证表。"""
        if self.mock:
            return "mock_client_token"
        cred = ctx.credential
        if cred is None or not cred.refresh_token:
            raise ValueError("抖音缺少 refresh_token，请重新走授权流程")
        async with httpx.AsyncClient(timeout=self._http_timeout) as client:
            resp = await client.post(
                f"{BASE_URL}/oauth/renew_refresh_token/",
                json={
                    "client_key": cred.app_id,
                    "refresh_token": cred.refresh_token,
                },
            )
            resp.raise_for_status()
            data = resp.json().get("data", {})

        cred.access_token = data["access_token"]
        cred.refresh_token = data.get("refresh_token") or cred.refresh_token
        cred.expires_at = datetime.now(UTC) + timedelta(seconds=int(data.get("expires_in", 7200)))
        cred.refresh_expires_at = (
            datetime.now(UTC) + timedelta(seconds=int(data.get("refresh_expires_in", 2592000)))
        )
        if self._vault is not None:
            await self._vault.put(ctx.tenant_id, ctx.store_id, self.channel, cred)
        return cred.access_token

    async def send(self, ctx: TenantContext, target: Customer, content: MessageContent) -> str:
        """抖音 IM 消息下发；不可用时降级为站内记录。"""
        if self.mock:
            return f"mock:send:{int(time.time() * 1000)}"
        if not target.platform_customer_id:
            logger.warning("抖音 IM 下发缺 sec_uid，降级为站内记录", tenant_id=ctx.tenant_id)
            return f"fallback:{int(time.time() * 1000)}"
        cred = ctx.credential
        if cred is None or not cred.access_token:
            raise ValueError("抖音凭证缺失：access_token 未获取")
        try:
            async with httpx.AsyncClient(timeout=self._http_timeout) as client:
                resp = await client.post(
                    f"{BASE_URL}/api/v1/im/send",
                    json={
                        "to_sec_uid": target.platform_customer_id,
                        "msg_type": content.msg_type,
                        "text": content.text or "",
                    },
                    headers={"access-token": cred.access_token},
                )
                resp.raise_for_status()
                data = resp.json()
            if int(data.get("err_no", 0)) != 0:
                raise RuntimeError(str(data))
            return str(data.get("data", {}).get("msg_id") or "")
        except Exception as exc:
            logger.warning("抖音 IM 下发失败，降级为站内记录", error=str(exc))
            return f"fallback:{int(time.time() * 1000)}"

    async def health_probe(self, ctx: TenantContext) -> bool:
        """健康探针：token 校验接口（无出站资质时 mock 恒可用）。"""
        if self.mock:
            return True
        try:
            cred = ctx.credential
            if cred is None or not cred.access_token:
                return False
            async with httpx.AsyncClient(timeout=self._http_timeout) as client:
                resp = await client.post(
                    f"{BASE_URL}/api/v1/auth/check_token",
                    json={"client_key": cred.app_id, "access_token": cred.access_token},
                )
                data = resp.json()
            return resp.status_code == 200 and int(data.get("err_no", -1)) == 0
        except Exception as exc:
            logger.warning("抖音健康探针失败", tenant_id=ctx.tenant_id, error=str(exc))
            return False

    async def parse(
        self, ctx: TenantContext, body: bytes, headers: dict
    ) -> list[UnifiedMessage] | list[UnifiedOrder]:
        """回调解析：团购评价推送归一为 REVIEW 消息。"""
        import json

        try:
            payload = json.loads(body.decode("utf-8"))
        except ValueError as exc:
            raise ValueError("抖音回调报文非合法 JSON") from exc
        now = datetime.now(UTC)
        messages: list[UnifiedMessage] = []
        event = payload.get("event") or payload.get("type") or "review"
        if "review" not in str(event):
            logger.info("抖音回调非评价事件，忽略", event=event)
            return []
        data = payload.get("data")
        # data 兼容列表（批量推送）/ 单对象 / 缺省（字段在顶层）
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            items = [data]
        else:
            items = [payload]
        for item in items:
            review = item.get("review") or item
            created = review.get("create_time") or review.get("create_time_ms") or int(now.timestamp() * 1000)
            messages.append(
                UnifiedMessage(
                    msg_id=f"{self.channel.value}:{review['review_id']}",
                    tenant_id=ctx.tenant_id,
                    store_id=ctx.store_id,
                    channel=self.channel,
                    event_type="review",
                    platform_msg_id=str(review["review_id"]),
                    platform_shop_id=ctx.platform_shop_id,
                    customer=Customer(
                        customer_hash=customer_hash(
                            ctx.tenant_id, self.channel, str(review.get("uid") or review["review_id"])
                        )
                    ),
                    content=MessageContent(
                        msg_type="text",
                        text=review.get("content"),
                        ext={
                            "rating": int(review.get("rating", 5)),
                            "review_id": str(review["review_id"]),
                            "order_ref": review.get("order_id"),
                            "reply_state": "pending",
                            "tags": review.get("tags", []),
                        },
                    ),
                    occurred_at=_utc(created),
                    received_at=now,
                    raw_ref=RawRef(storage="db", key=str(review["review_id"]), signature=""),
                )
            )
        return messages
