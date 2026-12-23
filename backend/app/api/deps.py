"""API 依赖注入：认证、租户上下文、权限。"""

from __future__ import annotations

from typing import Annotated

import jwt
from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decode_token
from app.core.tenant import TenantContext, set_tenant_context
from app.db.session import get_db

PERMISSIONS = {
    "platform_founder": {"*"},
    "platform_ops": {"tenant:read", "tenant:write", "quota:write", "report:read"},
    "platform_cs": {"ticket:read", "session:read"},
    "tenant_admin": {"tenant:read", "tenant:write", "kb:write", "script:write", "export:apply",
                     "export:approve", "audit:read", "privacy:handle", "forecast:write"},
    "tenant_staff": {"ticket:read", "session:read", "kb:read"},
}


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

    def has(self, perm: str) -> bool:
        # scope 命名空间隔离：
        # - 2FA challenge 是一次性绑定/登录中间态，绝不可当作访问令牌
        # - miniapp 令牌是设备级（sub=mini:xxx），权限与 role 无关：只允许门店端
        #   只读类接口 + 备货反馈，禁访管理接口
        if self.scope == "2fa":
            return False
        if self.scope == "tenant_miniapp":
            return perm in ("tenant:read", "session:read", "ticket:read", "kb:read", "forecast:write")
        return "*" in self.perms or perm in self.perms

    def to_tenant_context(self) -> TenantContext | None:
        if self.tenant_id is None:
            return None
        return TenantContext(tenant_id=int(self.tenant_id), role=self.role)


async def get_current_principal(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> Principal:
    if authorization is None or not authorization.startswith("Bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "缺少认证令牌")
    token = authorization.split(" ", 1)[1]
    try:
        claims = decode_token(token, expected_type="access")  # 评审 P1：refresh 不可当 access 用
    except jwt.PyJWTError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "认证令牌无效或已过期") from None
    if claims.get("scope") == "2fa":
        # 2FA challenge 仅用于 /admin/auth/2fa/bind，不可作为任何资源访问令牌
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "该令牌仅限双因素绑定使用")
    principal = Principal(claims)
    request.state.principal = principal
    # 建立租户上下文（租户级接口用；webhook/ops 自行设置）
    if principal.tenant_id is not None:
        set_tenant_context(principal.to_tenant_context())
    return principal


def require_perm(perm: str):
    async def _checker(principal: Principal = Depends(get_current_principal)) -> Principal:
        if not principal.has(perm):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"缺少权限 {perm}")
        return principal

    return _checker


async def get_current_tenant_id(principal: Principal = Depends(get_current_principal)) -> int:
    if principal.tenant_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "非租户级令牌")
    return int(principal.tenant_id)


DbSession = Annotated[AsyncSession, Depends(get_db)]
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]
