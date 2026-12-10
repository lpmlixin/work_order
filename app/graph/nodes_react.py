"""ReAct 反射 worker：观察工具结果 → 反思失败原因 → 给出修正方案回 Supervisor。

与线性链路的区别：verify 发现「可自主修正」的失败时不再直接转人工，而是把
观察结果交给本 worker，反思后经 chief 重新派给 planner，形成
  tool → verify → reflector → chief → planner → tool
的真实回边循环。轮次上限到达或失败不可自主修正时，立即收敛转人工。

设计纪律：
- 只反思、不执行写操作；权限/风险校验仍在 tool_executor 与工具注册表。
- 每轮反思写 agent.reflect 审计，谁观察、为什么重试、排除了谁，全部留痕。
- 默认 react_enabled=False，不改变既有全自动/人工闸门链路的行为。
"""
from __future__ import annotations

from langchain_core.messages import AIMessage

from app.db import SessionLocal
from app.graph.state import TicketGraphState
from app.services.audit import write_audit

# 可自主修正的失败：业务冲突（换候选）/依赖抖动（换路径）有意义；
# deterministic（坏输入）原样重试无意义，直接转人工。
REACTABLE_KINDS = {"business", "dependency"}


def reflector_node(state: TicketGraphState) -> dict:
    """观察 verify 的失败结论，判断能否自主修正并给出下一轮计划建议。"""
    failure_kind = str(state.get("failure_kind") or "")
    round_no = int(state.get("react_round") or 0)
    max_rounds = int(state.get("react_max_rounds") or 2)
    next_round = round_no + 1

    results = state.get("tool_results") or []
    failed = [r for r in results if r.get("status") == "failed"]
    observation = "；".join(
        f"{r.get('tool')}: {str(r.get('reason') or r.get('failure_kind') or '')[:120]}"
        for r in failed
    ) or f"失败类型 {failure_kind}"

    # 从本轮计划里找出失败的派单候选，下一轮排除它，避免原样重试同一个错误
    excluded: list[int] = []
    excluded_names: list[str] = []
    for planned in state.get("tool_plan", []):
        if planned.get("tool") != "ticket.assign":
            continue
        args = planned.get("args") or {}
        uid = args.get("assignee_id")
        if isinstance(uid, bool) or not isinstance(uid, int):
            try:
                uid = int(uid)
            except (TypeError, ValueError):
                uid = None
        if uid:
            excluded.append(uid)
            reason = str(planned.get("reason") or "")
            excluded_names.append(reason)

    can_retry = failure_kind in REACTABLE_KINDS and next_round <= max_rounds and bool(excluded)
    decision = "replan" if can_retry else "human"

    if can_retry:
        reflection = (
            f"第 {next_round}/{max_rounds} 轮：观察到「{observation}」，"
            f"属于可自主修正的{failure_kind}类失败；排除原候选（工号 {', '.join(map(str, excluded))}），"
            "下一轮按技能/负载重新打分，改选次优候选人后重试。"
        )
        stage = "replan"
    else:
        why = (
            "已达重试上限" if next_round > max_rounds else
            "失败类型不可自主修正（原样重试无意义）" if failure_kind not in REACTABLE_KINDS else
            "没有可替换的候选/方案"
        )
        reflection = f"第 {next_round} 轮：观察到「{observation}」，{why}，停止循环转人工处理。"
        stage = "react_exhausted"

    record = {
        "round": next_round,
        "failure_kind": failure_kind,
        "observation": observation,
        "reflection": reflection,
        "excluded_candidate_ids": excluded if can_retry else [],
        "retry_plan": "重新规划并换候选重试" if can_retry else "转人工",
        "decision": decision,
    }
    reflections = list(state.get("reflections") or []) + [record]
    trace = list(state.get("react_trace") or []) + [reflection]

    db = SessionLocal()
    try:
        write_audit(
            db,
            tenant_id=state["tenant_id"],
            action="agent.reflect",
            actor_id=state.get("ai_actor_id"),
            thread_id=state.get("thread_id") or state["ticket_no"],
            detail=record,
            degraded=not can_retry,
        )
        db.commit()
    finally:
        db.close()

    return {
        "reflections": reflections,
        "react_trace": trace,
        "react_round": next_round,
        "stage": stage,
        # 反思重试期间不对外显示「等待人工」，避免与闸门待审混淆
        "waiting_human": False,
        "failure_kind": "" if can_retry else failure_kind,
        "messages": [AIMessage(content=f"[reflector] {reflection}")],
    }
