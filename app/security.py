"""认证：JWT 签发/校验 + 密码校验。

密码校验直接用 PostgreSQL pgcrypto 的 crypt()，与种子脚本
 crypt('Init@123456', gen_salt('bf', 10)) 完全同源，避免 Python bcrypt
 与 pgcrypto 前缀（$2a$ / $2b$）兼容问题。
"""
from datetime import datetime, timedelta, timezone
from typing import Any

import jwt
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import settings


def verify_password(db: Session, tenant_id: int, username: str, password: str):
    """返回 (user_id, display_name, org_unit_id) 或 None。"""
    row = db.execute(
        text(
            """
            SELECT id, display_name, org_unit_id
            FROM users
            WHERE tenant_id = :tid AND username = :uname AND status = 'active'
              AND password_hash IS NOT NULL
              AND crypt(:pwd, password_hash) = password_hash
            """
        ),
        {"tid": tenant_id, "uname": username, "pwd": password},
    ).mappings().first()
    if not row:
        return None
    return row["id"], row["display_name"], row["org_unit_id"]


def load_identity(db: Session, tenant_id: int, user_id: int) -> tuple[list[str], list[str]]:
    """读取该用户未回收的角色码与权限码。

    V3：放开「只加载系统内置角色」的限制——租户自定义角色（r.tenant_id = :tid）
    同样生效，否则前端新建的角色登录后拿不到、等于白建。系统内置角色(NULL)与
    本租户角色都要能读，但绝不能读到别的租户角色。
    """
    roles = [
        r[0]
        for r in db.execute(
            text(
                """
                SELECT r.code FROM user_roles ur
                JOIN roles r ON r.id = ur.role_id
                WHERE ur.tenant_id = :tid AND ur.user_id = :uid
                  AND ur.revoked_at IS NULL
                  AND r.archived_at IS NULL
                  AND (r.tenant_id IS NULL OR r.tenant_id = :tid)
                """
            ),
            {"tid": tenant_id, "uid": user_id},
        ).all()
    ]
    perms = [
        p[0]
        for p in db.execute(
            text(
                """
                SELECT DISTINCT p.code
                FROM user_roles ur
                JOIN role_permissions rp ON rp.role_id = ur.role_id AND rp.effect = 'allow'
                JOIN permissions p ON p.id = rp.permission_id
                WHERE ur.tenant_id = :tid AND ur.user_id = :uid
                  AND ur.revoked_at IS NULL
                """
            ),
            {"tid": tenant_id, "uid": user_id},
        ).all()
    ]
    return roles, perms


def create_access_token(
    *,
    user_id: int,
    tenant_id: int,
    tenant_no: str,
    username: str,
    roles: list[str],
    permissions: list[str],
) -> str:
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "tid": tenant_id,
        "tno": tenant_no,
        "usr": username,
        "roles": roles,
        "perms": permissions,
        "iat": now,
        "exp": now + timedelta(minutes=settings.jwt_expire_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> dict[str, Any]:
    return jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
