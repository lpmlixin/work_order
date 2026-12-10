"""纠错池接口：人工判定写入 feedback_corrections，供 ROC 标定与金标扩充使用。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import CurrentUser, require_permission
from app.models import FeedbackCorrection
from app.services.tickets import get_ticket

router = APIRouter(prefix="/feedback", tags=["纠错池"])


class CorrectionIn(BaseModel):
    ticket_no: str = Field(min_length=1, max_length=64)
    target: str = Field(pattern="^(category|priority|solution)$")
    kind: str = Field(pattern="^(correct|incorrect)$")
    corrected_value: dict[str, Any] | None = None
    operator_id: int | None = None


@router.post("/corrections")
def create_correction(
    payload: CorrectionIn,
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db: Session = Depends(get_db),
):
    ticket = get_ticket(db, tenant_id=user.tenant_id, ticket_no=payload.ticket_no)
    row = FeedbackCorrection(
        tenant_id=user.tenant_id,
        ticket_id=ticket.id,
        target=payload.target,
        kind=payload.kind,
        corrected_value=payload.corrected_value,
        operator_id=payload.operator_id or user.id,
        absorbed=False,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {
        "id": row.id,
        "ticket_no": payload.ticket_no,
        "target": payload.target,
        "kind": payload.kind,
        "absorbed": bool(row.absorbed),
    }
