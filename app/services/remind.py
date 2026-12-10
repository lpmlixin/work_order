"""催单提醒：写 notifications + audit_events，带冷却窗口防刷。

设计纪律：
- 状态为 closed / pending_review 的工单不允许催单（已完结/待客户验收）。
- 冷却窗口内重复催单返回 429，并写一条失败审计（degraded=true），留痕可查。
- 通知 recipient 默认取责任人，无责任人则取创建者；无则建单人的主管由上层决定。
"""
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AuditEvent, Notification, Ticket
from app.services.audit import write_audit


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def remind_ticket(
    db: Session,
    *,
    tenant_id: int,
    actor_id: int,
    ticket_no: str,
    note: str | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict:
    t = db.execute(
        select(Ticket).where(Ticket.tenant_id == tenant_id, Ticket.ticket_no == ticket_no)
    ).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "工单不存在")
    if t.status in ("closed", "pending_review"):
        raise HTTPException(422, f"当前状态 {t.status} 不允许催单（已完结或待客户验收）")

    # 冷却窗口：查 audit_events 里本 actor 对本单的成功催单记录
    since = _utcnow() - timedelta(minutes=settings.remind_cooldown_minutes)
    recent = db.execute(
        select(func.count()).select_from(AuditEvent).where(
            AuditEvent.tenant_id == tenant_id,
            AuditEvent.ticket_id == t.id,
            AuditEvent.action == "ticket.remind",
            AuditEvent.actor_id == actor_id,
            AuditEvent.failure_reason.is_(None),
            AuditEvent.occurred_at >= since,
        )
    ).scalar() or 0
    if recent:
        write_audit(
            db,
            tenant_id=tenant_id,
            action="ticket.remind.rejected",
            actor_id=actor_id,
            ticket_id=t.id,
            thread_id=t.ticket_no,
            detail={"reason": "cooldown", "cooldown_minutes": settings.remind_cooldown_minutes},
            failure_reason="催单冷却窗口内重复提交",
            degraded=True,
            ip=ip,
            user_agent=user_agent,
        )
        db.commit()
        raise HTTPException(
            429,
            f"催单过于频繁：{settings.remind_cooldown_minutes} 分钟内只能催单一次",
        )

    recipient = t.assignee_id or t.creator_id
    notification = Notification(
        tenant_id=tenant_id,
        ticket_id=t.id,
        recipient_id=recipient,
        channel="in_app",
        title=f"催单提醒：{t.ticket_no}",
        content=note or f"工单 {t.ticket_no} 请求加快处理（当前状态 {t.status}）",
        status="pending",
    )
    db.add(notification)
    db.flush()

    ev = write_audit(
        db,
        tenant_id=tenant_id,
        action="ticket.remind",
        actor_id=actor_id,
        ticket_id=t.id,
        thread_id=t.ticket_no,
        detail={
            "notification_id": notification.id,
            "recipient_id": recipient,
            "note": note,
            "cooldown_minutes": settings.remind_cooldown_minutes,
        },
        ip=ip,
        user_agent=user_agent,
    )
    db.commit()
    return {
        "ticket_no": t.ticket_no,
        "notification_id": notification.id,
        "recipient_id": recipient,
        "event_id": str(ev.event_id),
        "message": "催单已记录并通知责任人",
    }
