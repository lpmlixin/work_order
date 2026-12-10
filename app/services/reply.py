"""对客回复发布服务：AI 草稿 → 人工闸门审核 → 客服显式发送。

风险纪律（Boss 2026-12-01 确认）：
- AI 永不直接对客发送：草稿只落 tickets.ai_* (pending) 与内部备注(is_draft=true)；
- 发布前置条件：checkpoint 图状态里 human_decision ∈ {approve, edit} 且 waiting_human=false
  （闸门已过）；reject / 未审核 / 图未跑 一律拒绝；
- 定稿内容一律取 checkpoint state.draft（edit 决策时 gate 已把编辑稿写回 state），
  客服传入的 content 仅用于比对确认，防止绕过审核链路塞任意内容；
- 幂等键 = sha256(tenant_id|ticket_no|decision|content)，重复点击不重复发送；
- 发布 = ticket_replies(sent) + ticket_comments(visibility=customer,is_draft=false)
  + 通知规则(ticket.reply.published → 报修人) + 审计（append-only）。
"""
from __future__ import annotations

import hashlib
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Ticket, TicketComment, TicketReply
from app.services.audit import write_audit
from app.services.notification import dispatch_event


class ReplyGateError(Exception):
    """闸门未通过或状态不一致，禁止发布。"""


def _idempotency_key(tenant_id: int, ticket_no: str, decision: str, content: str) -> str:
    raw = f"{tenant_id}|{ticket_no}|{decision}|{content}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:96]


def load_gate_state(config: dict) -> dict[str, Any]:
    """读取 B3 checkpoint 的闸门状态；无记录视为未审核。"""
    from app.graph.build_b3 import build_graph_b3
    from app.graph.checkpointer import make_saver

    with make_saver() as saver:
        graph = build_graph_b3(checkpointer=saver)
        snap = graph.get_state(config)
    if not snap or not snap.values:
        raise ReplyGateError("该工单没有智能体执行记录，无法发布回复")
    v = snap.values or {}
    return v


def verify_gate(values: dict[str, Any]) -> str:
    """校验闸门：必须人工 approve/edit 后才可发布。返回最终定稿内容。"""
    if values.get("waiting_human"):
        raise ReplyGateError("工单仍在人工闸门等待中，尚未审核，禁止发布")
    decision = str(values.get("human_decision") or "")
    if decision not in ("approve", "edit"):
        raise ReplyGateError(
            f"人工决策为 '{decision or '未审核'}'，仅 approve/edit 后可发布；reject 或未审核一律拒绝"
        )
    draft = str(values.get("draft") or "").strip()
    if not draft:
        raise ReplyGateError("定稿草稿为空，禁止发送空回复")
    return draft


def publish_reply(
    db: Session,
    *,
    tenant_id: int,
    actor_id: int,
    ticket_no: str,
    reviewer_note: str | None = None,
    channel: str = "in_app",
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """审核后发布对客回复（幂等）。返回 {published, reply_id, replay}。"""
    if not settings.reply_publish_enabled:
        raise ReplyGateError("REPLY_PUBLISH_ENABLED=false，发布功能关闭")

    ticket = db.execute(
        select(Ticket).where(Ticket.tenant_id == tenant_id, Ticket.ticket_no == ticket_no)
    ).scalar_one_or_none()
    if ticket is None:
        raise ReplyGateError("工单不存在或不属于当前租户")

    # 1. 闸门校验：以 checkpoint 为准，不信前端
    values = load_gate_state({"configurable": {"thread_id": ticket_no}})
    draft = verify_gate(values)
    decision = str(values.get("human_decision"))

    key = _idempotency_key(tenant_id, ticket_no, decision, draft)

    # 2. 幂等：同键已发布 → 直接返回既有结果（重复点击/网络重试安全）
    existing = db.execute(
        select(TicketReply).where(
            TicketReply.tenant_id == tenant_id, TicketReply.idempotency_key == key
        )
    ).scalar_one_or_none()
    if existing:
        return {
            "published": True,
            "replay": True,
            "reply_id": int(existing.id),
            "ticket_no": ticket_no,
            "decision": existing.human_decision,
            "sent_at": existing.sent_at,
        }

    # 3. 落库：对客回复 + 对客可见的评论记录（同一事务）
    reply = TicketReply(
        tenant_id=tenant_id,
        ticket_id=int(ticket.id),
        ticket_no=ticket_no,
        content=draft,
        ai_draft=str(values.get("draft") or "") if decision == "approve" else None,
        human_decision=decision,
        reviewer_id=actor_id,
        reviewer_note=reviewer_note,
        channel=channel,
        status="sent",
        idempotency_key=key,
        evidence=values.get("evidence") or [],
    )
    db.add(reply)
    comment = TicketComment(
        tenant_id=tenant_id,
        ticket_id=int(ticket.id),
        author_id=actor_id,
        author_type="agent",
        content=draft,
        visibility="customer",
        is_draft=False,
    )
    db.add(comment)
    db.flush()

    # 4. 通知（规则表驱动，低风险写操作直接执行；matched=0 不报错）
    notify = dispatch_event(
        db,
        tenant_id=tenant_id,
        event_type="ticket.reply.published",
        context={
            "ticket_no": ticket_no,
            "reply_excerpt": draft[:80],
            "decision": decision,
        },
        ticket_id=int(ticket.id),
        commit=False,
    )

    # 5. 审计（append-only 证据链）
    write_audit(
        db,
        tenant_id=tenant_id,
        action="ticket.reply.published",
        actor_type="agent",  # 客服是 agent 角色；枚举无 'user'
        actor_id=actor_id,
        ticket_id=int(ticket.id),
        thread_id=ticket_no,
        detail={
            "reply_id": int(reply.id),
            "comment_id": int(comment.id),
            "decision": decision,
            "content_sha": hashlib.sha256(draft.encode("utf-8")).hexdigest()[:16],
            "channel": channel,
            "notify_matched": notify["matched"],
            "notify_recipients": notify["recipients"],
        },
        ip=ip,
        user_agent=user_agent,
    )
    db.commit()
    return {
        "published": True,
        "replay": False,
        "reply_id": int(reply.id),
        "comment_id": int(comment.id),
        "ticket_no": ticket_no,
        "decision": decision,
        "notify": {"matched": notify["matched"], "recipients": notify["recipients"]},
    }


def list_replies(db: Session, *, tenant_id: int, ticket_no: str) -> list[dict[str, Any]]:
    rows = db.execute(
        select(TicketReply)
        .where(TicketReply.tenant_id == tenant_id, TicketReply.ticket_no == ticket_no)
        .order_by(TicketReply.sent_at.desc())
    ).scalars().all()
    return [
        {
            "reply_id": int(r.id),
            "ticket_no": r.ticket_no,
            "content": r.content,
            "ai_draft": r.ai_draft,
            "human_decision": r.human_decision,
            "reviewer_id": int(r.reviewer_id) if r.reviewer_id else None,
            "channel": r.channel,
            "status": r.status,
            "sent_at": r.sent_at,
        }
        for r in rows
    ]
