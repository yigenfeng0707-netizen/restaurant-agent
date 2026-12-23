"""凭证保险柜：平台凭证的加密存取（spec 04 §5）。

- 密文列落 `platform_accounts` 表（app_secret/access_token/refresh_token），AES-256-GCM
  经 `app.core.crypto.FieldCipher`，AAD = '{tenant_id}:{channel}' 做域隔离。
- 明文凭证只在内存中出现；get 命中进程内 LRU 缓存（TTL 60s），减少解密开销。
- 按 tenant+store+channel 存取；delete 软删除，置 status='revoked'。
"""

from __future__ import annotations

import time
from collections import OrderedDict
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.crypto import decrypt_field, encrypt_field
from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.models.tenant import PlatformAccount
from app.platforms.models import Channel, CredentialData

logger = get_logger(__name__)

# 进程内 LRU 缓存参数
CACHE_TTL_SEC = 60
CACHE_MAX_SIZE = 512

# 统一渠道枚举 -> platform_accounts 表 platform 列（受 DB CHECK 约束）
CHANNEL_TO_PLATFORM: dict[Channel, str] = {
    Channel.WECHAT_OFFICIAL: "wechat_mp",
    Channel.MEITUAN: "meituan",
    Channel.DOUYIN: "douyin_wm",
}
PLATFORM_TO_CHANNEL: dict[str, Channel] = {v: k for k, v in CHANNEL_TO_PLATFORM.items()}


def platform_of(channel: Channel) -> str:
    """统一渠道枚举映射为 platform_accounts.platform 列值。"""
    try:
        return CHANNEL_TO_PLATFORM[channel]
    except KeyError:
        raise ValueError(f"渠道 {channel} 无对应平台凭证存储（pos_import 为辅助渠道）") from None


