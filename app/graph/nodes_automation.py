"""可控智能化图节点：在起草链路后接 planner → tool → verify，形成可控闭环。

设计纪律：
- 闸门在工具执行之前；resume=approve 才进入规划/执行。
- 起草图（nodes_b3）的分类/起草节点原样复用；本文件只定义可控智能化新增节点与路由。
- 每个需要 DB 的节点短 session，checkpoint 只存可 JSON 序列化字段。
"""
from __future__ import annotations

from langchain_core.messages import AIMessage
from langgraph.graph import END
from langgraph.types import Command, interrupt

from app.db import SessionLocal
from app.graph.state import TicketGraphState
from app.services.audit import write_audit
from app.services.confidence import (
    CRITICAL_AMOUNT,
    extract_risk_signals,
    must_human_gate,
    risk_reason,
)
from app.graph.nodes_react import REACTABLE_KINDS
from app.services.planner import plan as plan_tools
from app.services.tool_executor import execute_tool
from app.services.tool_handlers import load_user_context


def chief_automation(state: TicketGraphState) -> Command:
    """按 stage 显式路由；注入 stage='planner' 可跳过起草阶段做无 LLM 冒烟。"""
    stage = state.get("stage", "")
    category = state.get("category")
    if stage in ("", "chief", "start") and not category:
        return Command(goto="classifier", update={"stage": "classifier"})
    if stage in ("chief", "classifier") and category and not state.get("draft"):
        return Command(goto="drafter", update={"stage": "drafter"})
    if stage in ("drafter", "gate"):
        if state.get("human_decision") == "reject":
            return Command(goto=END, update={
                "stage": "done",
                "result": f"{state['ticket_no']} 人工拒绝，未执行任何工具",
                "messages": [AIMessage(content="chief → 人工拒绝收尾")],
            })
        return Command(goto="gate", update={"stage": "gate"})
    if stage in ("gate_resumed",):
        if state.get("human_decision") == "reject":
            return Command(goto=END, update={
                "stage": "done",
                "result": f"{state['ticket_no']} 人工拒绝，未执行任何工具",
            })
        return Command(goto="planner", update={"stage": "planner"})
    # ReAct 反射回路：失败不是终点，观察→反思→换方案→再执行
    if stage == "reflect":
        return Command(goto="reflector", update={"stage": "reflector"})
    if stage == "replan":
        return Command(goto="planner", update={"stage": "planner"})
    if stage == "react_exhausted":
        reason = (state.get("reflections") or [{}])[-1].get("reflection") or "反思后仍无法自主完成"
        return Command(goto=END, update={
            "stage": "done",
            "result": f"{state['ticket_no']} ReAct 循环结束，转人工：{reason}",
            "messages": [AIMessage(content="chief → ReAct 用尽，转人工收尾")],
        })
    if stage == "planner":
        return Command(goto="planner", update={"stage": "planned"})
    if stage == "planned":
        return Command(goto="tool", update={"stage": "tool"})
    if stage == "tool":
        return Command(goto="verify", update={"stage": "verify"})
    return Command(goto=END, update={
        "stage": "done",
        "result": state.get("result") or (
            f"{state['ticket_no']} 分类={state.get('category')} "
            f"置信度={state.get('confidence', 0):.3f} "
            f"分档={state.get('decision', '-')} "
            f"人工={state.get('human_decision', '未介入')}"
        ),
        "messages": [AIMessage(content="chief → 收尾")],
    })


