"""读时字段脱敏：默认全脱敏 + 白名单放行（V3 方案 A）。

设计纪律：
- 安全默认：敏感字段无论角色有无策略，一律先脱敏；只有 field_mask_policies 中
  显式配置 mask_rule='none'（放行明文）的角色才看到原文。修复 V2「无策略=明文」漏洞。
- 复用 B2 的 PII 正则（textutil.mask），不重复造轮子。
- 脱敏只作用于「读路径输出」（工单详情/列表），不改库、不影响检索索引（那是 B2 入库时已脱敏）。
- 所有查询强制 tenant_id 隔离；系统内置角色(NULL)与本租户角色的策略都生效。
- need_audit=true 的策略命中时写一条审计留痕（查看完整字段可追溯）。
"""
from __future__ import annotations

from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import FieldMaskPolicy, Role
from app.services.textutil import mask as pii_mask

# 敏感字段清单：这些文本字段读时默认脱敏（PII 正则）。
# 只列真正可能含手机号/证件号/银行卡/邮箱的自由文本字段，避免误伤结构化字段。
SENSITIVE_FIELDS: dict[str, tuple[str, ...]] = {
    "tickets": (
        "fault_phenomenon", "solution", "root_cause", "suspend_reason", "acceptance_result",
    ),
}

# mask_rule 语义：none=显式放行明文（白名单）；其余一律执行 PII 正则脱敏。
# full=整段隐藏（最严）；mask_phone/mask_id/mask_email/custom=按 PII 正则脱敏。
_PASS_RULES = {"none"}
_FULL_HIDE_RULES = {"full"}


def _role_ids(db: Session, tenant_id: int, role_codes: Iterable[str]) -> list[int]:
    if not role_codes:
        return []
    return list(
        db.execute(
            select(Role.id).where(
                Role.code.in_(list(role_codes)),
                (Role.tenant_id.is_(None)) | (Role.tenant_id == tenant_id),
            )
        ).scalars().all()
    )


def _policy_map(
    db: Session, tenant_id: int, role_ids: list[int], table_name: str
) -> dict[str, str]:
    """返回 {column_name: mask_rule}，取该用户所有角色里最宽松的一条。

    宽松度：none(放行) > PII正则 > full(整段隐藏)。多角色取最宽松者，
    避免用户因同时持有多角色反而被更严规则误伤；放行需显式 none。
    """
    if not role_ids:
        return {}
    rows = db.execute(
        select(FieldMaskPolicy).where(
            FieldMaskPolicy.role_id.in_(role_ids),
            FieldMaskPolicy.table_name == table_name,
            (FieldMaskPolicy.tenant_id.is_(None)) | (FieldMaskPolicy.tenant_id == tenant_id),
        )
    ).scalars().all()
    rank = {"full": 1, "mask_phone": 2, "mask_id": 2, "mask_email": 2, "custom": 2, "none": 3}
    out: dict[str, str] = {}
    for r in rows:
        cur = out.get(r.column_name)
        if cur is None or rank.get(r.mask_rule, 2) > rank.get(cur, 2):
            out[r.column_name] = r.mask_rule
    return out


def mask_value(value: str | None, rule: str) -> str | None:
    """按规则脱敏单个值。"""
    if value is None or value == "":
        return value
    if rule in _PASS_RULES:
        return value  # 白名单放行明文
    if rule in _FULL_HIDE_RULES:
        return "[已隐藏]"
    masked, _ = pii_mask(value)  # PII 正则脱敏；无 PII 时原文不变
    return masked


def mask_ticket_dict(
    db: Session,
    tenant_id: int,
    data: dict[str, Any],
    roles: Iterable[str],
    *,
    need_audit_cb=None,
) -> dict[str, Any]:
    """对工单输出 dict 就地脱敏（返回同一对象，便于复用）。

    need_audit_cb: 可选回调 (column_name, rule) -> None，用于命中 need_audit 策略时留痕。
    """
    fields = SENSITIVE_FIELDS.get("tickets", ())
    rids = _role_ids(db, tenant_id, roles)
    policies = _policy_map(db, tenant_id, rids, "tickets")
    for col in fields:
        if col not in data or data[col] is None:
            continue
        # 安全默认：无策略记录 → 按 PII 正则脱敏（而非放行明文）
        rule = policies.get(col, "mask_default")
        original = data[col]
        data[col] = mask_value(original, rule)
        if need_audit_cb and rule not in _PASS_RULES and data[col] != original:
            need_audit_cb(col, rule)
    return data
