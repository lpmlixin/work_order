"""FastAPI 依赖：当前用户、权限校验、租户上下文。

纪律：权限在依赖层校验，绝不写进提示词。
"""
from dataclasses import dataclass

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import get_db
from app.security import decode_access_token

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")


@dataclass(frozen=True)
class CurrentUser:
    id: int
    tenant_id: int
    tenant_no: str
    username: str
    roles: tuple[str, ...]
    permissions: tuple[str, ...]

    def has(self, code: str) -> bool:
        # '*' 为超级通配权限码（sys_admin 专属）：持有即拥有一切权限
        return code in self.permissions or "*" in self.permissions

    def require(self, code: str) -> None:
        if not self.has(code):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"缺少权限：{code}",
            )


def get_current_user(token: str = Depends(oauth2_scheme)) -> CurrentUser:
    try:
        p = decode_access_token(token)
        return CurrentUser(
            id=int(p["sub"]),
            tenant_id=int(p["tid"]),
            tenant_no=str(p["tno"]),
            username=str(p["usr"]),
            roles=tuple(p.get("roles", [])),
            permissions=tuple(p.get("perms", [])),
        )
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="登录凭证无效或已过期",
            headers={"WWW-Authenticate": "Bearer"},
        )


def require_permission(code: str):
    """用法：user: CurrentUser = Depends(require_permission("ticket:view"))"""
    def _dep(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        user.require(code)
        return user
    return _dep


def require_any_permission(*codes: str):
    def _dep(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if any(user.has(c) for c in codes):
            return user
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="缺少权限：" + " 或 ".join(codes),
        )
    return _dep


def require_flow_actor():
    """流转入口的粗粒度门禁：能编辑工单，或持有任一 flow:* 权限。

    细粒度「这一跳能不能转」仍由 state_transitions.required_permissions 判定，
    避免入口写死 ticket:edit 把质检员（flow:acceptance_*）、财务等流程角色挡在外面。
    """
    def _dep(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if user.has("ticket:edit") or "*" in user.permissions or any(
            p.startswith("flow:") for p in user.permissions
        ):
            return user
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="缺少权限：ticket:edit 或任一 flow:* 流程权限",
        )
    return _dep


def get_db_with_tenant(
    user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> tuple[Session, int]:
    """阶段一：应用层带 tenant_id 过滤，RLS 未启用。"""
    db.execute(
        text("SELECT set_config('app.tenant_id', :tid, false)"),
        {"tid": str(user.tenant_id)},
    )
    return db, user.tenant_id
