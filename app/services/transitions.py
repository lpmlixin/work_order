"""状态流转守卫：读 state_transitions 白名单 + 权限码判定 + 代码级字段校验。

V3 改造：从「抽象角色别名 + Python 硬编码」改为「权限码判定」。
- 判定优先级：若调用方传入 permissions（API 层一律传）→ 走 required_permissions
  （all 全满足 + any 满足其一）；否则回退 required_role 旧逻辑，兼容服务层直调/旧测试。
- DDL 里 guard_expr 是中文说明（如「挂起原因必填」），不是可执行表达式；
  真正的字段校验在 check_guards() 按 to_status 实现，不要 eval 数据库里的中文。
"""
from dataclasses import dataclass, field

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import StateTransition, Ticket

# 旧版兼容：抽象角色别名 → 实际系统角色码。仅在未传 permissions 时回退使用。
# 种子角色：operator/service_desk/engineer/dispatcher/supervisor/qc/finance/
# kb_admin/sys_admin/vendor/plant_manager
BUSINESS_ROLES = {
    "operator", "service_desk", "engineer", "dispatcher", "supervisor",
    "qc", "finance", "kb_admin", "vendor", "plant_manager",
}
ROLE_ALIASES: dict[str, set[str]] = {
    "agent": BUSINESS_ROLES,
    "supervisor": {"supervisor"},
    "system": {"sys_admin", "supervisor"},
    "customer": {"operator", "service_desk"},
    "qc": {"qc", "supervisor"},
}

# 流转前置字段守卫的「只读描述」，供进度接口下发给前端：
# 前端据此在点击流转前提示补录，而不是等后端 422；审批页同样复用它做完备性检查。
# 与 check_guards() 的实际校验保持一一对应，改这里必须同步改 check_guards()。
REQUIRED_FIELDS: dict[str, list[str]] = {
    "reviewing": ["fault_phenomenon", "asset_or_customer"],
    "awaiting": ["suspend_reason"],
    "completed": ["solution"],
    "closed": ["root_cause", "solution"],
    "reopened": ["parent_ticket_id"],
}
FIELD_LABELS: dict[str, str] = {
    "fault_phenomenon": "故障现象",
    "asset_or_customer": "关联资产或客户",
    "suspend_reason": "挂起原因",
    "solution": "处理方案",
    "root_cause": "根本原因",
    "parent_ticket_id": "原单号（关联原工单）",
}


def missing_fields(ticket: Ticket, to_status: str) -> list[str]:
    """返回该目标状态尚未补齐的字段码；空列表表示可以流转。"""
    out: list[str] = []
    for f in REQUIRED_FIELDS.get(to_status, []):
        if f == "asset_or_customer":
            if not (ticket.asset_id or ticket.customer_id):
                out.append(f)
            continue
        v = getattr(ticket, f, None)
        if v is None or (isinstance(v, str) and not v.strip()):
            out.append(f)
    return out


def missing_field_labels(ticket: Ticket, to_status: str) -> list[str]:
    return [FIELD_LABELS.get(f, f) for f in missing_fields(ticket, to_status)]


@dataclass(frozen=True)
class TransitionRule:
    from_status: str
    to_status: str
    guard_expr: str
    required_role: str | None
    required_permissions: dict = field(default_factory=lambda: {"all": [], "any": []})
    need_approval: bool = False
    description: str | None = None


def get_rule(db: Session, from_status: str, to_status: str) -> TransitionRule:
    row = db.execute(
        select(StateTransition).where(
            StateTransition.from_status == from_status,
            StateTransition.to_status == to_status,
        )
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"非法流转：{from_status} → {to_status}（不在白名单）",
        )
    rp = row.required_permissions or {}
    return TransitionRule(
        from_status=row.from_status,
        to_status=row.to_status,
        guard_expr=row.guard_expr or "",
        required_role=row.required_role,
        required_permissions={
            "all": list(rp.get("all") or []),
            "any": list(rp.get("any") or []),
        },
        need_approval=bool(row.need_approval),
        description=row.description,
    )


