"""工单确定性业务服务：建单 / 查询 / 编辑 / 流转 / 派单。

设计纪律：
- 所有查询强制带 tenant_id（阶段一 RLS 未启用）。
- 状态变更必须经过 state_transitions 白名单 + 角色 + 字段守卫。
- 每次写操作同一事务内写 audit_events，保证证据链原子性。
"""
from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Approval, Ticket
from app.services.audit import write_audit
from app.services.transitions import (
    TransitionRule, check_assignee, check_guards, check_role, get_rule,
)


def _ticket_no(seq: int = 0) -> str:
    """工单号 = GD + MMDDHHMMSS + 2 位同秒序号（seq=0 时省略，保持历史格式）。

    同秒并发建单必须区分，否则唯一键冲突会把正常建单打成 409。
    """
    base = "GD" + datetime.now().strftime("%m%d%H%M%S")
    return base if seq == 0 else f"{base}{seq:02d}"


def create_ticket(
    db: Session,
    *,
    tenant_id: int,
    creator_id: int,
    payload,
    creator_role: str | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> Ticket:
    base = dict(
        tenant_id=tenant_id,
        source_channel=payload.source_channel,
        ticket_type=payload.ticket_type,
        fault_phenomenon=payload.fault_phenomenon,
        priority=payload.priority,
        impact_scope=payload.impact_scope,
        product_model=payload.product_model,
        serial_no=payload.serial_no,
        asset_id=payload.asset_id,
        customer_id=payload.customer_id,
        org_unit_id=payload.org_unit_id,
        status="raised",
        stage="chief",
        creator_id=creator_id,
        created_by_role=creator_role,
        ai_review_status="pending",
    )
    ticket: Ticket | None = None
    for seq in range(10):
        candidate = Ticket(ticket_no=_ticket_no(seq), **base)
        try:
            with db.begin_nested():
                db.add(candidate)
                db.flush()
            ticket = candidate
            break
        except IntegrityError:
            if candidate in db:
                db.expunge(candidate)
            continue
    if ticket is None:
        db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "工单号连续冲突，请稍后重试（同秒建单过多）",
        )
    write_audit(
        db,
        tenant_id=tenant_id,
        action="ticket.create",
        actor_id=creator_id,
        ticket_id=ticket.id,
        thread_id=ticket.ticket_no,
        detail={"ticket_type": payload.ticket_type, "priority": payload.priority},
        ip=ip,
        user_agent=user_agent,
    )
    db.commit()
    return ticket


def list_tickets(
    db: Session,
    *,
    tenant_id: int,
    page: int = 1,
    page_size: int = 20,
    status_filter: str | None = None,
    priority: str | None = None,
    assignee_id: int | None = None,
) -> tuple[int, list[Ticket]]:
    q = select(Ticket).where(Ticket.tenant_id == tenant_id)
    if status_filter:
        # 支持逗号分隔多状态（质检候选 = completed + pending_review），保证统一排序与分页
        statuses = [s.strip() for s in status_filter.split(",") if s.strip()]
        if len(statuses) == 1:
            q = q.where(Ticket.status == statuses[0])
        elif statuses:
            q = q.where(Ticket.status.in_(statuses))
    if priority:
        q = q.where(Ticket.priority == priority)
    if assignee_id is not None:
        q = q.where(Ticket.assignee_id == assignee_id)
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = db.execute(
        q.order_by(Ticket.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
    ).scalars().all()
    return total, list(rows)


def get_ticket(db: Session, tenant_id: int, ticket_no: str) -> Ticket:
    t = db.execute(
        select(Ticket).where(
            Ticket.tenant_id == tenant_id, Ticket.ticket_no == ticket_no
        )
    ).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "工单不存在")
    return t


PATCH_FIELDS = {
    "fault_phenomenon", "priority", "impact_scope", "product_model", "serial_no",
    "asset_id", "customer_id", "root_cause", "solution", "downtime_minutes",
    "suspend_reason", "acceptance_result", "work_hours", "parent_ticket_id",
}


def patch_ticket(
    db: Session,
    *,
    tenant_id: int,
    actor_id: int,
    ticket_no: str,
    patch,
    ip: str | None = None,
    user_agent: str | None = None,
) -> Ticket:
    t = get_ticket(db, tenant_id, ticket_no)
    data = patch.model_dump(exclude_unset=True)
    changed = {k: v for k, v in data.items() if k in PATCH_FIELDS and getattr(t, k) != v}
    if not changed:
        return t
    for k, v in changed.items():
        setattr(t, k, v)
    t.updated_at = datetime.now(timezone.utc)
    write_audit(
        db,
        tenant_id=tenant_id,
        action="ticket.patch",
        actor_id=actor_id,
        ticket_id=t.id,
        thread_id=t.ticket_no,
        detail={"changed_fields": sorted(changed)},
        ip=ip,
        user_agent=user_agent,
    )
    db.commit()
    return t


