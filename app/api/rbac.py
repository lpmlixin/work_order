"""V3 RBAC 管理接口：角色 CRUD（前端可自定义角色）/ 权限分配 / 用户授权。

设计纪律：
- 系统内置角色（tenant_id IS NULL）禁增禁删禁改 code/name，仅允许改 description；
  自定义角色一律挂在本租户（tenant_id = 当前租户），tenant 内 code 唯一。
- 删除自定义角色前检查引用：user_roles / notification_rules.recipients；
  有引用时拒绝（409），提示先解除绑定——避免悬空 code（V2 的 manager 教训）。
- 权限分配整组替换：effect='allow'；deny 语义暂不开放（应用层未实现 deny 优先）。
- 所有操作写审计；user_roles 授权/回收保留历史（revoked_at），不物理删除。
"""
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select

from app.db import get_db
from app.deps import CurrentUser, require_permission
from app.models import (
    NotificationRule, OrgUnit, Permission, Role, RolePermission, User, UserRole,
)
from app.schemas.rbac import (
    RoleCreate, RoleOut, RolePermissionSet, RoleUpdate, UserGrantRequest, UserRevokeRequest,
)
from app.services.audit import write_audit

router = APIRouter(prefix="/rbac", tags=["RBAC 权限管理"])

# 内置角色保护：这些码是全局的（tenant_id NULL），由种子维护，前端不可增删改
BUILTIN_ROLE_CODES = {
    "operator", "service_desk", "engineer", "dispatcher", "supervisor",
    "qc", "finance", "kb_admin", "sys_admin", "vendor", "plant_manager",
}


def _to_out(db, role: Role) -> RoleOut:
    # scalars() 返回的是 code 字符串本身，不是 Permission 对象
    perms = [
        str(code)
        for code in db.execute(
            select(Permission.code)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .where(RolePermission.role_id == role.id, RolePermission.effect == "allow")
        ).scalars().all()
    ]
    return RoleOut(
        id=int(role.id),
        tenant_id=int(role.tenant_id) if role.tenant_id is not None else None,
        code=role.code,
        name=role.name,
        scope=role.scope,
        description=role.description,
        builtin=role.tenant_id is None,
        permissions=perms,
    )


@router.get("/roles", response_model=list[RoleOut])
def list_roles(
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    """角色列表：系统内置 + 本租户自定义（含各自权限码）；已归档角色不显示。"""
    rows = db.execute(
        select(Role)
        .where(
            (Role.tenant_id.is_(None)) | (Role.tenant_id == user.tenant_id),
            Role.code.in_(BUILTIN_ROLE_CODES) | (Role.tenant_id == user.tenant_id),
            Role.archived_at.is_(None),
        )
        .order_by(Role.tenant_id.is_(None).desc(), Role.code)
    ).scalars().all()
    return [_to_out(db, r) for r in rows]


@router.get("/permissions", response_model=list[dict])
def list_permissions(
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    rows = db.execute(select(Permission).order_by(Permission.resource, Permission.code)).scalars().all()
    return [
        {"id": int(p.id), "code": p.code, "resource": p.resource,
         "action": p.action, "description": p.description}
        for p in rows
    ]


@router.post("/roles", response_model=RoleOut, status_code=201)
def create_role(
    payload: RoleCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("user:manage")),
    db=Depends(get_db),
):
    """前端自定义角色：挂本租户。内置码不允许覆盖。"""
    if payload.code in BUILTIN_ROLE_CODES:
        raise HTTPException(409, f"角色码 {payload.code} 为系统内置，不可占用")
    exists = db.execute(
        select(Role).where(
            Role.tenant_id == user.tenant_id, Role.code == payload.code
        )
    ).scalar_one_or_none()
    if exists:
        raise HTTPException(409, f"角色码 {payload.code} 已存在")
    role = Role(
        tenant_id=user.tenant_id,
        code=payload.code,
        name=payload.name,
        scope="tenant",
        description=payload.description,
    )
    db.add(role)
    db.flush()
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="rbac.role.created",
        actor_id=user.id,
        thread_id=payload.code,
        detail={"code": payload.code, "name": payload.name},
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    db.commit()
    db.refresh(role)
    return _to_out(db, role)


@router.patch("/roles/{role_id}", response_model=RoleOut)
def update_role(
    role_id: int,
    payload: RoleUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("user:manage")),
    db=Depends(get_db),
):
    role = db.execute(
        select(Role).where(
            Role.id == role_id,
            (Role.tenant_id.is_(None)) | (Role.tenant_id == user.tenant_id),
        )
    ).scalar_one_or_none()
    if not role:
        raise HTTPException(404, "角色不存在")
    if role.tenant_id is None:
        # 内置角色：仅允许改 description
        if payload.name is not None:
            raise HTTPException(403, "系统内置角色不可改名")
        if payload.description is not None:
            role.description = payload.description
    else:
        if role.tenant_id != user.tenant_id:
            raise HTTPException(403, "只能修改本租户角色")
        if payload.name is not None:
            role.name = payload.name
        if payload.description is not None:
            role.description = payload.description
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="rbac.role.updated",
        actor_id=user.id,
        thread_id=role.code,
        detail={"role_id": role_id, **payload.model_dump(exclude_unset=True)},
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    db.commit()
    db.refresh(role)
    return _to_out(db, role)


