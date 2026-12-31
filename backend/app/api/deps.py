"""API 依赖注入：认证、租户上下文、权限。

E1-02：平台角色与租户角色权限域隔离；平台能力使用 `platform:*` 权限。
E1-01：每次请求校验账号状态与 token_version；禁用/登出/改密后旧 access 立即失效。
"""

from __future__ import annotations

from typing import Annotated

import jwt
from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.security import decode_token
from app.core.tenant import TenantContext, set_tenant_context
from app.db.session import get_db

logger = get_logger("app.api.deps")

PLATFORM_ROLES = frozenset({"platform_founder", "platform_ops", "platform_cs"})

PERMISSIONS = {
    "platform_founder": {"*"},
    "platform_ops": {
        "platform:tenant:read",
        "platform:tenant:write",
        "platform:quota:read",
        "platform:quota:write",
        "platform:report:read",
        "platform:ops:read",
        "platform:ops:write",
        "platform:billing:write",
        "platform:ticket:read",
        "platform:session:read",
        "platform:audit:read",
    },
    "platform_cs": {"platform:ticket:read", "platform:session:read"},
    "tenant_admin": {
        "tenant:read",
        "tenant:write",
        "kb:read",
        "kb:write",
        "script:read",
        "script:write",
        "export:apply",
        "export:approve",
        "audit:read",
        "privacy:handle",
        "forecast:write",
        "report:read",
        "quota:read",
        "billing:write",
        "ticket:read",
        "session:read",
        "order:read",
        "order:write",
        "review:read",
        "review:write",
        "menu:write",
        "store:write",
        "staff:read",
        "staff:write",
        "print:write",
        "printer:write",
    },
    "tenant_staff": {
        "ticket:read", "session:read", "kb:read", "order:read", "order:write",
        "review:read", "review:write", "print:write",
    },
}

MINIAPP_PERMS = frozenset(
    {
        "tenant:read", "session:read", "ticket:read", "kb:read", "forecast:write",
        "order:read", "order:write", "menu:write", "store:write",
        "review:read", "review:write", "print:write",
    }
)
SENSITIVE_TOKEN_SCOPES = frozenset({"2fa", "2fa_login", "pwd_change"})
# 管理后台会话 Cookie（httpOnly；魔搭 ms.show 的 WAF 会拦截所有 Bearer 头）
ACCESS_COOKIE_NAME = "ra_access"


class Principal:
    def __init__(self, claims: dict) -> None:
        self.claims = claims
        sub = str(claims.get("sub") or "")
        # miniapp 令牌 sub 形如 "mini:xxxx"（非数字），按类型解析防 ValueError 500
        _, _, numeric = sub.partition(":")
        self.user_id = int(numeric) if numeric.isdigit() else (int(sub) if sub.isdigit() else 0)
        self.tenant_id = claims.get("tenant_id")
        self.role = claims.get("role", "tenant_staff")
        self.scope = claims.get("scope", "admin")
        self.perms = PERMISSIONS.get(self.role, set())
        self.name = claims.get("name")
        self.phone_mac = claims.get("phone_mac")

    @property
    def is_platform(self) -> bool:
        return self.role in PLATFORM_ROLES and self.scope == "admin"

    def has(self, perm: str) -> bool:
        # scope 命名空间隔离：
        # - 2FA/改密 challenge 是一次性中间态，绝不可当作访问令牌
        # - miniapp 令牌是设备级（sub=mini:xxx），权限与 role 无关：只允许门店端
        #   只读类接口 + 备货反馈，禁访管理接口
        if self.scope == "2fa" or self.scope in SENSITIVE_TOKEN_SCOPES:
            return False
        if self.scope == "tenant_miniapp":
            return perm in MINIAPP_PERMS
        return "*" in self.perms or perm in self.perms

    def to_tenant_context(self) -> TenantContext | None:
        if self.tenant_id is None:
            return None
        return TenantContext(tenant_id=int(self.tenant_id), role=self.role)


