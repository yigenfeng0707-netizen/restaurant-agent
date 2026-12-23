"""安全合规门禁测试（spec 05 §1.3/§4.3，CI 强制）。

- test_all_fields_classified：所有 ORM 模型必须显式声明 __data_level_default__，
  例外字段列入 __data_level__；新增模型不标注即失败（分级只有一处定义）。
- test_logs_never_contain_pii：structlog PII 过滤器必须拦截手机号等明文。
- 响应脱敏中间件：JSON 响应中的 phone/address 等敏感键默认打码。
"""

from __future__ import annotations

import logging

import pytest

from app.core.classification import DataLevel, mask_payload, model_data_levels


def _all_models() -> list[type]:
    from app.db.base import Base

    Base.registry.configure()  # 幂等；确保遍历到全部 mapper（不依赖其他测试先导入模型）
    return [m.class_ for m in Base.registry.mappers]


def test_all_fields_classified():
    """CI 门禁：每个映射模型必须显式声明默认分级；例外字段覆盖生效。"""
    missing = []
    for model in _all_models():
        if not hasattr(model, "__data_level_default__"):
            missing.append(model.__name__)
            continue
        levels = model_data_levels(model)
        assert levels, f"{model.__name__} 无列"
        # 例外字段必须是模型真实存在的列
        overrides = getattr(model, "__data_level__", {})
        table_cols = {c.name for c in model.__table__.columns}
        unknown = set(overrides) - table_cols
        assert not unknown, f"{model.__name__} 分级注解引用了不存在的列: {unknown}"
    assert not missing, f"以下模型缺少 __data_level_default__ 分级声明: {missing}"


def test_l4_fields_are_encrypted_columns():
    """L4 敏感字段必须以 *_enc 密文列存储（明文禁止入库）。"""
    for model in _all_models():
        levels = model_data_levels(model)
        for col, level in levels.items():
            if level == DataLevel.L4:
                assert col.endswith(("_enc", "_hash", "_mac", "password_hash", "wrapped_key")) or col in (
                    "app_secret_enc", "totp_secret_enc",
                ), f"{model.__name__}.{col} 标为 L4 但列名不像密文/哈希列"


def test_logs_never_contain_pii(caplog):
    """日志过滤器必须拦截手机号明文（spec 05 §4.3）。"""
    import structlog

    from app.core.logging import mask_value

    # 单元级：mask_value 对手机号键打码
    assert mask_value("phone", "13800001111") != "13800001111"
    assert mask_value("contact_phone", "13800001111") != "13800001111"

    # 文本级：PII 正则替换手机号
    from app.core.logging import scrub_text

    masked = scrub_text("顾客 13800001111 反馈送餐慢")
    assert "13800001111" not in masked
    assert "138" in masked  # 保留了前缀格式（如 138****11）


def test_mask_payload_masks_sensitive_keys():
    payload = {
        "name": "张三",
        "phone": "13800001111",
        "contact_phone": "13900002222",
        "address": "北京市朝阳区某某路 100 号 2 层",
        "nested": {"openid": "oABC123", "items": [{"phone": "13700003333"}]},
        "plain": "正常字段",
    }
    out = mask_payload(payload)
    assert out["phone"] != "13800001111"
    assert out["contact_phone"] != "13900002222"
    assert out["address"].endswith("***")
    assert out["nested"]["openid"] == "***"
    assert out["nested"]["items"][0]["phone"] != "13700003333"
    assert out["name"] == "张三"
    assert out["plain"] == "正常字段"


async def test_masking_middleware_masks_response(db_session, tenants, client):
    """API JSON 响应默认脱敏（spec 05 §3.3）。"""
    # admin /me 等接口不含手机号明文即可；直接用独立 app 实例验证中间件行为
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.core.classification import MaskingResponseMiddleware

    probe = FastAPI()
    probe.add_middleware(MaskingResponseMiddleware)

    @probe.get("/echo")
    async def echo() -> dict:
        return {"phone": "13800001111", "note": "ok"}

    async with AsyncClient(transport=ASGITransport(app=probe), base_url="http://t") as c:
        r = await c.get("/echo")
    body = r.json()
    assert body["phone"] != "13800001111"
    assert body["note"] == "ok"
