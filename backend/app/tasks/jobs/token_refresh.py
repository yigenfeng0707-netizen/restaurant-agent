"""平台凭证刷新任务（spec 04 §5.3，评审债务：token_refresh job 补齐）。

每日扫描 active 授权账号：access_token 距过期 ≤7 天或已过期时，调用适配器
refresh 刷新并回写 vault（加密落库）；刷新失败记告警（凭证预警走既有 alerter）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.models.tenant import PlatformAccount
from app.platforms.adapters.base import TenantContext
from app.platforms.creds import CredentialVault
from app.platforms.models import Channel

logger = get_logger("app.tasks.jobs.token_refresh")

# 提前刷新窗口：距过期 ≤7 天即刷新（TokenState.EXPIRING_SOON 口径）
REFRESH_WINDOW = timedelta(days=7)

# DB platform 值 → Channel（与 CHANNEL_TO_DB 反向一致）
_PLATFORM_TO_CHANNEL: dict[str, Channel] = {
    "wechat_mp": Channel.WECHAT_OFFICIAL,
    "meituan": Channel.MEITUAN,
    "douyin_wm": Channel.DOUYIN,
}


def _adapter_for(channel: Channel):
    """渠道 → 适配器实例（带凭证 vault，刷新后自动加密回写）。"""
    from app.platforms.adapters.douyin import DouyinAdapter
    from app.platforms.adapters.meituan import MeituanAdapter
    from app.platforms.adapters.wechat import WechatOfficialAdapter

    vault = CredentialVault()
    if channel == Channel.WECHAT_OFFICIAL:
        return WechatOfficialAdapter(vault=vault)
    if channel == Channel.MEITUAN:
        return MeituanAdapter(vault=vault)
    if channel == Channel.DOUYIN:
        return DouyinAdapter(vault=vault)
    return None


async def run_token_refresh() -> dict:
    """凭证刷新主入口：对临期/过期账号执行 refresh，返回 {checked, refreshed, failed}。"""
    now = datetime.now(timezone.utc)
    threshold = now + REFRESH_WINDOW
    checked = refreshed = failed = 0

    async with AsyncSessionFactory() as session:
        rows = (
            await session.execute(
                select(PlatformAccount)
                .where(
                    PlatformAccount.status == "active",
                    PlatformAccount.token_expires_at.is_not(None),
                )
                .order_by(PlatformAccount.token_expires_at)
            )
        ).scalars().all()

    vault = CredentialVault()
    for account in rows:
        channel = _PLATFORM_TO_CHANNEL.get(account.platform)
        if channel is None:
            continue
        expires_at = account.token_expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at > threshold:
            continue  # 未临期
        checked += 1
        try:
            cred = await vault.get(account.tenant_id, account.store_id, channel)
            if cred is None:
                logger.warning(
                    "凭证缺失，跳过刷新（需重新授权）",
                    tenant_id=account.tenant_id, store_id=account.store_id, platform=account.platform,
                )
                failed += 1
                continue
            ctx = TenantContext(
                tenant_id=account.tenant_id,
                store_id=account.store_id,
                channel=channel,
                credential=cred,
            )
            adapter = _adapter_for(channel)
            if adapter is None:
                continue
            # 刷新成功后适配器经 vault.put 加密回写（token_expires_at 一并更新）；
            # 微信方法名为 refresh_access_token，美团/抖音为 refresh_token
            if channel == Channel.WECHAT_OFFICIAL:
                await adapter.refresh_access_token(ctx)
            else:
                await adapter.refresh_token(ctx)
            refreshed += 1
            logger.info(
                "平台凭证已刷新",
                tenant_id=account.tenant_id, store_id=account.store_id, platform=account.platform,
            )
        except Exception as e:  # noqa: BLE001 - 单账号失败不阻断其余账号
            failed += 1
            logger.warning(
                "平台凭证刷新失败",
                tenant_id=account.tenant_id, store_id=account.store_id,
                platform=account.platform, error=str(e),
            )

    if checked:
        logger.info("凭证刷新任务完成", checked=checked, refreshed=refreshed, failed=failed)
    return {"checked": checked, "refreshed": refreshed, "failed": failed}


__all__ = ["run_token_refresh"]