def _check_permissions(rule: TransitionRule, permissions: tuple[str, ...]) -> None:
    """V3 主判定：all 全部满足即可放行；否则 any 满足其一也可放行（越权/替代通道）。

    all 与 any 是 OR 关系：any 里的码（如 flow:admin_override）用于替代主权限，
    而不是叠加要求。这样超级权限、二选一审批角色才能生效。
    """
    rp = rule.required_permissions or {}
    all_codes = rp.get("all") or []
    any_codes = rp.get("any") or []
    if not all_codes and not any_codes:
        return  # 无权限要求
    pset = set(permissions)
    if "*" in pset:
        return  # 超级通配（sys_admin）拥有一切权限
    if all_codes and all(c in pset for c in all_codes):
        return  # 主权限全满足
    if any_codes and (pset & set(any_codes)):
        return  # 替代/越权通道满足
    # 都不满足 → 403，提示两条路径
    hints = []
    if all_codes:
        hints.append("需全部权限：" + ", ".join(all_codes))
    if any_codes:
        hints.append("或任一权限：" + ", ".join(any_codes))
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"流转 {rule.from_status}→{rule.to_status} " + "；".join(hints),
    )


def _check_legacy_role(rule: TransitionRule, roles: tuple[str, ...]) -> None:
    """V2 兼容回退：按 required_role 抽象别名判定（服务层直调未传 permissions 时用）。"""
    if not rule.required_role:
        return
    allowed: set[str] = set()
    for token in rule.required_role.split(","):
        token = token.strip()
        allowed |= ROLE_ALIASES.get(token, {token})
    if not (set(roles) & allowed):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"流转 {rule.from_status}→{rule.to_status} 需要角色：{rule.required_role}",
        )


def check_role(
    rule: TransitionRule,
    roles: tuple[str, ...],
    permissions: tuple[str, ...] | None = None,
) -> None:
    """流转权限守卫。

    permissions 非 None（API 层一律传）→ 走权限码判定（数据驱动，支持自定义角色）；
    permissions 为 None（旧服务层直调/测试）→ 回退 required_role 抽象别名判定。
    """
    if permissions is not None:
        _check_permissions(rule, permissions)
    else:
        _check_legacy_role(rule, roles)


def check_assignee(
    rule: TransitionRule,
    ticket: Ticket,
    actor_id: int,
    permissions: tuple[str, ...] | None,
) -> None:
    """责任人守卫：接单/完工/恢复等执行动作只能由责任人本人做。

    管理员凭 flow:admin_override 可代接（代班/异常兜底），其余人即使持有
    flow:accept 也不得操作他人工单——避免「派给谁都能接」导致责任不清。
    仅对执行类状态生效，复核/验收/重开等不受影响。
    """
    if rule.to_status not in ("in_progress", "completed", "awaiting"):
        return
    if permissions and "flow:admin_override" in permissions:
        return
    if ticket.assignee_id and int(ticket.assignee_id) != int(actor_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"该工单责任人为用户 #{ticket.assignee_id}，仅责任人本人可"
                f"{rule.to_status}；管理员可用 flow:admin_override 代操作"
            ),
        )


def check_guards(rule: TransitionRule, ticket: Ticket) -> None:
    """按目标状态做字段守卫；与 DDL CHECK 约束互为双保险。"""
    to = rule.to_status
    if to == "reviewing" and not (ticket.fault_phenomenon or "").strip():
        raise HTTPException(422, "提交复核前必须填写故障现象")
    if to == "reviewing" and not (ticket.asset_id or ticket.customer_id):
        raise HTTPException(422, "提交复核前必须关联资产或客户（禁止自由文本）")
    if to == "awaiting" and not (ticket.suspend_reason or "").strip():
        raise HTTPException(422, "挂起必须填写原因（等备件/停机窗口/客户确认）")
    if to == "completed" and not (ticket.solution or "").strip():
        raise HTTPException(422, "完工必须填写处理方案")
    if to == "closed":
        if not (ticket.root_cause or "").strip() or not (ticket.solution or "").strip():
            raise HTTPException(422, "关闭前必须填写根因与解决方案")
    if to == "reopened" and ticket.parent_ticket_id is None:
        raise HTTPException(422, "重开工单必须引用原单号（parent_ticket_id）")