@router.delete("/roles/{role_id}", status_code=200)
def delete_role(
    role_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("user:manage")),
    db=Depends(get_db),
):
    """不可物理删除：归档角色（archived_at 落库），记录与审计均保留，可追溯。"""
    role = db.execute(
        select(Role).where(Role.id == role_id, Role.tenant_id == user.tenant_id)
    ).scalar_one_or_none()
    if not role:
        raise HTTPException(404, "角色不存在或非本租户自定义角色")
    if role.code in BUILTIN_ROLE_CODES:
        raise HTTPException(403, "系统内置角色不可删除")
    if getattr(role, "archived_at", None):
        raise HTTPException(409, "该角色已归档，无需重复操作")

    bound_users = db.execute(
        select(UserRole).where(
            UserRole.role_id == role_id, UserRole.revoked_at.is_(None)
        ).limit(1)
    ).scalar_one_or_none()
    if bound_users:
        raise HTTPException(409, "该角色仍有未回收的用户授权，请先回收")

    # 通知规则里若引用了该 code，归档后规则会悬空 → 拒绝并提示（V2 manager 教训）
    rules = db.execute(
        select(NotificationRule).where(
            NotificationRule.tenant_id == user.tenant_id,
            NotificationRule.enabled.is_(True),
        )
    ).scalars().all()
    referencing = [
        r.code for r in rules
        if role.code in (r.recipients or {}).get("roles", [])
    ]
    if referencing:
        raise HTTPException(
            409, f"角色 {role.code} 被通知规则引用：{', '.join(referencing)}，请先调整规则"
        )

    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="rbac.role.archived",
        actor_id=user.id,
        thread_id=role.code,
        detail={"code": role.code, "name": role.name, "note": "归档保留记录，不物理删除"},
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    role.archived_at = func.now()
    db.commit()
    return {"ok": True, "message": f"角色 {role.code} 已归档（保留记录，未物理删除）"}


@router.put("/roles/{role_id}/permissions", response_model=RoleOut)
def set_role_permissions(
    role_id: int,
    payload: RolePermissionSet,
    request: Request,
    user: CurrentUser = Depends(require_permission("user:manage")),
    db=Depends(get_db),
):
    """整组替换角色权限（前端勾选保存）。内置与自定义角色均可配置。"""
    role = db.execute(
        select(Role).where(
            Role.id == role_id,
            (Role.tenant_id.is_(None)) | (Role.tenant_id == user.tenant_id),
        )
    ).scalar_one_or_none()
    if not role:
        raise HTTPException(404, "角色不存在")

    perms = db.execute(
        select(Permission).where(Permission.code.in_(payload.permission_codes))
    ).scalars().all()
    unknown = set(payload.permission_codes) - {p.code for p in perms}
    if unknown:
        raise HTTPException(422, f"未知权限码：{', '.join(sorted(unknown))}")

    db.execute(
        RolePermission.__table__.delete().where(RolePermission.role_id == role_id)
    )
    for p in perms:
        db.add(RolePermission(role_id=role_id, permission_id=p.id, effect="allow"))

    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="rbac.role.permissions.set",
        actor_id=user.id,
        thread_id=role.code,
        detail={"role_id": role_id, "permissions": sorted(payload.permission_codes)},
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    db.commit()
    db.refresh(role)
    return _to_out(db, role)


