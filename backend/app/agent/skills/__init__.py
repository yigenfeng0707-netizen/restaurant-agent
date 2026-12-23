"""技能统一接口与注册表（spec 03 §3）。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from app.agent.state import DialogContext
from app.core.logging import get_logger
from app.core.tenant import TenantContext

logger = get_logger("app.agent.skills")


@dataclass
class SkillResult:
    """技能执行结果。"""

    text: str = ""
    need_handoff: bool = False
    handoff_reason: str = ""
    usage_tokens: int = 0
    meta: dict[str, Any] = field(default_factory=dict)


def parse_json_output(content: str) -> dict[str, Any] | None:
    """解析模型 JSON 输出（容错：剥离代码块/多余文本）；失败返回 None。"""
    text = (content or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*", "", text).strip()
        text = re.sub(r"```$", "", text).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def fallback_result(reason: str) -> SkillResult:
    """技能异常统一兜底：返回兜底文本并标记转人工，不抛错。"""
    return SkillResult(
        text="抱歉，客服暂时开小差了，已为您转接门店负责人，请稍等。",
        need_handoff=True,
        handoff_reason=reason[:64],
    )


# 技能名 → 执行函数（延迟注册，避免循环导入）
_SKILL_REGISTRY: dict[str, Any] = {}


def register_skill(name: str) -> Any:
    """技能注册装饰器。"""

    def decorator(func: Any) -> Any:
        _SKILL_REGISTRY[name] = func
        return func

    return decorator


def get_skill(name: str) -> Any | None:
    """按技能名获取执行函数；未注册时触发各技能模块导入。"""
    if name not in _SKILL_REGISTRY:
        _import_skill_modules()
    return _SKILL_REGISTRY.get(name)


def _import_skill_modules() -> None:
    """懒加载全部技能模块（注册到 _SKILL_REGISTRY）。"""
    try:
        from app.agent.skills import (  # noqa: F401
            brief,
            complaint,
            escalate,
            kb_qa,
            reservation,
            urge,
        )
    except Exception as e:  # noqa: BLE001
        logger.error("技能模块加载失败", error=str(e))


__all__ = [
    "DialogContext",
    "SkillResult",
    "TenantContext",
    "fallback_result",
    "get_skill",
    "parse_json_output",
    "register_skill",
]
