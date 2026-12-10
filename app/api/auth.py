"""认证接口：登录 / 登出 / 当前用户。"""
from datetime import datetime, timedelta, timezone
import hashlib

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select, text, update

from app.config import settings
from app.db import get_db
from app.deps import CurrentUser, get_current_user, oauth2_scheme
from app.models import LoginSession, Tenant, User
from app.schemas.auth import LoginRequest, LoginResponse, MeResponse
from app.security import create_access_token, load_identity, verify_password
from app.services.audit import write_audit
from app.services.netutil import valid_ip

router = APIRouter(prefix="/auth", tags=["认证"])


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@router.post("/login", response_model=LoginResponse)
def login(payload: LoginRequest, request: Request, db=Depends(get_db)):
    tenant = db.execute(
        select(Tenant).where(Tenant.tenant_no == payload.tenant_no)
    ).scalar_one_or_none()
    if not tenant or tenant.status != "active":
        raise HTTPException(401, "租户不存在或已停用")

    verified = verify_password(db, tenant.id, payload.username, payload.password)
    if not verified:
        write_audit(
            db,
            tenant_id=tenant.id,
            action="auth.login.failed",
            actor_type="agent",
            detail={"username": payload.username},
            failure_reason="用户名或密码错误",
            ip=valid_ip(request.client.host if request.client else None),
            user_agent=request.headers.get("user-agent"),
            commit=True,
        )
        raise HTTPException(401, "用户名或密码错误")

    user_id, display_name, _ = verified
    roles, perms = load_identity(db, tenant.id, user_id)
    token = create_access_token(
        user_id=user_id,
        tenant_id=tenant.id,
        tenant_no=tenant.tenant_no,
        username=payload.username,
        roles=roles,
        permissions=perms,
    )
    db.add(
        LoginSession(
            tenant_id=tenant.id,
            user_id=user_id,
            token_hash=_token_hash(token),
            ip_address=valid_ip(request.client.host if request.client else None),
            device=request.headers.get("user-agent", "")[:128],
            expires_at=datetime.now(timezone.utc)
            + timedelta(minutes=settings.jwt_expire_minutes),
        )
    )
    db.execute(
        update(User).where(User.id == user_id).values(last_login_at=datetime.now(timezone.utc))
    )
    write_audit(
        db,
        tenant_id=tenant.id,
        action="auth.login",
        actor_id=user_id,
        detail={"username": payload.username, "roles": roles},
        ip=valid_ip(request.client.host if request.client else None),
        user_agent=request.headers.get("user-agent"),
    )
    db.commit()
    return LoginResponse(
        access_token=token,
        expires_in=settings.jwt_expire_minutes * 60,
        user_id=user_id,
        username=payload.username,
        display_name=display_name,
        tenant_id=tenant.id,
        roles=roles,
        permissions=perms,
        mfa_enabled=bool(
            db.execute(select(User.mfa_enabled).where(User.id == user_id)).scalar()
        ),
    )


@router.post("/logout")
def logout(
    token: str = Depends(oauth2_scheme),
    user: CurrentUser = Depends(get_current_user),
    db=Depends(get_db),
):
    db.execute(
        update(LoginSession)
        .where(
            LoginSession.token_hash == _token_hash(token),
            LoginSession.tenant_id == user.tenant_id,
        )
        .values(revoked_at=datetime.now(timezone.utc))
    )
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="auth.logout",
        actor_id=user.id,
        detail={"username": user.username},
    )
    db.commit()
    return {"ok": True}


@router.get("/me", response_model=MeResponse)
def me(user: CurrentUser = Depends(get_current_user)):
    return MeResponse(
        user_id=user.id,
        username=user.username,
        tenant_id=user.tenant_id,
        tenant_no=user.tenant_no,
        roles=list(user.roles),
        permissions=list(user.permissions),
    )
