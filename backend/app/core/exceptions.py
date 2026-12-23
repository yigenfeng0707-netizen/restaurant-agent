"""统一异常与 API 错误响应约定。"""

from __future__ import annotations


class AppError(Exception):
    code = "app_error"
    http_status = 400

    def __init__(self, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class NotFoundError(AppError):
    code = "not_found"
    http_status = 404


class PermissionDeniedError(AppError):
    code = "permission_denied"
    http_status = 403


class QuotaExceededError(AppError):
    code = "quota_exceeded"
    http_status = 429


class RateLimitedError(AppError):
    code = "rate_limited"
    http_status = 429


class GuardrailBlockError(AppError):
    """护栏拦截且阻断输出。"""
    code = "guardrail_blocked"
    http_status = 200  # 业务层拦截，HTTP 仍 200，由业务字段表达转人工


class PlatformError(AppError):
    """平台接口错误（触发降级/仅记录模式）。"""
    code = "platform_error"
    http_status = 502