async def get_current_principal(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
    x_access_token: Annotated[str | None, Header()] = None,
) -> Principal:
    # 依次尝试 Authorization / X-Access-Token / Cookie：
    # 魔搭 ms.show 网关会拦截客户端 Bearer，且会给转发请求注入自己的 Authorization，
    # 因此不能只认第一个候选值——只接受能通过签名校验的那个令牌。
    candidates: list[str] = []
    if authorization and authorization.startswith("Bearer "):
        candidates.append(authorization.split(" ", 1)[1])
    if x_access_token:
        candidates.append(x_access_token)
    cookie_token = request.cookies.get(ACCESS_COOKIE_NAME, "")
    if cookie_token:
        candidates.append(cookie_token)

    claims: dict | None = None
    failed = 0
    for raw in candidates:
        token = raw.strip().strip('"').strip("'")
        if not token:
            continue
        try:
            claims = decode_token(token, expected_type="access")
            break
        except jwt.PyJWTError:
            failed += 1
    if claims is None:
        if not candidates or failed == 0:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "缺少认证令牌")
        logger.warning("令牌解码失败", candidates=len(candidates))
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "认证令牌无效或已过期")
    scope = claims.get("scope")
    if scope in SENSITIVE_TOKEN_SCOPES:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "该令牌仅限认证中间步骤使用")

    claims = dict(claims)
    # 账号状态与 token_version 每次请求校验（禁用/登出/改密后立即失效）。
    if scope != "tenant_miniapp":
        sub = str(claims.get("sub") or "")
        if not sub.isdigit() or int(sub) <= 0:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "认证令牌无效")
        from app.db.session import AsyncSessionFactory
        from app.db.tenant import without_tenant_filter
        from app.models.tenant import User

        with without_tenant_filter():
            async with AsyncSessionFactory() as session:
                user = await session.get(User, int(sub))
        if user is None or user.status != "active":
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "账号不可用")
        if int(claims.get("tv") or 0) != int(user.token_version or 1):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "认证令牌已失效，请重新登录")
        claims["name"] = user.name
        claims["phone_mac"] = user.phone_mac

    principal = Principal(claims)
    request.state.principal = principal
    # 建立租户上下文（租户级接口用；webhook/ops 自行设置）
    set_tenant_context(None)
    if principal.tenant_id is not None and not principal.is_platform:
        set_tenant_context(principal.to_tenant_context())
    return principal


def require_perm(perm: str):
    async def _checker(principal: Principal = Depends(get_current_principal)) -> Principal:
        if not principal.has(perm):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"缺少权限 {perm}")
        return principal

    return _checker


def require_any_perm(*perms: str):
    async def _checker(principal: Principal = Depends(get_current_principal)) -> Principal:
        if not any(principal.has(perm) for perm in perms):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"缺少权限 {' / '.join(perms)}")
        return principal

    return _checker


def require_platform_perm(perm: str):
    async def _checker(principal: Principal = Depends(get_current_principal)) -> Principal:
        if not principal.is_platform or not principal.has(perm):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "仅平台角色可执行该操作")
        return principal

    return _checker


def ensure_tenant_scope(principal: Principal, tenant_id: int) -> None:
    """租户角色仅可操作自身租户；平台角色可跨租户（平台操作应写审计）。"""
    if principal.is_platform:
        return
    if principal.tenant_id is None or int(principal.tenant_id) != int(tenant_id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权操作其他租户")


def require_tenant_id(principal: Principal) -> int:
    if principal.is_platform or principal.tenant_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "该接口仅限租户账号")
    return int(principal.tenant_id)


async def get_current_tenant_id(principal: Principal = Depends(get_current_principal)) -> int:
    if principal.tenant_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "非租户级令牌")
    return int(principal.tenant_id)


DbSession = Annotated[AsyncSession, Depends(get_db)]
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]
