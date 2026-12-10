"""B3 图节点：chief 路由 + LLM 分类器 + RAG 起草 + 人工闸门。

设计：
- 保留 app.graph.nodes（规则版）作影子对照，本文件是 B3 新链路。
- 每个需要 DB 的节点自己开短 session（checkpoint 不能序列化 Session）。
- gate 在不可逆动作之前 interrupt（报告 5.3）：载荷含动作/草稿/证据/置信度，
  审核员看到的是模型真实意图；resume 后从断点继续。
"""
from __future__ import annotations

from langchain_core.messages import AIMessage
from langgraph.graph import END
from langgraph.types import Command, interrupt

from app.db import SessionLocal
from app.graph.state import TicketGraphState
from app.services.classifier import classify_llm
from app.services.draft import draft as rag_draft


def _text(state: TicketGraphState) -> str:
    t = state.get("source_text") or ""
    if t:
        return t
    for m in reversed(state.get("messages", [])):
        c = getattr(m, "content", "")
        if c and not str(c).startswith("chief"):
            return str(c)
    return ""


def chief(state: TicketGraphState) -> Command:
    """中枢按 stage 显式路由（不靠字段真值，避免空 draft 反复重进 drafter）。"""
    stage = state.get("stage", "")
    if stage in ("", "chief", "start") and not state.get("category"):
        return Command(goto="classifier", update={"stage": "classifier"})
    if stage == "classifier":
        return Command(goto="drafter", update={"stage": "drafter"})
    if stage == "drafter":
        if state.get("waiting_human"):
            return Command(goto="gate", update={"stage": "gate"})
    # stage == gate_resumed / done / 其它 → 收尾
    return Command(
        goto=END,
        update={
            "stage": "done",
            "result": (
                f"{state['ticket_no']} 分类={state['category']} "
                f"置信度={state.get('confidence', 0):.3f} "
                f"分档={state.get('decision', '-')} "
                f"人工={state.get('human_decision', '未介入')}"
            ),
            "messages": [AIMessage(content="chief → 收尾")],
        },
    )


def classifier_node(state: TicketGraphState) -> dict:
    """LLM 分类（失败自动降级规则版），输出四信号置信度与分档。"""
    text = _text(state)
    result, meta = classify_llm(text)
    return {
        "category": result["category"],
        "priority": result["priority"],
        "confidence": result["confidence"],
        "confidence_detail": result["confidence_detail"],
        # 分档已带入高危硬信号：停机/大额不再靠置信度"蒙混过关"
        "decision": result["decision"],
        "amount": result["amount"],
        "critical": result["critical"],
        "risk_hits": result["risk_hits"],
        "risk_reason": result["risk_reason"],
        "classifier_source": result["source"],
        "evidence": [{"source": "llm_classifier" if result["source"] == "llm" else "rule_fallback",
                      "reason": result["reason"], "signals": result["confidence_detail"],
                      "risk_hits": result["risk_hits"]}],
        "source_text": text,
        "messages": [AIMessage(content=f"[classifier] {result['category']}/{result['priority']} "
                                       f"置信度 {result['confidence']} "
                                       f"分档 {result['decision']} ({result['source']})")],
    }


def drafter_node(state: TicketGraphState) -> dict:
    """RAG 起草：短 session 检索 + 生成；无依据不生成，标等待人工。"""
    db = SessionLocal()
    try:
        r = rag_draft(
            db,
            tenant_id=state["tenant_id"],
            # 审计主体必须是真实 users.id（FK 约束），默认取种子里的 kbadmin(6)，
            # 调用方可通过 state["ai_actor_id"] 覆盖。
            actor_id=state.get("ai_actor_id", 6),
            query=_text(state),
        )
    finally:
        db.close()
    return {
        "draft": r["draft"],
        "draft_steps": r["steps"],
        "draft_questions": r["open_questions"],
        "evidence": r["evidence"],
        "search_engine": r["search_engine"],
        "waiting_human": bool(r["need_human"]) or state.get("decision") == "human_gate",
        "messages": [AIMessage(content=f"[drafter] {r['source']} 命中 {r['hit_count']} 条")],
    }


def gate_node(state: TicketGraphState) -> dict:
    """人工闸门：interrupt 暂停，载荷即审核可视内容；resume 带 human_decision。"""
    payload = {
        "action": "approve_ai_draft",
        "ticket_no": state["ticket_no"],
        "category": state.get("category"),
        "priority": state.get("priority"),
        "confidence": state.get("confidence"),
        "decision": state.get("decision"),
        "draft": state.get("draft", ""),
        "steps": state.get("draft_steps", []),
        "open_questions": state.get("draft_questions", []),
        "evidence": state.get("evidence", []),
    }
    answer = interrupt(payload)
    # resume 值：{"decision": "approve|reject|edit", "note": "...", "draft": "可选编辑"}
    decision = str(answer.get("decision", "approve")) if isinstance(answer, dict) else "approve"
    note = str(answer.get("note", "")) if isinstance(answer, dict) else ""
    update = {
        "human_decision": decision,
        "human_note": note,
        "waiting_human": False,
        "stage": "gate_resumed",
    }
    if decision == "edit" and isinstance(answer, dict) and answer.get("draft"):
        update["draft"] = str(answer["draft"])
    return update
