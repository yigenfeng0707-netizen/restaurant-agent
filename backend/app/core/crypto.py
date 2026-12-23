"""字段级加密：AES-256-GCM（方案 6.2）。

- 密钥与数据分离：数据密钥由主密钥（KMS 托管）派生的引用 ID 关联；禁止密钥入库入仓。
- 密文以 BYTEA 存储：b"\\x01" + nonce || ciphertext || tag（1 字节版本号便于轮换识别）；
  decrypt 兼容历史 TEXT 密文 "v1:base64(...)"（迁移前备份/旧库读取）。
- L4（顾客手机号）、平台凭证、API 凭据加密后落库；接口默认不返回明文（脱敏）。
"""

from __future__ import annotations

import base64
import os
import re

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import get_settings

_VERSION = "v1"
_PREFIX = f"{_VERSION}:"
_BINARY_VERSION = b"\x01"  # BYTEA 密文版本字节
_NONCE_LEN = 12


class CryptoError(Exception):
    pass


class FieldCipher:
    """AES-256-GCM 字段加密器。开发环境使用本地数据密钥兜底，生产走 KMS。"""

    def __init__(self) -> None:
        self._settings = get_settings()
        key = self._resolve_key()
        if len(key) not in (16, 24, 32):
            raise CryptoError(f"数据密钥长度非法：{len(key)}（需 16/24/32 字节）")
        self._aesgcm = AESGCM(key)

    def _resolve_key(self) -> bytes:
        dev_key = self._settings.dev_data_key_b64
        if dev_key:
            return base64.b64decode(dev_key)
        # 生产环境必须注入 dev_data_key_b64 或对接 KMS；此处给出明确错误。
        raise CryptoError(
            "未配置数据密钥：请通过 RA_DEV_DATA_KEY_B64 注入，或实现 KmsKeyProvider 替换本方法"
        )

    def encrypt(self, plaintext: str, aad: str | None = None) -> bytes:
        """加密返回 BYTEA：版本字节 + nonce + ciphertext + tag。"""
        nonce = os.urandom(_NONCE_LEN)
        ct = self._aesgcm.encrypt(nonce, plaintext.encode("utf-8"), aad.encode("utf-8") if aad else None)
        return _BINARY_VERSION + nonce + ct

    def decrypt(self, payload: bytes | str | None, aad: str | None = None) -> str:
        if payload is None:
            raise CryptoError("密文为空")
        if isinstance(payload, str):
            # 兼容历史 TEXT 密文（"v1:base64(...)"，迁移前数据/旧备份）
            if not payload.startswith(_PREFIX):
                raise CryptoError("不支持的密文版本（缺少 v1: 前缀）")
            raw = base64.b64decode(payload[len(_PREFIX):])
        else:
            if payload[:1] != _BINARY_VERSION:
                raise CryptoError("不支持的密文版本（版本字节不识别）")
            raw = payload[1:]
        nonce, ct = raw[:_NONCE_LEN], raw[_NONCE_LEN:]
        try:
            return self._aesgcm.decrypt(nonce, ct, aad.encode("utf-8") if aad else None).decode("utf-8")
        except Exception as exc:  # noqa: BLE001
            raise CryptoError("解密失败（密钥不匹配或数据损坏）") from exc

    @staticmethod
    def is_encrypted(value: bytes | str | None) -> bool:
        if not value:
            return False
        if isinstance(value, bytes):
            return value[:1] == _BINARY_VERSION
        return value.startswith(_PREFIX)


_cipher: FieldCipher | None = None


def get_cipher() -> FieldCipher:
    global _cipher
    if _cipher is None:
        _cipher = FieldCipher()
    return _cipher


def encrypt_field(plaintext: str, aad: str | None = None) -> bytes:
    return get_cipher().encrypt(plaintext, aad)


def decrypt_field(payload: bytes | str | None, aad: str | None = None) -> str:
    return get_cipher().decrypt(payload, aad)


# ---- 脱敏函数（展示层默认脱敏，L4 默认不返回明文） ----

def mask_phone(phone: str) -> str:
    """手机号打码：138****66。"""
    digits = re.sub(r"\D", "", phone)
    if len(digits) == 11:
        return f"{digits[:3]}****{digits[-2:]}"
    return "***"


def mask_name(name: str) -> str:
    """昵称打码：保留首字符。"""
    if not name:
        return ""
    if len(name) == 1:
        return name
    return f"{name[0]}{'*' * (len(name) - 1)}"


# ---- 手机号 HMAC 指纹（跨渠道归一识别；明文/密文均不入库，仅指纹） ----

def phone_mac(tenant_id: int, phone: str, salt: str) -> str:
    """HMAC-SHA256(tenant_id:phone, salt) 十六进制指纹，写入 customers.phone_mac。

    与 customer_hash（渠道维度）互补：phone_mac 为身份维度，跨渠道归一同一顾客。
    """
    import hashlib
    import hmac as hmac_mod

    key = (salt or "").encode("utf-8")
    msg = f"{tenant_id}:{(phone or '').strip()}".encode("utf-8")
    return hmac_mod.new(key, msg, hashlib.sha256).hexdigest()
