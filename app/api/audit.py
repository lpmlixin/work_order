"""审计中心：全局审计日志查询（需求报告 5.5 证据链可审计）。

- 租户隔离；按工单号 / 动作 / 时间范围过滤。
- append-only：只读，不提供任何增删改。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

import csv
import io

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from app.db import get_db
from app.deps import CurrentUser, require_permission
from app.models import AuditEvent, Ticket

router = APIRouter(prefix="/audit", tags=["审计中心"])


@router.get("", response_model=list[dict[str, Any]])
def list_audit(
    ticket_no: str | None = None,
    action: str | None = None,
    actor_type: str | None = None,
    degraded: bool | None = None,
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    q = select(AuditEvent).where(AuditEvent.tenant_id == user.tenant_id)
    if ticket_no:
        t = db.execute(
            select(Ticket).where(
                Ticket.tenant_id == user.tenant_id, Ticket.ticket_no == ticket_no
            )
        ).scalar_one_or_none()
        if not t:
            return []
        q = q.where(AuditEvent.ticket_id == t.id)
    if action:
        q = q.where(AuditEvent.action.ilike(f"%{action}%"))
    if actor_type:
        q = q.where(AuditEvent.actor_type == actor_type)
    if degraded is not None:
        q = q.where(AuditEvent.degraded.is_(degraded))
    rows = db.execute(
        q.order_by(AuditEvent.occurred_at.desc()).limit(limit).offset(offset)
    ).scalars().all()
    return [
        {
            "id": int(e.id),
            "ticket_id": int(e.ticket_id) if e.ticket_id else None,
            "action": e.action,
            "actor_type": e.actor_type,
            "actor_id": int(e.actor_id) if e.actor_id else None,
            "thread_id": e.thread_id,
            "detail": e.detail or {},
            "failure_reason": e.failure_reason,
            "retry_count": int(e.retry_count or 0),
            "degraded": bool(e.degraded),
            "occurred_at": e.occurred_at,
        }
        for e in rows
    ]


@router.get("/export")
def export_audit(
    ticket_no: str | None = None,
    action: str | None = None,
    actor_type: str | None = None,
    degraded: bool | None = None,
    limit: int = Query(2000, ge=1, le=20000),
    user: CurrentUser = Depends(require_permission("audit:export")),
    db=Depends(get_db),
):
    """审计导出（需求 §5.5 可导出）：按工单/动作/角色过滤，CSV 带 BOM 便于 Excel 打开。"""
    q = select(AuditEvent).where(AuditEvent.tenant_id == user.tenant_id)
    if ticket_no:
        t = db.execute(
            select(Ticket).where(
                Ticket.tenant_id == user.tenant_id, Ticket.ticket_no == ticket_no
            )
        ).scalar_one_or_none()
        if not t:
            q = q.where(False)
        else:
            q = q.where(AuditEvent.ticket_id == t.id)
    if action:
        q = q.where(AuditEvent.action.ilike(f"%{action}%"))
    if actor_type:
        q = q.where(AuditEvent.actor_type == actor_type)
    if degraded is not None:
        q = q.where(AuditEvent.degraded == degraded)
    rows = db.execute(
        q.order_by(AuditEvent.occurred_at.desc()).limit(limit)
    ).scalars().all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "事件ID", "工单ID", "线程ID", "动作", "参与者类型", "参与者ID",
        "详情", "失败原因", "重试次数", "降级", "发生时间",
    ])
    for e in rows:
        writer.writerow([
            str(e.event_id), e.ticket_id or "", e.thread_id or "", e.action,
            e.actor_type, e.actor_id or "", str(e.detail or {}),
            e.failure_reason or "", e.retry_count or 0, "是" if e.degraded else "否",
            e.occurred_at.isoformat() if e.occurred_at else "",
        ])
    buf.seek(0)
    return StreamingResponse(
        iter(["\ufeff" + buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="audit_export.csv"'},
    )