class CredentialVault:
    """平台凭证保险柜：加密落库 + 进程级 LRU 缓存。"""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession] | None = None) -> None:
        self._session_factory = session_factory or AsyncSessionFactory
        # key: '{tenant_id}:{store_id}:{channel}' -> (过期时间戳, 明文凭证)
        self._cache: OrderedDict[str, tuple[float, CredentialData]] = OrderedDict()

    # ---- 缓存 ----

    def _cache_key(self, tenant_id: int, store_id: int, channel: Channel) -> str:
        return f"{tenant_id}:{store_id}:{channel.value}"

    def _cache_get(self, key: str) -> CredentialData | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        expire_at, data = entry
        if time.monotonic() > expire_at:
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return data

    def _cache_put(self, key: str, data: CredentialData) -> None:
        self._cache[key] = (time.monotonic() + CACHE_TTL_SEC, data)
        self._cache.move_to_end(key)
        while len(self._cache) > CACHE_MAX_SIZE:
            self._cache.popitem(last=False)

    def _cache_evict(self, key: str) -> None:
        self._cache.pop(key, None)

    @staticmethod
    def _aad(tenant_id: int, channel: Channel) -> str:
        """AAD 做租户+渠道域隔离，密文绑定上下文防串改。"""
        return f"{tenant_id}:{channel.value}"

    # ---- 写 ----

    async def put(
        self,
        tenant_id: int,
        store_id: int,
        channel: Channel,
        data: CredentialData,
        status: str = "active",
    ) -> PlatformAccount:
        """加密写入平台凭证（upsert，按 tenant+store+channel 唯一）。"""
        aad = self._aad(tenant_id, channel)
        platform = platform_of(channel)
        secret_enc = encrypt_field(data.app_secret, aad) if data.app_secret else b""
        token_enc = encrypt_field(data.access_token, aad) if data.access_token else None
        refresh_enc = encrypt_field(data.refresh_token, aad) if data.refresh_token else None

        async with self._session_factory() as session:
            stmt = select(PlatformAccount).where(
                PlatformAccount.tenant_id == tenant_id,
                PlatformAccount.store_id == store_id,
                PlatformAccount.platform == platform,
            )
            account = (await session.execute(stmt)).scalar_one_or_none()
            now = datetime.now(timezone.utc)
            if account is None:
                account = PlatformAccount(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    platform=platform,
                    app_id=data.app_id,
                    app_secret_enc=secret_enc,
                    access_token_enc=token_enc,
                    refresh_token_enc=refresh_enc,
                    token_expires_at=data.expires_at,
                    refresh_expires_at=data.refresh_expires_at,
                    status=status,
                    last_sync_at=now,
                )
                session.add(account)
            else:
                account.app_id = data.app_id
                account.app_secret_enc = secret_enc
                account.access_token_enc = token_enc
                account.refresh_token_enc = refresh_enc
                account.token_expires_at = data.expires_at
                account.refresh_expires_at = data.refresh_expires_at
                account.status = status
                account.last_sync_at = now
            await session.commit()
            await session.refresh(account)

        self._cache_put(self._cache_key(tenant_id, store_id, channel), data)
        logger.info(
            "平台凭证已更新",
            tenant_id=tenant_id,
            store_id=store_id,
            channel=channel.value,
            status=status,
        )
        return account

    # ---- 读 ----

    async def get(self, tenant_id: int, store_id: int, channel: Channel) -> CredentialData | None:
        """解密读取凭证，命中进程内 LRU 缓存（TTL 60s）。"""
        key = self._cache_key(tenant_id, store_id, channel)
        cached = self._cache_get(key)
        if cached is not None:
            return cached

        aad = self._aad(tenant_id, channel)
        platform = platform_of(channel)
        async with self._session_factory() as session:
            stmt = select(PlatformAccount).where(
                PlatformAccount.tenant_id == tenant_id,
                PlatformAccount.store_id == store_id,
                PlatformAccount.platform == platform,
            )
            account = (await session.execute(stmt)).scalar_one_or_none()

        if account is None or account.status == "revoked":
            return None

        data = CredentialData(
            app_id=account.app_id,
            app_secret=decrypt_field(account.app_secret_enc, aad) if account.app_secret_enc else None,
            access_token=decrypt_field(account.access_token_enc, aad) if account.access_token_enc else None,
            refresh_token=decrypt_field(account.refresh_token_enc, aad) if account.refresh_token_enc else None,
            expires_at=account.token_expires_at,
            refresh_expires_at=account.refresh_expires_at,
        )
        self._cache_put(key, data)
        return data

    async def get_decrypt(self, store_id: int, platform: str) -> CredentialData:
        """按门店+平台名解密读取凭证（内存态），供适配器/调度任务注入。

        tenant_id 由 platform_accounts 行本身携带，无需调用方提供。
        """
        async with self._session_factory() as session:
            stmt = select(PlatformAccount).where(
                PlatformAccount.store_id == store_id,
                PlatformAccount.platform == platform,
            )
            account = (await session.execute(stmt)).scalar_one_or_none()

        if account is None:
            raise ValueError(f"门店 {store_id} 未配置平台 {platform} 凭证")
        if account.status == "revoked":
            raise PermissionError(f"门店 {store_id} 平台 {platform} 凭证已解除授权")

        channel = PLATFORM_TO_CHANNEL.get(platform)
        aad = self._aad(account.tenant_id, channel) if channel else f"{account.tenant_id}:{platform}"
        key = self._cache_key(account.tenant_id, store_id, channel or Channel.WECHAT_OFFICIAL)
        cached = self._cache_get(key)
        if cached is not None:
            return cached

        data = CredentialData(
            app_id=account.app_id,
            app_secret=decrypt_field(account.app_secret_enc, aad) if account.app_secret_enc else None,
            access_token=decrypt_field(account.access_token_enc, aad) if account.access_token_enc else None,
            refresh_token=decrypt_field(account.refresh_token_enc, aad) if account.refresh_token_enc else None,
            expires_at=account.token_expires_at,
            refresh_expires_at=account.refresh_expires_at,
        )
        self._cache_put(key, data)
        return data

    # ---- 删 ----

    async def delete(self, tenant_id: int, store_id: int, channel: Channel) -> None:
        """授权解除：凭证行置 status='revoked'，并清除进程缓存。"""
        platform = platform_of(channel)
        async with self._session_factory() as session:
            stmt = select(PlatformAccount).where(
                PlatformAccount.tenant_id == tenant_id,
                PlatformAccount.store_id == store_id,
                PlatformAccount.platform == platform,
            )
            account = (await session.execute(stmt)).scalar_one_or_none()
            if account is not None:
                account.status = "revoked"
                await session.commit()

        self._cache_evict(self._cache_key(tenant_id, store_id, channel))
        logger.info(
            "平台凭证已解除授权",
            tenant_id=tenant_id,
            store_id=store_id,
            channel=channel.value,
        )
