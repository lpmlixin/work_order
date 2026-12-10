"""审计写入：audit_events 只能 INSERT（表上有 RULE 禁 UPDATE/DELETE）。"""
from typing import Any
from uuid import uuid4

from sqlalchemy.orm import Session

from app.models import AuditEvent
from app.services.netutil import valid_ip


def write_audit(
    db: Session,
    *,
    tenant_id: int,
    action: str,
    actor_type: str = "agent",
    actor_id: int | None = None,
    ticket_id: int | None = None,
    thread_id: str | None = None,
    checkpoint_id: str | None = None,
    detail: dict[str, Any] | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    failure_reason: str | None = None,
    retry_count: int = 0,
    degraded: bool = False,
    commit: bool = False,
) -> AuditEvent:
    ev = AuditEvent(
        event_id=uuid4(),
        tenant_id=tenant_id,
        ticket_id=ticket_id,
        thread_id=thread_id,
        checkpoint_id=checkpoint_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        detail=detail or {},
        ip_address=valid_ip(ip),
        user_agent=user_agent,
        failure_reason=failure_reason,
        retry_count=retry_count,
        degraded=degraded,
    )
    db.add(ev)
    if commit:
        db.commit()
    else:
        db.flush()  # 与主业务同一事务，保证证据链原子性
    return ev
