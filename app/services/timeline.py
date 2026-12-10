"""工单时间线与进度查询。

设计纪律：
- 不新建表：audit_events 已是「只追加不可改」的全量留痕，天然是 timeline 数据源。
- 所有查询强制带 tenant_id；通过 ticket_no → ticket.id 反查，避免跨租户。
- 进度中的「下一步可流转」从 state_transitions 白名单推导，不硬编码状态机。
"""
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Approval, AuditEvent, StateTransition, Ticket
from app.services.transitions import REQUIRED_FIELDS, missing_fields

# audit action → 时间线可读标题；未知 action 用原文兜底
ACTION_LABELS: dict[str, str] = {
    "ticket.create": "工单创建",
    "ticket.patch": "信息更新",
    "ticket.transition": "状态流转",
    "ticket.transition.pending_approval": "提交审批（人工闸门）",
    "ticket.assign": "派单 / 转派",
    "ticket.remind": "催单提醒",
    "ticket.approval.decided": "审批结论",
    "ticket.comment": "新增备注",
}

# 时间线里对业务无意义的内部事件（可按需调整）
HIDDEN_ACTIONS: set[str] = set()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _minutes_between(a: datetime, b: datetime) -> float:
    return round((b - a).total_seconds() / 60, 1)


def get_timeline(
    db: Session,
    *,
    tenant_id: int,
    ticket_no: str,
    action_filter: str | None = None,
    limit: int = 100,
    offset: int = 0,
    ticket: Ticket | None = None,
) -> list[dict[str, Any]]:
    """从 audit_events 投影工单时间线（正序：早 → 晚）。"""
    t = ticket or db.execute(
        select(Ticket).where(Ticket.tenant_id == tenant_id, Ticket.ticket_no == ticket_no)
    ).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "工单不存在")

    q = (
        select(AuditEvent)
        .where(AuditEvent.tenant_id == tenant_id, AuditEvent.ticket_id == t.id)
        .order_by(AuditEvent.occurred_at.asc(), AuditEvent.id.asc())
    )
    if action_filter:
        q = q.where(AuditEvent.action == action_filter)
    else:
        for hidden in HIDDEN_ACTIONS:
            q = q.where(AuditEvent.action != hidden)
    rows = db.execute(q.offset(offset).limit(limit)).scalars().all()

    result: list[dict[str, Any]] = []
    for ev in rows:
        detail = dict(ev.detail or {})
        title = ACTION_LABELS.get(ev.action, ev.action)
        description = None
        if ev.action == "ticket.transition":
            description = f"{detail.get('from', '?')} → {detail.get('to', '?')}"
            if detail.get("applied") and detail["applied"] != detail.get("to"):
                description += f"（实际停在 {detail['applied']}，等待人工闸门）"
        elif ev.action == "ticket.assign":
            description = f"责任人 {detail.get('from')} → {detail.get('to')}"
        elif ev.action == "ticket.patch":
            description = "更新字段：" + "、".join(detail.get("changed_fields", []))
        elif ev.action == "ticket.remind":
            description = detail.get("note") or "请求加快处理"
        elif ev.action == "ticket.create":
            description = f"{detail.get('ticket_type', '工单')} / {detail.get('priority', '')}"

        result.append({
            "id": ev.id,
            "event_id": str(ev.event_id),
            "action": ev.action,
            "title": title,
            "description": description,
            "actor_type": ev.actor_type,
            "actor_id": ev.actor_id,
            "detail": detail,
            "degraded": bool(ev.degraded),
            "failure_reason": ev.failure_reason,
            "occurred_at": ev.occurred_at,
        })
    return result


