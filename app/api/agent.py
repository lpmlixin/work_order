"""B3 智能体接口：触发图 / 人工闸门续跑 / 状态查询。

纪律：
- 权限在依赖层校验（角色需 ticket:edit），不写进提示词；
- thread_id = 工单号，checkpoint 复用 PostgresSaver；
- AI 建议只写 tickets.ai_* + ai_review_status='pending'，与人工结论分离；
- 人工审批通过也不自动改业务状态——影子模式下不替代人做决策。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from langchain_core.messages import HumanMessage
from langgraph.types import Command
from pydantic import BaseModel, Field
from sqlalchemy import text as sqltext

from app.deps import CurrentUser, require_permission
from app.db import get_db, SessionLocal
from app.graph.build_b3 import build_graph_b3
from app.graph.checkpointer import make_saver
from app.services.audit import write_audit
from app.services.tickets import get_ticket

router = APIRouter(prefix="/agent", tags=["智能体 B3"])


class AgentRunRequest(BaseModel):
    ticket_no: str = Field(min_length=1, max_length=64)
    text: str | None = Field(default=None, max_length=4000)  # 不传则用工单 fault_phenomenon


class AgentResumeRequest(BaseModel):
    decision: str = Field(pattern="^(approve|reject|edit)$")
    note: str | None = Field(default=None, max_length=1000)
    draft: str | None = Field(default=None, max_length=4000)  # decision=edit 时替换草稿


class AgentOut(BaseModel):
    ticket_no: str
    stage: str
    category: str | None = None
    confidence: float | None = None
    decision: str | None = None
    draft: str | None = None
    waiting_human: bool = False
    result: str | None = None
    next: list[str] = []


def _ctx(request: Request):
    return (
        request.client.host if request.client else None,
        request.headers.get("user-agent"),
    )


def _persist_ai_fields(values: dict, tenant_id: int) -> None:
    """把 AI 建议写回 tickets.ai_*（pending），与人工结论分离。

    同时回写 stage：页面要能按「当前卡在哪个阶段」筛出待人工闸门的工单。
    """
    db = SessionLocal()
    try:
        db.execute(
            sqltext("""
                UPDATE tickets
                SET ai_category = :cat,
                    ai_confidence = CAST(:conf AS numeric(4,3)),
                    ai_evidence = CAST(:ev AS jsonb),
                    ai_review_status = 'pending',
                    stage = COALESCE(:stage, stage),
                    updated_at = now()
                WHERE ticket_no = :no AND tenant_id = :tid
            """),
            {
                "cat": values.get("category"),
                "conf": values.get("confidence") or 0,
                "ev": __import__("json").dumps(values.get("evidence", []), ensure_ascii=False),
                "stage": values.get("stage"),
                "no": values.get("ticket_no"),
                "tid": tenant_id,
            },
        )
        db.commit()
    finally:
        db.close()


@router.post("/run", response_model=AgentOut)
def run_agent(
    payload: AgentRunRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("ticket:edit")),
    db=Depends(get_db),
):
    """触发 B3 图：分类 → 起草 → 闸门（可能暂停）。"""
    ip, ua = _ctx(request)
    ticket = get_ticket(db, tenant_id=user.tenant_id, ticket_no=payload.ticket_no)
    if not ticket:
        raise HTTPException(404, "工单不存在")
    text = payload.text or str(getattr(ticket, "fault_phenomenon", "") or "")

    config = {"configurable": {"thread_id": payload.ticket_no}}
    initial = {
        "ticket_no": payload.ticket_no,
        "tenant_id": user.tenant_id,
        "status": str(getattr(ticket, "status", "raised")),
        "stage": "chief",
        "source_text": text,
        "ai_actor_id": user.id,
        "messages": [HumanMessage(content=text)],
    }
    with make_saver() as saver:
        graph = build_graph_b3(checkpointer=saver)
        graph.invoke(initial, config=config)
        snap = graph.get_state(config)

    values = snap.values or {}
    _persist_ai_fields(values, user.tenant_id)
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="agent.run",
        actor_id=user.id,
        thread_id=payload.ticket_no,
        detail={
            "stage": values.get("stage"),
            "category": values.get("category"),
            "confidence": values.get("confidence"),
            "decision": values.get("decision"),
            "waiting_human": values.get("waiting_human"),
        },
        ip=ip, user_agent=ua,
        degraded=values.get("classifier_source") == "rule_fallback",
    )
    db.commit()
    return AgentOut(
        ticket_no=payload.ticket_no,
        stage=values.get("stage", "done"),
        category=values.get("category"),
        confidence=values.get("confidence"),
        decision=values.get("decision"),
        draft=values.get("draft"),
        waiting_human=bool(values.get("waiting_human")),
        result=values.get("result"),
        next=list(snap.next or []),
    )


@router.post("/{ticket_no}/resume", response_model=AgentOut)
def resume_agent(
    ticket_no: str,
    payload: AgentResumeRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("ticket:edit")),
    db=Depends(get_db),
):
    """人工闸门续跑：approve/reject/edit + Command(resume)。"""
    ip, ua = _ctx(request)
    config = {"configurable": {"thread_id": ticket_no}}
    answer = {"decision": payload.decision, "note": payload.note or ""}
    if payload.decision == "edit" and payload.draft:
        answer["draft"] = payload.draft

    with make_saver() as saver:
        graph = build_graph_b3(checkpointer=saver)
        snap = graph.get_state(config)
        if not snap or "gate" not in (snap.next or ()):
            raise HTTPException(409, "该工单不在人工闸门等待状态")
        graph.invoke(Command(resume=answer), config=config)
        final = graph.get_state(config)

    values = final.values or {}
    _persist_ai_fields(values, user.tenant_id)
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="agent.human_decision",
        actor_id=user.id,
        thread_id=ticket_no,
        detail={
            "decision": payload.decision,
            "note": payload.note,
            "stage": values.get("stage"),
        },
        ip=ip, user_agent=ua,
    )
    db.commit()
    return AgentOut(
        ticket_no=ticket_no,
        stage=values.get("stage", "done"),
        category=values.get("category"),
        confidence=values.get("confidence"),
        decision=values.get("decision"),
        draft=values.get("draft"),
        waiting_human=bool(values.get("waiting_human")),
        result=values.get("result"),
        next=list(final.next or []),
    )


@router.get("/{ticket_no}/state", response_model=AgentOut)
def get_agent_state(
    ticket_no: str,
    user: CurrentUser = Depends(require_permission("ticket:view")),
):
    """查询图当前状态（含等待闸门时的 interrupt 载荷摘要）。"""
    config = {"configurable": {"thread_id": ticket_no}}
    with make_saver() as saver:
        graph = build_graph_b3(checkpointer=saver)
        snap = graph.get_state(config)
    if not snap or not snap.values:
        raise HTTPException(404, "该工单无智能体执行记录")
    v = snap.values
    return AgentOut(
        ticket_no=ticket_no,
        stage=v.get("stage", "done"),
        category=v.get("category"),
        confidence=v.get("confidence"),
        decision=v.get("decision"),
        draft=v.get("draft"),
        waiting_human=bool(v.get("waiting_human")),
        result=v.get("result"),
        next=list(snap.next or []),
    )