@router.get("/users", response_model=list[dict])
def list_users(
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    """人员列表（本租户 active 用户）：派单、用户授权表单的下拉数据源。

    返回脱敏字段（不含密码哈希、邮箱/手机号原文）。
    """
    rows = db.execute(
        select(User)
        .where(User.tenant_id == user.tenant_id, User.status == "active")
        .order_by(User.id)
    ).scalars().all()
    roles_map: dict[int, list[str]] = {}
    urs = db.execute(
        select(UserRole).where(
            UserRole.tenant_id == user.tenant_id, UserRole.revoked_at.is_(None)
        )
    ).scalars().all()
    role_names = {int(r.id): r.code for r in db.execute(select(Role)).scalars().all()}
    for ur in urs:
        code = role_names.get(int(ur.role_id))
        if code:
            roles_map.setdefault(int(ur.user_id), []).append(code)
    org_names = {
        int(o.id): o.name
        for o in db.execute(select(OrgUnit).where(OrgUnit.tenant_id == user.tenant_id)).scalars().all()
    }
    # 仅返回脱敏字段与安全元数据；password_hash / 原始邮箱手机号绝不外传
    return [
        {
            "id": int(u.id),
            "username": u.username,
            "display_name": u.display_name,
            "org_unit_id": int(u.org_unit_id) if u.org_unit_id else None,
            "org_unit_name": org_names.get(int(u.org_unit_id)) if u.org_unit_id else None,
            "email_masked": u.email_masked,
            "phone_masked": u.phone_masked,
            "mfa_enabled": bool(u.mfa_enabled),
            "status": u.status,
            "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
            "created_at": u.created_at.isoformat() if u.created_at else None,
            "roles": roles_map.get(int(u.id), []),
        }
        for u in rows
    ]


@router.post("/users/grant", status_code=201)
def grant_role(
    payload: UserGrantRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("user:manage")),
    db=Depends(get_db),
):
    """给用户授角色（本租户用户 + 本租户可见角色）。"""
    target = db.execute(
        select(User).where(User.id == payload.user_id, User.tenant_id == user.tenant_id)
    ).scalar_one_or_none()
    if not target:
        raise HTTPException(404, "用户不存在")
    role = db.execute(
        select(Role).where(
            Role.id == payload.role_id,
            (Role.tenant_id.is_(None)) | (Role.tenant_id == user.tenant_id),
        )
    ).scalar_one_or_none()
    if not role:
        raise HTTPException(404, "角色不存在")

    active = db.execute(
        select(UserRole).where(
            UserRole.tenant_id == user.tenant_id,
            UserRole.user_id == payload.user_id,
            UserRole.role_id == payload.role_id,
            UserRole.revoked_at.is_(None),
        )
    ).scalar_one_or_none()
    if active:
        raise HTTPException(409, "该用户已持有该角色")

    ur = UserRole(
        tenant_id=user.tenant_id,
        user_id=payload.user_id,
        role_id=payload.role_id,
        org_unit_id=target.org_unit_id,
        granted_by=user.id,
    )
    db.add(ur)
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="rbac.user.granted",
        actor_id=user.id,
        detail={"user_id": payload.user_id, "role": role.code},
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    db.commit()
    return {"ok": True, "user_id": payload.user_id, "role": role.code}


@router.post("/users/revoke")
def revoke_role(
    payload: UserRevokeRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("user:manage")),
    db=Depends(get_db),
):
    """回收用户角色：置 revoked_at（保留历史，不物理删除）。"""
    ur = db.execute(
        select(UserRole).where(
            UserRole.tenant_id == user.tenant_id,
            UserRole.user_id == payload.user_id,
            UserRole.role_id == payload.role_id,
            UserRole.revoked_at.is_(None),
        )
    ).scalar_one_or_none()
    if not ur:
        raise HTTPException(404, "未找到有效的授权记录")
    from datetime import datetime, timezone
    ur.revoked_at = datetime.now(timezone.utc)
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="rbac.user.revoked",
        actor_id=user.id,
        detail={"user_id": payload.user_id, "role_id": payload.role_id},
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    db.commit()
    return {"ok": True}