def transition_ticket(
    db: Session,
    *,
    tenant_id: int,
    actor_id: int,
    roles: tuple[str, ...],
    ticket_no: str,
    to_status: str,
    reason: str | None = None,
    interrupt_payload: dict | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    permissions: tuple[str, ...] | None = None,
) -> tuple[Ticket, TransitionRule, Approval | None]:
    t = get_ticket(db, tenant_id, ticket_no)
    rule = get_rule(db, t.status, to_status)
    # V3：API 层传 permissions → 走权限码判定；未传则回退 required_role（兼容旧测试）
    check_role(rule, roles, permissions)
    check_assignee(rule, t, actor_id, permissions)
    check_guards(rule, t)

    approval: Approval | None = None
    if rule.need_approval:
        action_type = f"transition:{t.status}->{to_status}"
        # 幂等：同一工单同一动作已有待审批单时直接复用，避免重复点击堆积审批单
        existing = db.execute(
            select(Approval).where(
                Approval.tenant_id == tenant_id,
                Approval.ticket_id == t.id,
                Approval.action_type == action_type,
                Approval.status == "pending",
            )
        ).scalars().first()
        if existing:
            existing._reused = True  # 供 API 层区分「新建」与「重复提交」
            return t, rule, existing
        # interrupt 前移到不可逆动作之前：先落审批申请，状态不变
        approval = Approval(
            tenant_id=tenant_id,
            ticket_id=t.id,
            action_type=action_type,
            risk_level="high",
            status="pending",
            thread_id=t.ticket_no,
            interrupt_payload=interrupt_payload or {"reason": reason, "to_status": to_status},
        )
        db.add(approval)
        db.flush()
        target_status = t.status  # 等待人工闸门，状态冻结
        action = "ticket.transition.pending_approval"
    else:
        target_status = to_status
        action = "ticket.transition"

    old = t.status
    t.status = target_status
    # 审批挂起期间状态冻结，stage 也要保持原值，否则详情页会显示已到达目标节点
    if not approval:
        t.stage = to_status
    t.updated_at = datetime.now(timezone.utc)
    if to_status == "closed":
        t.closed_at = datetime.now(timezone.utc)
    if to_status == "in_progress" and t.first_response_at is None:
        t.first_response_at = datetime.now(timezone.utc)
    # 恢复处理 = 本次挂起结束：清空挂起原因，下次挂起必须重新说明；
    # 旧原因仍完整保留在本次 transition 的审计 detail 里，不丢证据。
    if to_status == "in_progress" and old == "awaiting":
        t.suspend_reason = None
    # AI 建议的人工复核联动：主管复核通过 = 认可 AI 建议分类；退回补录 = AI 建议未被采纳
    if old == "reviewing" and to_status == "assigned":
        t.ai_review_status = "approved"
    elif old == "reviewing" and to_status == "raised":
        t.ai_review_status = "rejected"

    write_audit(
        db,
        tenant_id=tenant_id,
        action=action,
        actor_id=actor_id,
        ticket_id=t.id,
        thread_id=t.ticket_no,
        detail={
            "from": old,
            "to": to_status,
            "applied": target_status,
            "guard_expr": rule.guard_expr,
            "reason": reason,
            "approval_id": approval.id if approval else None,
        },
        ip=ip,
        user_agent=user_agent,
    )
    db.commit()

    # 事件通知：规则表里配了「谁该被通知」，这里只负责把事件发出去
    try:
        from app.services.notification import dispatch_event

        ctx = {
            "ticket_no": t.ticket_no,
            "status": t.status,
            "from": old,
            "to": to_status,
            "priority": str(t.priority or ""),
            "ticket_type": t.ticket_type,
            "assignee_id": t.assignee_id,
            "creator_id": t.creator_id,
            "tenant_id": tenant_id,
        }
        if approval:
            dispatch_event(db, tenant_id=tenant_id, event_type="approval.pending",
                           context=ctx, ticket_id=t.id, commit=False)
        if to_status == "reviewing":
            # 提交复核：通知有复核权限的角色（规则 REVIEW-PENDING，收件人主管/调度/客服台）
            dispatch_event(db, tenant_id=tenant_id, event_type="review.pending",
                           context=ctx, ticket_id=t.id, commit=False)
        if to_status == "reopened":
            dispatch_event(db, tenant_id=tenant_id, event_type="ticket.reopened",
                           context=ctx, ticket_id=t.id, commit=False)
        db.commit()
    except Exception:  # 通知失败不影响流转本身，但要留痕便于排查
        import logging
        logging.getLogger("app.ticket").exception(
            "流转后事件通知投递失败 ticket_no=%s to=%s", t.ticket_no, to_status)
        db.rollback()

    return t, rule, approval


def assign_ticket(
    db: Session,
    *,
    tenant_id: int,
    actor_id: int,
    ticket_no: str,
    assignee_id: int,
    reason: str | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> Ticket:
    t = get_ticket(db, tenant_id, ticket_no)
    if t.status not in ("reviewing", "assigned", "in_progress"):
        raise HTTPException(422, f"当前状态 {t.status} 不允许派单")
    old = t.assignee_id
    t.assignee_id = assignee_id
    t.updated_at = datetime.now(timezone.utc)
    write_audit(
        db,
        tenant_id=tenant_id,
        action="ticket.assign",
        actor_id=actor_id,
        ticket_id=t.id,
        thread_id=t.ticket_no,
        detail={"from": old, "to": assignee_id, "reason": reason},
        ip=ip,
        user_agent=user_agent,
    )
    db.commit()

    # 事件通知：派单后告知责任人本人（dynamic 收件人取 context.assignee_id）
    try:
        from app.services.notification import dispatch_event

        dispatch_event(
            db,
            tenant_id=tenant_id,
            event_type="ticket.assigned",
            context={
                "ticket_no": t.ticket_no,
                "status": t.status,
                "assignee_id": int(t.assignee_id) if t.assignee_id else None,
                "creator_id": t.creator_id,
                "tenant_id": tenant_id,
            },
            ticket_id=t.id,
            commit=False,
        )
        db.commit()
    except Exception:  # 通知失败不影响派单本身
        db.rollback()

    return t