def gate_automation_node(state: TicketGraphState) -> dict:
    """工具执行前的闸门：无人值守模式下低风险自动放行，否则中断等人审。

    两道防线（Boss 拍板 A+B 都改）：
      A. 分类器已把高危词 / 金额传给 tier()，分档直接是 human_gate；
      B. 本闸门独立重扫 source_text 做硬兜底 —— 不信任上游 state，
         命中高危词或金额 > 极高风险线，一律禁止 auto_release 并强制 human_gate。
         即使分类器被绕过、旧 checkpoint 缺字段、LLM 漏判，也放不过去。

    自动放行四重判定（缺一不可，任一不满足立即转人工）：
      1. 调用方显式 auto_mode=True（默认 False，保守）
      2. 分档 decision=auto —— 置信度≥0.85 且非停机/大额 critical（见 confidence.tier）
      3. 未降级 degraded=False —— 规则兜底/工具失败被拒时强制人审
      4. 未命中闸门高危硬兜底（方案 B）
    高风险工具（high/critical/forbidden）在工具注册表里本就禁用，不进自动计划。
    放行写 agent.auto_release 审计，拦截写 agent.risk_guard，谁判的、依据是什么全部留痕。
    """
    # 方案 B：独立重扫原文，绝不只读 state（防止上游漏判 / checkpoint 旧数据 / 字段被改）
    source_text = str(state.get("source_text") or state.get("draft") or "")
    risk = extract_risk_signals(source_text)
    hard_gate = must_human_gate(risk["amount"], risk["critical"])
    risk_text = risk_reason(risk) if hard_gate else ""

    payload = {
        "action": "approve_ai_execution",
        "ticket_no": state["ticket_no"],
        "category": state.get("category"),
        "priority": state.get("priority"),
        "confidence": state.get("confidence"),
        "decision": "human_gate" if hard_gate else state.get("decision"),
        "draft": state.get("draft", ""),
        "steps": state.get("draft_steps", []),
        "evidence": state.get("evidence", []),
        "risk": {
            "critical": risk["critical"],
            "amount": risk["amount"],
            "keyword_hits": risk["keyword_hits"],
            "amount_hits": risk["amount_hits"],
            "hits": risk["hits"],
        },
        "risk_notice": "批准后进入工具规划与执行；派单仅改责任人，不自动改业务状态",
    }
    if hard_gate:
        payload["high_risk_notice"] = (
            f"⚠️ 本单命中高危信号：{risk_text}。按规则必须人工处理，系统不会自动放行，"
            "请人工核实后再决定是否批准。"
        )

    auto_mode = bool(state.get("auto_mode"))
    tier_decision = str(state.get("decision") or "")
    degraded = bool(state.get("degraded"))
    guard_reason = ""

    # 高危兜底命中：先落审计（时间线顺序要在人审之前），再强制停闸门
    if hard_gate:
        guard_reason = (
            f"闸门高危兜底拦截：{risk_text}｜原分档={tier_decision}→强制 human_gate｜"
            f"auto_mode={auto_mode}（即使无人值守也不放行）"
        )
        db = SessionLocal()
        try:
            write_audit(
                db,
                tenant_id=state["tenant_id"],
                action="agent.risk_guard",
                actor_id=state.get("ai_actor_id"),
                thread_id=state.get("thread_id") or state["ticket_no"],
                detail={
                    "original_decision": tier_decision,
                    "forced_decision": "human_gate",
                    "amount": risk["amount"],
                    "critical": risk["critical"],
                    "keyword_hits": risk["keyword_hits"],
                    "amount_hits": risk["amount_hits"],
                    "critical_amount_line": CRITICAL_AMOUNT,
                    "auto_mode": auto_mode,
                    "reason": risk_text,
                },
            )
            db.commit()
        finally:
            db.close()

    if not hard_gate and auto_mode and tier_decision == "auto" and not degraded:
        reason = (
            f"无人值守自动放行：分档={tier_decision}｜置信度={float(state.get('confidence') or 0):.3f}｜"
            f"降级={degraded}｜高危兜底=未命中｜动作限于注册表中的低/中风险工具（派单仅改责任人）"
        )
        db = SessionLocal()
        try:
            write_audit(
                db,
                tenant_id=state["tenant_id"],
                action="agent.auto_release",
                actor_id=state.get("ai_actor_id"),
                thread_id=state.get("thread_id") or state["ticket_no"],
                detail={"decision": tier_decision, "confidence": state.get("confidence"),
                        "degraded": degraded, "risk_hits": [], "reason": reason},
            )
            db.commit()
        finally:
            db.close()
        return {
            "human_decision": "auto_release",
            "human_note": reason,
            "auto_release_reason": reason,
            "waiting_human": False,
            "stage": "gate_resumed",
        }

    answer = interrupt(payload)
    human_decision = str(answer.get("decision", "approve")) if isinstance(answer, dict) else "approve"
    note = str(answer.get("note", "")) if isinstance(answer, dict) else ""
    update = {
        "human_decision": human_decision,
        "human_note": note,
        "waiting_human": False,
        "stage": "gate_resumed",
    }
    if hard_gate:
        # 把兜底结论写回 state，供追溯页与后续 planner 使用（human_gate 本就不允许自动派单）
        update.update({
            "decision": "human_gate",
            "amount": risk["amount"],
            "critical": risk["critical"],
            "risk_hits": risk["hits"],
            "risk_reason": risk_text,
            "risk_guard": guard_reason,
        })
    if human_decision == "edit" and isinstance(answer, dict) and answer.get("draft"):
        update["draft"] = str(answer["draft"])
    return update


