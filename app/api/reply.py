"""对客回复接口 V3.1：审核后发布 / 查询发布记录。

风险纪律：
- 权限层要求 ticket:reply（发布是显式的人工对客动作）；
- 服务层再校验 checkpoint 闸门 human_decision（双保险，接口放行≠闸门放行）；
- AI 起草接口(agent)与发布接口(reply)分离，AI 无发布权限。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import CurrentUser, require_permission
from app.services.reply import ReplyGateError, list_replies, publish_reply

router = APIRouter(prefix="/replies", tags=["对客回复 V3.1"])


class PublishRequest(BaseModel):
    reviewer_note: str | None = Field(default=None, max_length=1000)
    channel: str = Field(default="in_app", pattern="^(in_app|sms|email|im)$")


class ReplyOut(BaseModel):
    published: bool
    replay: bool = False
    reply_id: int | None = None
    comment_id: int | None = None
    ticket_no: str
    decision: str | None = None
    sent_at: str | None = None
    notify: dict[str, Any] | None = None


@router.post("/{ticket_no}/publish", response_model=ReplyOut)
def publish(
    ticket_no: str,
    payload: PublishRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("ticket:reply")),
    db: Session = Depends(get_db),
):
    """客服在审核通过后显式发布对客回复（幂等）。"""
    try:
        result = publish_reply(
            db,
            tenant_id=user.tenant_id,
            actor_id=user.id,
            ticket_no=ticket_no,
            reviewer_note=payload.reviewer_note,
            channel=payload.channel,
            ip=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
        )
    except ReplyGateError as e:
        raise HTTPException(409, str(e))
    return result


@router.get("/{ticket_no}", response_model=list[dict[str, Any]])
def replies(
    ticket_no: str,
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db: Session = Depends(get_db),
):
    """查询工单的对客回复发布记录。"""
    return list_replies(db, tenant_id=user.tenant_id, ticket_no=ticket_no)
