"""租户/门店/账号/凭证/顾客模型（spec 02 §3.1-3.3）。"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.classification import DataLevel
from app.db.base import Base
from app.db.mixins import SoftDeleteMixin, TenantScopedMixin, TimestampMixin


class Tenant(Base, TimestampMixin):
    """商户（租户）：计费与配额主体。L2/L3/L4。"""

    __tablename__ = "tenants"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"contact_name": DataLevel.L3, "contact_phone_enc": DataLevel.L4, "contact_phone_mac": DataLevel.L4}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    plan_type: Mapped[str] = mapped_column(String(32), nullable=False, default="basic")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    quota_tokens_month: Mapped[int] = mapped_column(BigInteger, nullable=False, default=80000)
    max_stores: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    max_turns_per_day: Mapped[int] = mapped_column(Integer, nullable=False, default=500)
    contact_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    contact_phone_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)  # L4 密文（BYTEA）
    contact_phone_mac: Mapped[str | None] = mapped_column(String(64), nullable=True)  # L4 HMAC
    setting: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    __table_args__ = (
        CheckConstraint("plan_type IN ('basic','standard','pro')", "tenants_plan_type_check"),
        CheckConstraint("status IN ('active','suspended','canceled')", "tenants_status_check"),
    )


class Store(Base, TimestampMixin, TenantScopedMixin):
    """门店。L1/L3。"""

    __tablename__ = "stores"
    __data_level_default__ = DataLevel.L1
    __data_level__ = {"phone_enc": DataLevel.L3, "license_no": DataLevel.L2}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    province: Mapped[str | None] = mapped_column(String(32), nullable=True)
    city: Mapped[str | None] = mapped_column(String(32), nullable=True)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    latitude: Mapped[float | None] = mapped_column(Numeric(9, 6), nullable=True)
    longitude: Mapped[float | None] = mapped_column(Numeric(9, 6), nullable=True)
    phone_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)  # L3 密文（BYTEA）
    business_hours: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    delivery_radius: Mapped[float] = mapped_column(Numeric(6, 2), nullable=False, default=0, server_default="0")
    booking_rules: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    license_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    license_expiry: Mapped[date | None] = mapped_column(Date, nullable=True)
    timezone: Mapped[str] = mapped_column(String(32), nullable=False, default="Asia/Shanghai")

    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="stores_tenant_name_key"),
        CheckConstraint("status IN ('open','closed','temp_close','paused')", "stores_status_check"),
    )


class User(Base, TimestampMixin, TenantScopedMixin):
    """账号（admin=商户管理员，staff=店员）。"""

    __tablename__ = "users"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"name": DataLevel.L3, "phone_enc": DataLevel.L4, "phone_mac": DataLevel.L3, "email": DataLevel.L3, "password_hash": DataLevel.L4, "totp_secret_enc": DataLevel.L4, "wechat_openid": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_type: Mapped[str] = mapped_column(String(32), nullable=False, default="admin")
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    phone_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)  # L4 密文（BYTEA）
    phone_mac: Mapped[str | None] = mapped_column(String(64), nullable=True)  # 登录名
    email: Mapped[str | None] = mapped_column(String(128), nullable=True)
    password_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    totp_secret_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)  # L4 密文（BYTEA）
    totp_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    must_change_password: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    # 微信小程序 openid（code2session 正式接入后绑定；店长可在员工管理里解绑/换绑）
    wechat_openid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("tenant_id", "phone_mac", name="users_tenant_phone_key"),
        UniqueConstraint("tenant_id", "wechat_openid", name="users_tenant_openid_key"),
        CheckConstraint("user_type IN ('admin','staff')", "users_user_type_check"),
        CheckConstraint("status IN ('active','disabled')", "users_status_check"),
    )


class AuthRefreshToken(Base):
    """刷新令牌记录（E1-01）：jti 轮换、重放撤销、登出撤销。"""

    __tablename__ = "auth_refresh_tokens"
    __data_level_default__ = DataLevel.L2

    jti: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tenant_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    replaced_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class UserRecoveryCode(Base):
    """TOTP 一次性恢复码（只存哈希，使用后置 used_at）。"""

    __tablename__ = "user_recovery_codes"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"code_hash": DataLevel.L4}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tenant_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (UniqueConstraint("user_id", "code_hash", name="urc_user_hash_key"),)


class UserStoreLink(Base, TimestampMixin):
    """账号-门店授权。"""

    __tablename__ = "user_store_links"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    # 评审债务：授权归属账号（用户删除级联清理授权）
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    tenant_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="staff")

    __table_args__ = (UniqueConstraint("user_id", "store_id", name="usl_user_store_key"),)


class PlatformAccount(Base, TimestampMixin, TenantScopedMixin):
    """平台授权凭证：全部密文。L4，明文禁止入库/出日志/出接口。"""

    __tablename__ = "platform_accounts"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {
        "app_id": DataLevel.L3,
        "app_secret_enc": DataLevel.L4,
        "access_token_enc": DataLevel.L4,
        "refresh_token_enc": DataLevel.L4,
    }

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    app_id: Mapped[str] = mapped_column(String(64), nullable=False)
    app_secret_enc: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)  # L4 密文（BYTEA）
    access_token_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)  # L4 密文（BYTEA）
    refresh_token_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)  # L4 密文（BYTEA）
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refresh_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 评审债务：密钥引用（密钥被引用期间禁止删除，NO ACTION 兜底）
    key_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("encryption_keys.key_id"), nullable=False, default="dek-default"
    )
    alarm_sent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("tenant_id", "store_id", "platform", name="pa_tenant_store_platform_key"),
        CheckConstraint(
            "platform IN ('meituan','eleme','douyin_wm','wechat_mp','wechat_mini','alipay')",
            "pa_platform_check",
        ),
        CheckConstraint("status IN ('active','expired','revoked','auth_fail')", "pa_status_check"),
    )


class EncryptionKey(Base, TimestampMixin):
    """密钥托管（信封加密）：只有被 KEK 包装的 DEK，KEK 不入库。"""

    __tablename__ = "encryption_keys"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"wrapped_key": DataLevel.L4}

    key_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    key_purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    wrapped_key: Mapped[str] = mapped_column(Text, nullable=False)
    master_key_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("tenant_id", "key_purpose", "version", name="ek_tenant_purpose_version_key"),
        CheckConstraint("key_purpose IN ('pii','credential')", "ek_purpose_check"),
        CheckConstraint("status IN ('active','rotating','retired')", "ek_status_check"),
    )


class Customer(Base, TimestampMixin, SoftDeleteMixin, TenantScopedMixin):
    """顾客：昵称 L3；手机号 L4 独立授权。"""

    __tablename__ = "customers"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"nickname": DataLevel.L3, "phone_enc": DataLevel.L4, "phone_mac": DataLevel.L3, "external_id": DataLevel.L3, "tags": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    customer_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    nickname: Mapped[str | None] = mapped_column(String(64), nullable=True)
    phone_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)  # L4 密文（BYTEA）
    phone_mac: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tags: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    phone_consent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )  # 手机号采集独立同意时刻（与隐私政策同意分离勾选）

    __table_args__ = (
        UniqueConstraint("tenant_id", "store_id", "customer_hash", name="customers_tenant_store_hash_key"),
    )


__all__ = [
    "AuthRefreshToken",
    "Customer",
    "EncryptionKey",
    "PlatformAccount",
    "Store",
    "Tenant",
    "User",
    "UserRecoveryCode",
    "UserStoreLink",
]