def planner_node(state: TicketGraphState) -> dict:
    db = SessionLocal()
    try:
        ctx = load_user_context(
            db,
            tenant_id=state["tenant_id"],
            actor_id=state.get("ai_actor_id", 6),
            thread_id=state.get("thread_id") or state["ticket_no"],
            ticket_no=state["ticket_no"],
        )
        tool_plan, explanation = plan_tools(db, state, ctx)
        write_audit(
            db,
            tenant_id=state["tenant_id"],
            action="agent.plan",
            actor_id=ctx.actor_id,
            ticket_id=ctx.ticket_id,
            thread_id=state["ticket_no"],
            detail={"tools": [p["tool"] for p in tool_plan], "explanation": explanation},
        )
        # 节点用独立短 session：不 commit 的话 close() 会回滚，证据链就断了
        db.commit()
        return {
            "tool_plan": tool_plan,
            "dispatch_explanation": explanation,
            "planned_tools": [p["tool"] for p in tool_plan],
            # 必须推进 stage，否则回到 chief 会再次进入 planner，导致重复规划与重复审计
            "stage": "planned",
            "messages": [AIMessage(content=f"[planner] {len(tool_plan)} 个工具意图")],
        }
    finally:
        db.close()


def tool_node(state: TicketGraphState) -> dict:
    db = SessionLocal()
    results: list[dict] = []
    failure_kind = ""
    need_human = False
    degraded = False
    try:
        ctx = load_user_context(
            db,
            tenant_id=state["tenant_id"],
            actor_id=state.get("ai_actor_id", 6),
            thread_id=state.get("thread_id") or state["ticket_no"],
            ticket_no=state["ticket_no"],
        )
        for planned in state.get("tool_plan", []):
            r = execute_tool(
                db,
                name=planned["tool"],
                args=planned.get("args", {}),
                ctx=ctx,
                node_name="tool",
            )
            r["planned_reason"] = planned.get("reason", "")
            r["risk"] = planned.get("risk", "")
            results.append(r)
            degraded = degraded or bool(r.get("degraded"))
            if r.get("status") == "failed" and r.get("need_human"):
                failure_kind = str(r.get("failure_kind") or "")
                need_human = True
                break
        # 最后一个工具的 tool.execution 审计可能还挂在未提交事务里
        db.commit()
    finally:
        db.close()
    return {
        "tool_results": results,
        "failure_kind": failure_kind,
        "degraded": degraded,
        "waiting_human": need_human,
        "messages": [AIMessage(content=f"[tool] 执行 {len(results)} 个工具")],
    }


def verify_node(state: TicketGraphState) -> dict:
    db = SessionLocal()
    try:
        results = state.get("tool_results", [])
        succeeded = [r for r in results if r.get("status") == "succeeded"]
        skipped = [r for r in results if r.get("status") in ("skipped", "denied")]
        failed = [r for r in results if r.get("status") == "failed"]
        assign = next((r.get("result") for r in succeeded if r.get("tool") == "ticket.assign"), None)
        text = (
            f"{state['ticket_no']} 分类={state.get('category')} "
            f"置信度={state.get('confidence', 0):.3f} "
            f"工具成功={len(succeeded)} 跳过={len(skipped)} 失败={len(failed)} "
            f"派单={assign.get('assignee_id') if assign else '-'} "
            f"降级={state.get('degraded', False)}"
        )
        failure_kind = str(state.get("failure_kind") or "")
        if failure_kind:
            text += f"｜失败类型={failure_kind} 转人工"
        # ReAct：可自主修正的失败不再直接转人工，交给 reflector 观察反思后换方案重试
        react_enabled = bool(state.get("react_enabled"))
        round_no = int(state.get("react_round") or 0)
        max_rounds = int(state.get("react_max_rounds") or 2)
        next_stage = "done"
        if react_enabled and failure_kind in REACTABLE_KINDS and round_no < max_rounds:
            next_stage = "reflect"
            text = text.replace(" 转人工", f"，进入 ReAct 第 {round_no + 1}/{max_rounds} 轮自主纠错")
        write_audit(
            db,
            tenant_id=state["tenant_id"],
            action="agent.verify",
            actor_id=state.get("ai_actor_id", 6),
            thread_id=state["ticket_no"],
            detail={
                "succeeded": len(succeeded), "skipped": len(skipped), "failed": len(failed),
                "failure_kind": failure_kind,
                "degraded": bool(state.get("degraded")),
                "dispatch_explanation": state.get("dispatch_explanation", {}),
                "react_enabled": react_enabled,
                "react_round": round_no,
                "next_stage": next_stage,
            },
            degraded=bool(state.get("degraded")),
        )
        db.commit()
        return {
            "result": text,
            "stage": next_stage,
            "messages": [AIMessage(content=f"[verify] 复核完成 → {next_stage}")],
        }
    finally:
        db.close()
