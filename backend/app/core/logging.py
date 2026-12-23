"""结构化日志（structlog）：JSON 输出 + 个人信息默认过滤（方案 6.2）。

规则：日志默认过滤/打码 L3/L4 字段；L4（顾客手机号）一律不得出现在日志中。
"""

from __future__ import annotations

import logging
import re
import sys
from typing import Any

import structlog

# L4：手机号（11 位，1 开头）；身份证（15/18 位）；银行卡（12-19 位数字）
_PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("phone", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("idcard", re.compile(r"(?<!\d)\d{15}(?:\d{2}[0-9Xx])?(?!\d)")),
    ("bankcard", re.compile(r"(?<!\d)\d{12,19}(?!\d)")),
)

# 需要整体打码的日志字段名（L3/L4 字段名命中即打码）
_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "phone", "mobile", "phone_number",
        "id_card", "idcard",
        "contact", "address_detail",
        "openid", "unionid",
        "secret", "token", "api_key", "password", "credential",
        "wechat_secret", "app_secret",
    }
)

_MASK = "***"


def mask_value(key: str, value: Any) -> Any:
    """对 L3/L4 字段名整体打码；对自由文本做正则脱敏。"""
    if value is None:
        return value
    lowered = key.lower()
    for token in ("phone", "mobile", "idcard", "id_card", "secret", "token", "api_key", "password", "credential", "openid"):
        if token in lowered:
            return _MASK
    if isinstance(value, str):
        return scrub_text(value)
    return value


def scrub_text(text: str) -> str:
    """正则脱敏：手机号保留前三后二，证件号/卡号整体打码。"""
    def _phone(m: re.Match[str]) -> str:
        s = m.group(0)
        return f"{s[:3]}****{s[-2:]}"
    text = _PII_PATTERNS[0][1].sub(_phone, text)
    text = _PII_PATTERNS[1][1].sub(_MASK, text)
    text = _PII_PATTERNS[2][1].sub(_MASK, text)
    return text


def _scrub_deep(value: Any) -> Any:
    """递归脱敏：dict/list 中的字符串做 PII 正则替换（评审 P1：嵌套结构也漏 PII）。"""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, dict):
        return {k: (_MASK if k in _SENSITIVE_KEYS else _scrub_deep(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_deep(v) for v in value]
    return value


def _pii_processor(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """structlog 处理器：对事件字典做个人信息过滤（含 event 文本与嵌套结构）。"""
    out: dict[str, Any] = {}
    for key, value in event_dict.items():
        if key in _SENSITIVE_KEYS:
            out[key] = _MASK
        elif isinstance(value, str):
            # 评审 P1：event 消息文本同样脱敏（"顾客 138xxx..." 会明文落日志）
            out[key] = scrub_text(value)
        elif isinstance(value, (dict, list, tuple)):
            out[key] = _scrub_deep(value)
        else:
            out[key] = value
    return out


def setup_logging(json_output: bool = True, level: str = "INFO") -> None:
    """初始化日志：生产 JSON，开发console 彩色。"""
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=getattr(logging, level.upper(), logging.INFO),
    )

    processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        _pii_processor,
    ]
    if json_output:
        processors.append(structlog.processors.JSONRenderer(ensure_ascii=False))
    else:
        processors.append(structlog.dev.ConsoleRenderer(colors=True))

    structlog.configure(
        processors=processors,
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str = __name__) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)
