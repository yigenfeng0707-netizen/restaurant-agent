"""平台 Mock 实现与适配器工厂（spec 04 §8）。

dev 环境无真实平台资质时，通过适配器工厂注入 mock 实现，
主流程（验签 -> 幂等 -> 解析 -> 落库 -> 入队 -> 回复）全链路可联调。

Mock 行为：
- 验签一律返回 True；
- send 写进程内 outbox 列表（MOCK_OUTBOX），可用脚本把回复打回下一轮回调模拟连续对话；
- 可注入 mock_fail_rate 触发出站失败，验证降级状态机与补同步回放。
"""

from __future__ import annotations

import random
import time

from app.config import get_settings
from app.core.logging import get_logger
from app.platforms.adapters.base import TenantContext
from app.platforms.adapters.douyin import DouyinAdapter
from app.platforms.adapters.meituan import MeituanAdapter
from app.platforms.adapters.wechat import WechatOfficialAdapter
from app.platforms.models import (
    Channel,
    Customer,
    MessageContent,
    UnifiedMessage,
)

logger = get_logger(__name__)
settings = get_settings()

# 进程内 mock 发件箱：[{channel, tenant_id, store_id, openid, content, sent_at}]
MOCK_OUTBOX: list[dict] = []

_REAL_ADAPTERS: dict[Channel, type] = {
    Channel.WECHAT_OFFICIAL: WechatOfficialAdapter,
    Channel.MEITUAN: MeituanAdapter,
    Channel.DOUYIN: DouyinAdapter,
}

_MOCK_ADAPTERS: dict[Channel, type] = {}  # 延迟填充，见模块底部


class _MockMixin:
    """Mock 公共行为：验签恒真、出站写 outbox、按失败率注入故障。"""

    mock_fail_rate: float = 0.0

    def set_fail_rate(self, rate: float) -> None:
        """注入出站故障率（0~1），用于降级与补同步演练。"""
        self.mock_fail_rate = max(0.0, min(1.0, float(rate)))

    def _maybe_fail(self, ctx: TenantContext) -> bool:
        """按 mock_fail_rate 随机判定本次出站是否失败。"""
        if self.mock_fail_rate > 0 and random.random() < self.mock_fail_rate:
            logger.warning(
                "mock 注入故障", channel=ctx.channel.value, tenant_id=ctx.tenant_id, fail_rate=self.mock_fail_rate
            )
            return True
        return False

    async def _mock_send(self, ctx: TenantContext, target: Customer, content: MessageContent) -> str:
        if self._maybe_fail(ctx):
            raise RuntimeError("mock 注入出站失败")
        MOCK_OUTBOX.append(
            {
                "channel": ctx.channel.value,
                "tenant_id": ctx.tenant_id,
                "store_id": ctx.store_id,
                "target": target.platform_customer_id or target.customer_hash,
                "content": content.model_dump(),
                "sent_at": time.time(),
            }
        )
        return f"mock:{ctx.channel.value}:{int(time.time() * 1000)}"

    async def health_probe(self, ctx: TenantContext) -> bool:
        return not self._maybe_fail(ctx)


class MockWechatAdapter(_MockMixin, WechatOfficialAdapter):
    """微信公众号 mock：本地预置签名密钥，接收任意 XML 自动判定合法。"""

    async def verify_callback(self, ctx: TenantContext, body: bytes, headers: dict) -> bool:
        return True

    async def parse(
        self, ctx: TenantContext, body: bytes, headers: dict
    ) -> list[UnifiedMessage] | list[dict]:
        text = body.decode("utf-8", errors="replace")
        msg = self.parse_message(text, tenant_id=ctx.tenant_id, platform_shop_id=ctx.platform_shop_id)
        msg.store_id = ctx.store_id
        return [msg]

    async def send(self, ctx: TenantContext, target: Customer, content: MessageContent) -> str:
        return await self._mock_send(ctx, target, content)

    async def get_access_token(self, ctx: TenantContext) -> str:
        return "mock_wechat_token"


class MockMeituanAdapter(_MockMixin, MeituanAdapter):
    """美团 mock：内置种子门店订单/评价数据集，fetch_* 支持游标增量返回。"""

    def __init__(self, vault=None, mock: bool | None = None) -> None:  # noqa: ARG002
        super().__init__(vault=vault, mock=True)
        self._seed_orders: list[dict] | None = None
        self._seed_reviews: list[dict] | None = None

    async def verify_callback(self, ctx: TenantContext, body: bytes, headers: dict) -> bool:
        return True

    async def send(self, ctx: TenantContext, target: Customer, content: MessageContent) -> str:
        return await self._mock_send(ctx, target, content)

    async def reply_review(self, ctx: TenantContext, review_id: str, text: str) -> str:
        if self._maybe_fail(ctx):
            raise RuntimeError("mock 注入出站失败")
        return f"mock:reply:{review_id}"


class MockDouyinAdapter(_MockMixin, DouyinAdapter):
    """抖音 mock：评价拉取返回种子数据，reply_review 按评级走人工/自动分支。"""

    def __init__(self, vault=None, mock: bool | None = None) -> None:  # noqa: ARG002
        super().__init__(vault=vault, mock=True)

    async def verify_callback(self, ctx: TenantContext, body: bytes, headers: dict) -> bool:
        return True

    async def send(self, ctx: TenantContext, target: Customer, content: MessageContent) -> str:
        return await self._mock_send(ctx, target, content)

    async def _post_review_reply(self, ctx: TenantContext, review_id: str, text: str) -> str:
        if self._maybe_fail(ctx):
            raise RuntimeError("mock 注入出站失败")
        return f"mock:reply:{review_id}"


_MOCK_ADAPTERS = {
    Channel.WECHAT_OFFICIAL: MockWechatAdapter,
    Channel.MEITUAN: MockMeituanAdapter,
    Channel.DOUYIN: MockDouyinAdapter,
}


def make_adapter(
    channel: Channel | str,
    env: str | None = None,
    vault=None,
    mock: bool | None = None,
) -> object:
    """适配器工厂（spec 04 §8）。

    - env == "dev" 且开启 mock 开关时返回 Mock 实现；
    - mock 显式传参时以传参为准（便于测试注入）；
    - 其余返回真实适配器（真实适配器自身在无资质时也会回退种子数据）。
    """
    channel = Channel(str(channel))
    env = env or settings.env
    mock_platforms = getattr(settings, "mock_platforms", None)
    if mock is None:
        if mock_platforms is None:
            # 配置项尚未落到 Settings 时：dev 环境默认走 mock，staging/prod 走真实
            mock = env == "dev"
        else:
            mock = env == "dev" and bool(mock_platforms)

    if mock and channel in _MOCK_ADAPTERS:
        return _MOCK_ADAPTERS[channel](vault=vault)
    if channel in _REAL_ADAPTERS:
        return _REAL_ADAPTERS[channel](vault=vault, mock=mock) if channel in (Channel.MEITUAN, Channel.DOUYIN) \
            else _REAL_ADAPTERS[channel](vault=vault)
    raise ValueError(f"不支持的平台渠道: {channel}")
