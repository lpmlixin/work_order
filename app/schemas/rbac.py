"""V3 RBAC 管理出入参：角色 CRUD / 权限分配 / 用户授权。"""
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

# 角色 code 规范：小写字母/数字/下划线，便于与 JWT roles、通知规则里的 code 对齐
_CODE_RE = r"^[a-z][a-z0-9_]{1,63}$"


class RoleCreate(BaseModel):
    code: str = Field(pattern=_CODE_RE, max_length=64, description="角色码（小写，租户内唯一）")
    name: str = Field(min_length=1, max_length=64)
    description: str | None = None


class RoleUpdate(BaseModel):
    """系统内置角色（tenant_id NULL）仅允许改 description 展示信息，禁改 code/name。"""
    name: str | None = Field(default=None, max_length=64)
    description: str | None = None


class RoleOut(BaseModel):
    id: int
    tenant_id: int | None = None
    code: str
    name: str
    scope: str
    description: str | None = None
    builtin: bool = False
    permissions: list[str] = []

    model_config = {"from_attributes": True}


class RolePermissionSet(BaseModel):
    """整组替换角色的权限码（前端勾选保存）。"""
    permission_codes: list[str] = Field(default_factory=list)


class UserGrantRequest(BaseModel):
    user_id: int
    role_id: int


class UserRevokeRequest(BaseModel):
    user_id: int
    role_id: int


class PermissionOut(BaseModel):
    id: int
    code: str
    resource: str
    action: str
    description: str | None = None

    model_config = {"from_attributes": True}
