"""统一消息模型与统一订单模型（spec 04-平台接入设计 §1）。

各平台适配器把原始报文归一为这两个模型后，主流程不感知渠道差异。
ID 采用架构规范（spec 01）的整型（BIGSERIAL）；顾客标识一律哈希化。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


class Channel(StrEnum):
    WECHAT_OFFICIAL = "wechat_official"  # 微信公众号咨询承接
    MEITUAN = "meituan"                  # 美团外卖
    DOUYIN = "douyin"                    # 抖音团购
    POS_IMPORT = "pos_import"            # 收银数据导入（辅助渠道）


class EventType(StrEnum):
    MSG = "msg"                  # 顾客咨询消息（文本/图片/语音/卡片）
    ORDER_NEW = "order_new"      # 新订单
    ORDER_STATUS = "order_status"  # 订单状态变更
    REVIEW = "review"            # 新评价（含差评实时推送）
    NEW_CUSTOMER = "new_customer"  # 新客标记（首单完成/首次关注）
    FOLLOW = "follow"            # 公众号关注
    UNFOLLOW = "unfollow"        # 公众号取关
    AUTH_CHANGE = "auth_change"  # 授权状态变更（系统内部事件）


class Customer(BaseModel):
    """顾客标识（哈希化）。平台原始 ID 仅存缓存用于回复定向，不落库。"""

    customer_hash: str = Field(description="sha256(tenant_id:channel:platform_customer_id:salt)")
    platform_customer_id: str | None = Field(
        None, description="平台原始顾客 ID（openid/uid/sec_uid），仅缓存于会话上下文，不落库"
    )
    nickname: str | None = None
    phone_hash: str | None = Field(None, description="sha256(tenant_id+phone+salt)，跨渠道归一识别")
    is_new: bool = False


class MessageContent(BaseModel):
    msg_type: Literal["text", "image", "voice", "video", "card", "event", "raw"]
    text: str | None = None
    media_url: str | None = Field(None, description="媒体原始 URL（经对象存储中转后换内部 URL）")
    media_oss_key: str | None = None
    ext: dict = {}


class RawRef(BaseModel):
    """原始报文引用：大报文存对象存储，小报文存 DB jsonb。"""

    storage: Literal["oss", "db"]
    key: str
    signature: str = Field(description="报文 sha256，用于一致性校验")
    schema_version: str = "1.0"


class UnifiedMessage(BaseModel):
    """统一消息模型：适配器产出一律此类型。"""

    msg_id: str = Field(description="全局幂等键 '{channel}:{platform_msg_id}'")
    tenant_id: int
    store_id: int
    channel: Channel
    direction: Literal["in", "out"] = "in"
    event_type: EventType
    platform_msg_id: str
    platform_shop_id: str
    customer: Customer
    content: MessageContent
    occurred_at: datetime = Field(description="事件在平台侧发生时间（带 tzinfo）")
    received_at: datetime = Field(description="我方接入层接收时间")
    raw_ref: RawRef
    reply_to: str | None = None
    metadata: dict = {}


class OrderStatus(StrEnum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    COOKING = "cooking"
    DELIVERING = "delivering"
    FINISHED = "finished"
    CANCELED = "canceled"
    REFUNDED = "refunded"


# 评审债务：统一模型枚举 → DB CHECK 值映射（orders_status_check: placed/paid/delivered/completed/canceled/refunded）
ORDER_STATUS_TO_DB: dict["OrderStatus", str] = {
    OrderStatus.PENDING: "placed",
    OrderStatus.CONFIRMED: "paid",
    OrderStatus.COOKING: "paid",
    OrderStatus.DELIVERING: "delivered",
    OrderStatus.FINISHED: "completed",
    OrderStatus.CANCELED: "canceled",
    OrderStatus.REFUNDED: "refunded",
}

# 消息类型 → msg_ctype_check（text/image/voice/card/system）映射
MSG_TYPE_TO_DB: dict[str, str] = {
    "text": "text",
    "image": "image",
    "voice": "voice",
    "video": "image",  # DB CHECK 无 video，按媒体消息落 image（原文件在 payload.raw）
    "card": "card",
    "event": "system",
    "raw": "system",
}

# 渠道 → sess_channel_check（wechat_mp/wechat_mini/meituan/eleme/douyin_wm/web/api）
CHANNEL_TO_DB: dict["Channel", str] = {
    Channel.WECHAT_OFFICIAL: "wechat_mp",
    Channel.MEITUAN: "meituan",
    Channel.DOUYIN: "douyin_wm",
    Channel.POS_IMPORT: "web",
}

# 配送方式 → orders_pickup_check（dine_in/takeout/delivery）
DELIVERY_TYPE_TO_DB: dict[str, str] = {
    "dinein": "dine_in",
    "dine_in": "dine_in",
    "takeout": "takeout",
    "pickup": "takeout",
    "delivery": "delivery",
    "group_buy": "takeout",
}


def order_status_to_db(status: "OrderStatus") -> str:
    """统一订单状态 → orders.status DB 值（未映射时保守落 placed）。"""
    return ORDER_STATUS_TO_DB.get(status, "placed")


class Money(BaseModel):
    """金额一律使用整数分，避免浮点误差。"""

    total_cent: int = Field(description="实付总额（分）")
    original_cent: int = 0
    discount_cent: int = 0
    currency: str = "CNY"

    @property
    def total_yuan(self) -> Decimal:
        return Decimal(self.total_cent) / 100


class OrderItem(BaseModel):
    name: str
    sku_id: str | None = None
    quantity: int
    unit_cent: int
    total_cent: int
    specs: list[str] = []


class DeliveryInfo(BaseModel):
    type: Literal["delivery", "pickup", "dinein", "group_buy"]
    status: str | None = None
    courier_name: str | None = None
    courier_phone_hash: str | None = None
    eta_min: int | None = None
    distance_m: int | None = None


class UnifiedOrder(BaseModel):
    """统一订单模型：平台拉取/回调统一。"""

    order_id: str = Field(description="全局幂等键 '{channel}:{platform_order_id}'")
    platform_order_id: str
    tenant_id: int
    store_id: int
    channel: Channel
    order_type: Literal["delivery", "dine_in", "takeout", "group_buy"] = "delivery"
    status: OrderStatus
    amount: Money
    items: list[OrderItem]
    created_at: datetime
    paid_at: datetime | None = None
    confirmed_at: datetime | None = None
    delivered_at: datetime | None = None
    finished_at: datetime | None = None
    delivery: DeliveryInfo | None = None
    customer_hash: str | None = None
    customer_masked: str | None = Field(None, description="脱敏展示，如 138****0000，明文不入库")
    customer_phone_mac: str | None = Field(
        None, description="手机号 HMAC 指纹（身份维度，跨渠道归一；明文不出适配器）"
    )
    remark: str | None = None
    sync_source: Literal["callback", "poll"] = "poll"
    synced_at: datetime


class UnifiedReview(BaseModel):
    """统一评价模型。"""

    review_id: str = Field(description="全局幂等键 '{channel}:{platform_review_id}'")
    platform_review_id: str
    tenant_id: int
    store_id: int
    channel: Channel
    rating: int = Field(ge=1, le=5)
    content_masked: str = Field(description="评价正文（展示层对作者昵称脱敏）")
    order_ref: str | None = None
    reply_state: Literal["pending", "replied", "no_reply"] = "pending"
    tags: list[str] = []
    reviewed_at: datetime
    synced_at: datetime


class CredentialData(BaseModel):
    """平台凭证（内存态，落库前加密）。"""

    app_id: str
    app_secret: str | None = None
    access_token: str | None = None
    refresh_token: str | None = None
    expires_at: datetime | None = None
    refresh_expires_at: datetime | None = None


class TokenState(StrEnum):
    PENDING = "pending"            # 待授权
    ACTIVE = "active"              # 有效
    EXPIRING_SOON = "expiring_soon"  # 即将过期（≤7 天）
    INVALID = "invalid"            # 失效
    REVOKED = "revoked"            # 已解除
