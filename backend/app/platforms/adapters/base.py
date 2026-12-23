"""平台适配器公共接口（spec 04 §2.0）。

定义所有渠道适配器必须实现的协议 `PlatformAdapter` 与适配器运行上下文
`TenantContext`，并集中提供顾客哈希算法（spec 04 §1.4）。
主流程只依赖本协议，不感知渠道差异。
"""

from __future__ import annotations

import hashlib
from typing import Protocol, runtime_checkable

from pydantic import BaseModel

from app.config import get_settings
from app.core.logging import get_logger
from app.platforms.models import (
    Channel,
    CredentialData,
    Customer,
    MessageContent,
    UnifiedMessage,
    UnifiedOrder,
)

logger = get_logger(__name__)
settings = get_settings()


def customer_hash(
    tenant_id: int,
    channel: Channel,
    platform_customer_id: str,
    salt: str | None = None,
) -> str:
    """计算顾客唯一标识哈希：sha256('{tenant_id}:{channel}:{platform_customer_id}:{salt}')。

    salt 默认由 settings.jwt_secret 派生（仅适用于开发/演练环境）；
    生产环境salt必须来自密钥服务（KMS/加密配置中心），禁止硬编码或入库。
    返回 64 位十六进制字符串。
    """
    real_salt = salt if salt is not None else settings.jwt_secret
    raw = f"{tenant_id}:{channel.value}:{platform_customer_id}:{real_salt}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class TenantContext(BaseModel):
    """适配器运行上下文：携带解密后的凭证与门店映射，由凭证服务注入。"""

    tenant_id: int
    store_id: int
    channel: Channel
    platform_shop_id: str = ""
    credential: CredentialData | None = None
    # 门店级开关：评价是否允许自动回复（spec 04 §2.3）
    review_auto_reply: bool = False


@runtime_checkable
class PlatformAdapter(Protocol):
    """平台适配器统一协议（spec 04 §2.0）。

    验签失败一律由接入层直接 401，不进入主流程。
    """

    channel: Channel

    async def verify_callback(self, ctx: TenantContext, body: bytes, headers: dict) -> bool:
        """接入层统一验签入口。headers 为查询参数与请求头的合并字典（键小写）。"""
        ...

    async def parse(
        self, ctx: TenantContext, body: bytes, headers: dict
    ) -> list[UnifiedMessage] | list[UnifiedOrder]:
        """原始报文 -> 统一模型。一次回调可产出多条统一消息（批量回调）。"""
        ...

    async def send(self, ctx: TenantContext, target: Customer, content: MessageContent) -> str:
        """主动下发（客服消息/消息代发/自动回复），返回平台侧消息 ID。"""
        ...

    async def health_probe(self, ctx: TenantContext) -> bool:
        """平台健康探针，供降级状态机使用（spec 04 §6.1）。"""
        ...


def header_get(headers: dict, *names: str) -> str | None:
    """从「查询参数 + 请求头」合并字典中大小写不敏感地取值。"""
    lowered = {str(k).lower(): v for k, v in headers.items()}
    for name in names:
        value = lowered.get(name.lower())
        if value not in (None, ""):
            return str(value)
    return None