def get_progress(
    db: Session,
    *,
    tenant_id: int,
    ticket_no: str,
    roles: tuple[str, ...] = (),
    permissions: tuple[str, ...] | None = None,
    ticket: Ticket | None = None,
) -> dict[str, Any]:
    """进度查询：当前状态 + SLA + 已走过节点 + 下一步可流转动作。"""
    t = ticket or db.execute(
        select(Ticket).where(Ticket.tenant_id == tenant_id, Ticket.ticket_no == ticket_no)
    ).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "工单不存在")

    now = _now()
    created = t.created_at
    if created and created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)

    # 已到达的状态节点（从审计里抽 transition 的 to）
    nodes = db.execute(
        select(AuditEvent.detail).where(
            AuditEvent.tenant_id == tenant_id,
            AuditEvent.ticket_id == t.id,
            AuditEvent.action == "ticket.transition",
        ).order_by(AuditEvent.occurred_at.asc())
    ).scalars().all()
    visited: list[str] = ["raised"]
    for d in nodes:
        to = (d or {}).get("to")
        if to and to not in visited:
            visited.append(to)
    if t.status not in visited:
        visited.append(t.status)

    # 下一步可流转（白名单 + 当前角色可判定）
    rules = db.execute(
        select(StateTransition).where(StateTransition.from_status == t.status)
    ).scalars().all()
    next_actions: list[dict[str, Any]] = []
    for r in rules:
        allowed: bool | None = None
        rp = r.required_permissions or {}
        all_codes = rp.get("all") or []
        any_codes = rp.get("any") or []
        if permissions is not None and (all_codes or any_codes):
            # V3 主判定：all 全满足 或 any 满足其一（与 transitions._check_permissions 一致）
            pset = set(permissions)
            ok = "*" in pset or (
                (bool(all_codes) and all(c in pset for c in all_codes)) or
                (bool(any_codes) and bool(pset & set(any_codes)))
            )
            allowed = bool(ok)
        elif r.required_role:
            # V2 兼容回退（未传 permissions 时）
            roleset: set[str] = set()
            for token in r.required_role.split(","):
                token = token.strip()
                roleset |= ROLE_ALIASES.get(token, {token})
            allowed = bool(set(roles) & roleset) if roles else None
        next_actions.append({
            "to_status": r.to_status,
            "description": r.description,
            "guard_expr": r.guard_expr,
            "required_role": r.required_role,
            "required_permissions": {"all": all_codes, "any": any_codes},
            "need_approval": bool(r.need_approval),
            "allowed_for_current_user": allowed,
            # 流转前必须补齐的字段码与当前缺失项；前端据此在点击时先跳编辑页
            "required_fields": REQUIRED_FIELDS.get(r.to_status, []),
            "missing_fields": missing_fields(t, r.to_status),
        })

    # 待审批单：同一工单同一动作已提交审批时，前端应禁用该流转按钮，避免重复生成
    pending_approvals: list[dict[str, Any]] = []
    for ap in db.execute(
        select(Approval).where(
            Approval.tenant_id == tenant_id,
            Approval.ticket_id == t.id,
            Approval.status == "pending",
        ).order_by(Approval.requested_at.desc())
    ).scalars().all():
        payload = dict(ap.interrupt_payload or {})
        pending_approvals.append({
            "approval_id": int(ap.id),
            "to_status": payload.get("to_status"),
            "action_type": ap.action_type,
            "requested_at": ap.requested_at,
            "reason": payload.get("reason"),
        })

    # SLA
    sla: dict[str, Any] = {"deadline": None, "remaining_minutes": None, "overdue": None}
    if t.sla_deadline:
        dl = t.sla_deadline
        if dl.tzinfo is None:
            dl = dl.replace(tzinfo=timezone.utc)
        remaining = _minutes_between(now, dl)
        sla = {
            "deadline": dl,
            "remaining_minutes": remaining,
            "overdue": remaining < 0,
        }

    return {
        "ticket_no": t.ticket_no,
        "status": t.status,
        "stage": t.stage,
        "priority": t.priority,
        "assignee_id": t.assignee_id,
        "creator_id": t.creator_id,
        "created_at": t.created_at,
        "updated_at": t.updated_at,
        "first_response_at": t.first_response_at,
        "closed_at": t.closed_at,
        "age_minutes": _minutes_between(created, now) if created else None,
        "sla": sla,
        "visited_statuses": visited,
        "next_actions": next_actions,
        "pending_approvals": pending_approvals,
        "progress_pct": _progress_pct(t.status),
    }


# 状态机进度百分比（面向看板展示，非业务精确值）
_STATUS_ORDER = [
    "raised", "reviewing", "assigned", "in_progress",
    "completed", "pending_review", "closed",
]


def _progress_pct(status: str) -> int:
    if status in ("awaiting", "reopened"):
        return 60
    if status in _STATUS_ORDER:
        idx = _STATUS_ORDER.index(status)
        return round((idx + 1) / len(_STATUS_ORDER) * 100)
    return 0
