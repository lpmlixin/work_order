"""业务审批接口：列表 / 详情 / 同意驳回。

权限：查询用 ticket:view（能让提交人看到自己的审批进度），
决策用 ticket:approve（调度/主管/系统管理员）。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from app.db import get_db
from app.deps import CurrentUser, require_permission
from app.services.approvals import decide_approval, get_approval, list_approvals

router = APIRouter(prefix="/approvals", tags=["业务审批"])


class ApprovalDecision(BaseModel):
    decision: str = Field(pattern="^(approve|reject)$")
    note: str | None = Field(default=None, max_length=1000)


def _ctx(request: Request):
    return (
        request.client.host if request.client else None,
        request.headers.get("user-agent"),
    )


@router.get("")
def list_(
    status: str | None = Query(default=None, pattern="^(pending|approved|rejected|expired)$"),
    ticket_no: str | None = Query(default=None, max_length=64),
    limit: int = Query(100, ge=1, le=500),
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
) -> dict[str, Any]:
    return list_approvals(
        db, tenant_id=user.tenant_id, status=status, ticket_no=ticket_no, limit=limit
    )


@router.get("/{approval_id}")
def detail(
    approval_id: int,
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
) -> dict[str, Any]:
    return get_approval(db, tenant_id=user.tenant_id, approval_id=approval_id)


@router.post("/{approval_id}/decision")
def decide(
    approval_id: int,
    payload: ApprovalDecision,
    request: Request,
    user: CurrentUser = Depends(require_permission("ticket:approve")),
    db=Depends(get_db),
) -> dict[str, Any]:
    ip, ua = _ctx(request)
    return decide_approval(
        db,
        tenant_id=user.tenant_id,
        approver_id=user.id,
        approval_id=approval_id,
        decision=payload.decision,
        note=payload.note,
        ip=ip,
        user_agent=ua,
    )
