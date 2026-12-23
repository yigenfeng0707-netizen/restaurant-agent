"""数据分级标注与响应脱敏中间件（spec 05 §1.3/§3.3/§4）。"""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum
from typing import Any

from pydantic import Field
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app.core.crypto import mask_phone


class DataLevel(StrEnum):
    L1 = "L1"  # 公开
    L2 = "L2"  # 业务
    L3 = "L3"  # 个人信息
    L4 = "L4"  # 敏感个人信息


def classify(level: DataLevel, encrypt: bool = False, mask: str | None = None):  # type: ignore[no-untyped-def]
    """字段分级标注器（Pydantic Field 元数据；序列化层与日志过滤层读同一份元数据）。"""
    return Field(json_schema_extra={"data_level": level.value, "encrypt": encrypt, "mask": mask})


# 按字段名的默认脱敏表（响应默认脱敏；明文接口须声明 plaintext_pii + 权限 + 审计）
_MASKERS: dict[str, Callable[[Any], Any]] = {
    "phone": lambda v: mask_phone(str(v)) if v else v,
    "mobile": lambda v: mask_phone(str(v)) if v else v,
    "phone_number": lambda v: mask_phone(str(v)) if v else v,
    "contact_phone": lambda v: mask_phone(str(v)) if v else v,
    "id_card": lambda v: f"{str(v)[:6]}********{str(v)[-4:]}" if v and len(str(v)) >= 10 else "***",
    "id_card_no": lambda v: f"{str(v)[:6]}********{str(v)[-4:]}" if v and len(str(v)) >= 10 else "***",
    "address": lambda v: f"{str(v)[:9]}***" if v and len(str(v)) > 9 else "***",
    "delivery_address": lambda v: f"{str(v)[:9]}***" if v and len(str(v)) > 9 else "***",
    "openid": lambda v: "***",
    "customer_plaintext": lambda v: "***",
}


def mask_payload(obj: Any) -> Any:
    """递归脱敏：dict 命中敏感键即打码；list 递归。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            masker = _MASKERS.get(k)
            if masker is not None and v not in (None, ""):
                out[k] = masker(v)
            else:
                out[k] = mask_payload(v)
        return out
    if isinstance(obj, list):
        return [mask_payload(x) for x in obj]
    return obj


PLAINTEXT_PII_PATHS: set[str] = set()  # 声明明文的接口路径（需权限+审计，默认空）


# ---- ORM 模型分级注解（spec 05 §1.3 约束 1/2） ----

# 技术列（与业务无关，跟随模型默认级别）
TECH_COLUMNS = frozenset({"id", "created_at", "updated_at", "deleted_at"})


def model_data_levels(model: type) -> dict[str, DataLevel]:
    """模型的列 → 分级映射：__data_level__ 例外覆盖 __data_level_default__。

    每个映射模型必须显式声明 __data_level_default__（test_all_fields_classified
    门禁），例外字段逐个列入 __data_level__。
    """
    default = getattr(model, "__data_level_default__", None)
    overrides: dict[str, DataLevel] = dict(getattr(model, "__data_level__", {}))
    table = model.__table__
    columns: dict[str, DataLevel] = {}
    for col in table.columns:
        if col.name in overrides:
            columns[col.name] = overrides[col.name]
        elif col.name in TECH_COLUMNS:
            columns[col.name] = DataLevel.L2  # 技术列不继承模型默认（如凭证表 id 不应为 L4）
        else:
            columns[col.name] = default if default is not None else DataLevel.L2
    return columns


class MaskingResponseMiddleware(BaseHTTPMiddleware):
    """API 响应默认脱敏（spec 05 §3.3）：对 JSON 响应递归打码敏感字段。"""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        if request.url.path in PLAINTEXT_PII_PATHS:
            return response  # 明文接口由权限+审计把关
        content_type = response.headers.get("content-type", "")
        if "application/json" not in content_type or response.status_code >= 400:
            return response
        # 仅对小响应体做脱敏（大文件导出走流式接口，不经此路径）
        body = b""
        async for chunk in response.body_iterator:  # type: ignore[attr-defined]
            body += chunk
        try:
            import json

            payload = json.loads(body)
        except json.JSONDecodeError:
            return Response(content=body, status_code=response.status_code,
                            headers=dict(response.headers), media_type=response.media_type)
        masked = mask_payload(payload)
        content = json.dumps(masked, ensure_ascii=False, default=str).encode("utf-8")
        headers = dict(response.headers)
        headers["content-length"] = str(len(content))
        return Response(content=content, status_code=response.status_code, headers=headers,
                        media_type="application/json")
