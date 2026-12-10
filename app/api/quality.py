"""质检智能体接口：触发复核 / 查询结论。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import CurrentUser, require_permission
from app.models import QcInspection, Ticket
from app.services.audit import write_audit
from app.services.quality import review_ticket

router = APIRouter(prefix="/quality", tags=["质检智能体"])


class ReviewRequest(BaseModel):
    force: bool = Field(default=False, description="忽略幂等指纹强制重检")

    @field_validator("force", mode="before")
    @classmethod
    def coerce_force(cls, v):
        """兜底：前端误传事件对象/空串时按 false 处理，避免普通质检被 422 挡住。"""
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on")
        return False if v is not None else False


@router.post("/{ticket_no}/review")
def review(
    ticket_no: str,
    body: ReviewRequest,
    user: CurrentUser = Depends(require_permission("ticket:edit")),
    db: Session = Depends(get_db),
    request: Request = None,
) -> dict[str, Any]:
    try:
        result = review_ticket(
            db, tenant_id=user.tenant_id, ticket_no=ticket_no, force=body.force
        )
    except ValueError as e:
        raise HTTPException(404, str(e))

    t = db.execute(
        select(Ticket).where(Ticket.tenant_id == user.tenant_id, Ticket.ticket_no == ticket_no)
    ).scalar_one_or_none()
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="qc.ai_review",
        actor_type="agent",  # 枚举无 'user'；人工复核视为 agent 主体
        actor_id=user.id,
        ticket_id=int(t.id) if t else None,
        thread_id=ticket_no,
        detail={
            "result": result["result"],
            "source": result["source"],
            "issues": result["issues"],
            "inspection_id": result["inspection_id"],
            "idempotent": result["idempotent"],
            "auto_closed": result["auto_closed"],
            "force": body.force,
        },
        degraded=bool(result["degraded"]),
        ip=request.client.host if request and request.client else None,
        user_agent=request.headers.get("user-agent") if request else None,
    )
    db.commit()
    return result


@router.get("/{ticket_no}/result")
def latest_result(
    ticket_no: str,
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    t = db.execute(
        select(Ticket).where(Ticket.tenant_id == user.tenant_id, Ticket.ticket_no == ticket_no)
    ).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "工单不存在")
    rows = db.execute(
        select(QcInspection)
        .where(
            QcInspection.tenant_id == user.tenant_id,
            QcInspection.ticket_id == int(t.id),
        )
        .order_by(QcInspection.id.desc())
    ).scalars().all()
    ai = next((r for r in rows if r.inspector_id is None), None)
    human = next((r for r in rows if r.inspector_id is not None), None)

    def _pack(r: QcInspection | None) -> dict[str, Any] | None:
        if not r:
            return None
        import json
        try:
            detail = json.loads(r.conclusion or "{}")
        except Exception:
            detail = {}
        return {
            "inspection_id": int(r.id),
            "result": r.result,
            "defect_category": r.defect_category,
            "conclusion": detail,
            "inspected_at": r.inspected_at,
        }

    return {
        "ticket_no": ticket_no,
        "ai_suggestion": _pack(ai),
        "human_review": _pack(human),
    }
