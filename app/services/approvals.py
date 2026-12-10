"""业务审批服务：工单流转里 need_approval 的动作（如关闭→重开）先挂审批单，审批通过后才真正落状态。

与智能体人工闸门（checkpoint/resume）是两套东西：
- 智能体闸门管「工具执行前的人确认」，存 sessions/checkpoints；
- 这里管「业务状态变更的审批」，存 approvals 表，interrupt_payload 记录目标状态。
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException, status as http_status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Approval, Ticket, User
from app.services.audit import write_audit
from app.services.transitions import check_guards, get_rule, missing_field_labels, missing_fields

VALID_DECISIONS = {"approve", "reject"}


def _approval_out(db: Session, ap: Approval, ticket: Ticket | None) -> dict:
    payload = dict(ap.interrupt_payload or {})
    to_status = payload.get("to_status")
    approver = None
    if ap.approver_id:
        approver = db.execute(select(User).where(User.id == ap.approver_id)).scalar_one_or_none()
    return {
        "id": int(ap.id),
        "ticket_id": int(ap.ticket_id),
        "ticket_no": ticket.ticket_no if ticket else ap.thread_id,
        "ticket_status": ticket.status if ticket else None,
        "ticket_type": ticket.ticket_type if ticket else None,
        "fault_phenomenon": ticket.fault_phenomenon if ticket else None,
        "priority": ticket.priority if ticket else None,
        "action_type": ap.action_type,
        "to_status": to_status,
        "risk_level": ap.risk_level,
        "status": ap.status,
        "reason": payload.get("reason"),
        "interrupt_payload": payload,
        "requested_at": ap.requested_at,
        "decided_at": ap.decided_at,
        "approver_id": int(ap.approver_id) if ap.approver_id else None,
        "approver_name": (
            (approver.display_name or approver.username) if approver else None
        ),
        "opinion": ap.opinion,
        # 审批通过前必须补齐的字段（例如重开需要原单号）
        "required_fields": [],
        "missing_fields": [],
    }


def list_approvals(
    db: Session,
    *,
    tenant_id: int,
    status: str | None = None,
    ticket_no: str | None = None,
    limit: int = 100,
) -> dict:
    q = select(Approval).where(Approval.tenant_id == tenant_id)
    if status:
        q = q.where(Approval.status == status)
    if ticket_no:
        q = q.where(Approval.thread_id == ticket_no)
    rows = db.execute(q.order_by(Approval.requested_at.desc()).limit(limit)).scalars().all()

    ticket_ids = {int(r.ticket_id) for r in rows}
    tickets: dict[int, Ticket] = {}
    if ticket_ids:
        for t in db.execute(select(Ticket).where(Ticket.id.in_(ticket_ids))).scalars().all():
            tickets[int(t.id)] = t

    items = []
    for ap in rows:
        t = tickets.get(int(ap.ticket_id))
        d = _approval_out(db, ap, t)
        if t and d["to_status"]:
            d["missing_fields"] = missing_field_labels(t, d["to_status"])
            d["required_fields"] = list(missing_fields(t, d["to_status"]))
        items.append(d)
    return {"total": len(items), "items": items}


def get_approval(db: Session, *, tenant_id: int, approval_id: int) -> dict:
    ap = db.execute(
        select(Approval).where(Approval.id == approval_id, Approval.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if not ap:
        raise HTTPException(404, "审批单不存在")
    t = db.execute(select(Ticket).where(Ticket.id == ap.ticket_id)).scalar_one_or_none()
    d = _approval_out(db, ap, t)
    if t and d["to_status"]:
        d["missing_fields"] = missing_field_labels(t, d["to_status"])
        d["required_fields"] = list(missing_fields(t, d["to_status"]))
    return d


def decide_approval(
    db: Session,
    *,
    tenant_id: int,
    approver_id: int,
    approval_id: int,
    decision: str,
    note: str | None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict:
    """同意/驳回审批。同意时重新校验状态未漂移 + 字段守卫，通过后原子落状态。"""
    if decision not in VALID_DECISIONS:
        raise HTTPException(422, f"decision 必须是 {sorted(VALID_DECISIONS)} 之一")
    ap = db.execute(
        select(Approval).where(Approval.id == approval_id, Approval.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if not ap:
        raise HTTPException(404, "审批单不存在")
    if ap.status != "pending":
        raise HTTPException(http_status.HTTP_409_CONFLICT, f"审批单已是 {ap.status}，不能重复决策")

    payload = dict(ap.interrupt_payload or {})
    to_status = payload.get("to_status")
    if not to_status:
        raise HTTPException(422, "审批单缺少目标状态，无法自动执行；请驳回后重新发起")

    t = db.execute(
        select(Ticket).where(Ticket.id == ap.ticket_id, Ticket.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "关联工单不存在")

    applied_status = None
    if decision == "approve":
        # 审批期间工单状态可能被别人改过：以发起时的 from_status 为基准判断是否漂移
        expected_from = None
        if ap.action_type.startswith("transition:") and "->" in ap.action_type:
            expected_from = ap.action_type.split(":", 1)[1].split("->", 1)[0]
        if expected_from and t.status != expected_from:
            raise HTTPException(
                http_status.HTTP_409_CONFLICT,
                f"工单当前状态为 {t.status}，与审批单发起时的 {expected_from} 不一致；"
                "请驳回该审批单后重新发起流转",
            )
        rule = get_rule(db, t.status, to_status)  # 白名单校验
        check_guards(rule, t)                     # 字段守卫：缺字段直接 422，提示补录
        old = t.status
        t.status = to_status
        t.stage = to_status
        t.updated_at = datetime.now(timezone.utc)
        if to_status == "closed":
            t.closed_at = datetime.now(timezone.utc)
        if to_status == "in_progress" and t.first_response_at is None:
            t.first_response_at = datetime.now(timezone.utc)
        applied_status = to_status
        ap.status = "approved"
    else:
        old = t.status
        ap.status = "rejected"

    ap.approver_id = approver_id
    ap.opinion = note
    ap.decided_at = datetime.now(timezone.utc)

    write_audit(
        db,
        tenant_id=tenant_id,
        action="ticket.approval.decided",
        actor_id=approver_id,
        ticket_id=t.id,
        thread_id=t.ticket_no,
        detail={
            "approval_id": int(ap.id),
            "decision": decision,
            "from": old,
            "to_status": to_status,
            "applied": applied_status,
            "note": note,
            "action_type": ap.action_type,
        },
        ip=ip,
        user_agent=user_agent,
    )
    db.commit()

    # 通知失败不影响审批结果
    try:
        from app.services.notification import dispatch_event

        dispatch_event(
            db,
            tenant_id=tenant_id,
            event_type="approval.decided",
            context={
                "ticket_no": t.ticket_no,
                "status": t.status,
                "decision": decision,
                "approval_id": int(ap.id),
                "assignee_id": t.assignee_id,
                "creator_id": t.creator_id,
                "tenant_id": tenant_id,
            },
            ticket_id=t.id,
            commit=True,
        )
    except Exception:
        db.rollback()

    return {
        "approval_id": int(ap.id),
        "status": ap.status,
        "decision": decision,
        "ticket_no": t.ticket_no,
        "ticket_status": t.status,
        "applied": applied_status,
        "message": (
            f"审批通过，工单已流转：{old} → {applied_status}"
            if decision == "approve"
            else f"已驳回，工单保持 {t.status}"
        ),
    }
