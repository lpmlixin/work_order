"""可控智能化规划器：默认规则版（零额外 LLM 成本），可选 LLM 意图版。

模型只输出「想做什么」的结构化意图；真正的权限/风险/幂等校验在 tool_executor。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import text as sqltext
from sqlalchemy.orm import Session

from app.config import settings
from app.services.tool_handlers import ToolContext
from app.services.tool_registry import allowed_tools

# 规则版本号：历史记录里写作 b4-dispatch-v1（同一套规则），此处仅统一命名。
RULE_VERSION = "dispatch-rule-v1"


def suggest_assignees(
    db: Session, *, tenant_id: int, category: str, limit: int = 3
) -> list[dict[str, Any]]:
    """技能命中 + 负载候选集（就近/紧急在打分阶段用）。

    候选集只保留「能干活的人」：工程师/外包角色，或确实具备该品类技能的人。
    否则冷启动（技能表为空）会把工单派给主管/调度这类管理岗。
    """
    sql = """
        SELECT * FROM (
            SELECT u.id, u.display_name, u.org_unit_id,
                   (SELECT count(*) FROM user_skills s
                     WHERE s.user_id = u.id AND s.tenant_id = u.tenant_id
                       AND s.skill_tag = :cat AND s.certified) AS skill_hit,
                   COALESCE((SELECT max(s.proficiency) FROM user_skills s
                     WHERE s.user_id = u.id AND s.tenant_id = u.tenant_id
                       AND s.skill_tag = :cat AND s.certified), 0) AS skill_level,
                   (SELECT count(*) FROM tickets t
                     WHERE t.tenant_id = u.tenant_id AND t.assignee_id = u.id
                       AND t.status IN ('assigned','in_progress')) AS active_load,
                   EXISTS (SELECT 1 FROM user_roles ur JOIN roles r ON r.id = ur.role_id
                            WHERE ur.user_id = u.id
                              AND r.archived_at IS NULL
                              AND r.code IN ('engineer','vendor')) AS is_executor
            FROM users u
            WHERE u.tenant_id = :tid AND u.status = 'active'
        ) c
        {where}
        ORDER BY c.skill_hit DESC, c.active_load ASC, c.id ASC
        LIMIT :lim
    """
    rows = db.execute(
        sqltext(sql.format(where="WHERE c.is_executor OR c.skill_hit > 0")),
        {"tid": tenant_id, "cat": category, "lim": limit},
    ).mappings().all()
    if not rows:
        # 兜底：没有工程师角色也没技能数据时，退回全量候选，避免派单链路断掉
        rows = db.execute(
            sqltext(sql.format(where="")),
            {"tid": tenant_id, "cat": category, "lim": limit},
        ).mappings().all()
    return [dict(r) for r in rows]


def _score(candidate: dict[str, Any], *, ticket_org: int | None, priority: str) -> float:
    # 技能不再只做 0/1 命中，按熟练度归一（5 级制），否则主管和首席工程师同分
    skill = min(float(candidate.get("skill_level") or 0), 5.0) / 5.0
    load = 1.0 / (1.0 + int(candidate.get("active_load") or 0))
    near = 1.0 if ticket_org and candidate.get("org_unit_id") == ticket_org else 0.0
    sla = 1.0 if str(priority).upper() in ("P1", "P2") else 0.0
    return (
        settings.dispatch_w_skill * skill
        + settings.dispatch_w_load * load
        + settings.dispatch_w_near * near
        + settings.dispatch_w_sla * sla
    )


def _rule_plan(db: Session, state: dict[str, Any], ctx: ToolContext) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    allowed = {t["name"]: t for t in allowed_tools(ctx.permissions)}
    plan: list[dict[str, Any]] = []
    explanation: dict[str, Any] = {"rule_version": RULE_VERSION, "source": "rule"}

    if "ticket.read" in allowed:
        plan.append({
            "tool": "ticket.read",
            "args": {"ticket_no": state["ticket_no"]},
            "reason": "读取派单上下文（状态 / 组织 / 当前 AI 建议）",
            "risk": "low",
        })

    human = state.get("human_decision")
    if human == "reject":
        explanation["skipped"] = "人工拒绝，不执行写工具"
        return plan, explanation

    if state.get("draft") and "ticket.add_comment" in allowed:
        plan.append({
            "tool": "ticket.add_comment",
            "args": {"content": str(state["draft"])[:4000]},
            "reason": "草稿写入内部备注（is_draft=true，质检前不对外）",
            "risk": "medium",
        })

    if state.get("decision") not in ("auto", "cross_check"):
        explanation["skipped"] = f"分档 {state.get('decision')} 不允许自动派单"
        return plan, explanation
    if "ticket.assign" not in allowed:
        explanation["skipped"] = "缺少 ticket:assign 权限"
        return plan, explanation

    t = db.execute(
        sqltext("SELECT org_unit_id FROM tickets WHERE tenant_id = :tid AND ticket_no = :no"),
        {"tid": ctx.tenant_id, "no": state["ticket_no"]},
    ).mappings().first()
    ticket_org = int(t["org_unit_id"]) if t and t["org_unit_id"] else None
    candidates = suggest_assignees(db, tenant_id=ctx.tenant_id, category=str(state.get("category") or "general"))
    scored = [
        {
            "user_id": c["id"],
            "name": c["display_name"],
            "skill_hit": c["skill_hit"],
            "active_load": c["active_load"],
            "score": round(_score(c, ticket_org=ticket_org, priority=str(state.get("priority") or "")), 4),
        }
        for c in candidates
    ]
    scored.sort(key=lambda x: x["score"], reverse=True)
    # ReAct 反思结果：排除上一轮失败的候选，避免换汤不换药地原样重试
    excluded: set[int] = set()
    for ref in state.get("reflections") or []:
        for cid in ref.get("excluded_candidate_ids") or []:
            try:
                excluded.add(int(cid))
            except (TypeError, ValueError):
                pass
    if excluded:
        scored = [s for s in scored if s["user_id"] not in excluded]
        explanation["react_excluded"] = sorted(excluded)
        explanation["skipped"] = f"ReAct 反思后排除失败候选 {sorted(excluded)}，改选次优候选"
    explanation["candidates"] = scored
    explanation["react_round"] = int(state.get("react_round") or 0)
    explanation["weights"] = {
        "skill": settings.dispatch_w_skill,
        "load": settings.dispatch_w_load,
        "near": settings.dispatch_w_near,
        "sla": settings.dispatch_w_sla,
    }
    if scored:
        best = scored[0]
        plan.append({
            "tool": "ticket.assign",
            "args": {"assignee_id": best["user_id"], "reason": f"AI 受控派单（{RULE_VERSION}, score={best['score']}）"},
            "reason": f"按技能/负载/就近/SLA 加权选中 {best['name']}",
            "risk": "medium",
        })
        # 演示/测试专用：仅在显式开启 react_demo 的首轮注入一次业务冲突，
        # 让「反思→换候选→重试成功」的案例可稳定复现；生产默认 False，无任何副作用。
        if state.get("react_demo") and int(state.get("react_round") or 0) == 0:
            plan[-1]["args"]["_inject_fail"] = "演示注入：首选工程师临时资源冲突"
            explanation["react_demo_inject"] = True
    else:
        explanation["skipped"] = "无可用候选人"
    return plan, explanation


def plan(db: Session, state: dict[str, Any], ctx: ToolContext) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if settings.planner_use_llm:
        # 预留：LLM 只返回意图，仍由 tool_executor 做硬校验；失败降级规则版。
        try:
            from app.services.llm import llm_json
            allowed = allowed_tools(ctx.permissions)
            prompt = (
                "你是工单工具规划器。只输出 JSON：{\"tools\":[{\"tool\":名称,\"args\":{},"
                "\"reason\":理由}]}。禁止输出未授予的工具，禁止自行执行。"
                f"工单={state.get('ticket_no')} 分类={state.get('category')} "
                f"优先级={state.get('priority')} 分档={state.get('decision')} "
                f"人工决策={state.get('human_decision') or '未介入'}\n"
                f"可用工具={[t['name'] for t in allowed]}"
            )
            parsed, _ = llm_json([{"role": "user", "content": prompt}])
            tools = parsed.get("tools") if isinstance(parsed, dict) else None
            if isinstance(tools, list) and tools:
                named = {t["name"] for t in allowed}
                valid = [t for t in tools if isinstance(t, dict) and t.get("tool") in named]
                if valid:
                    return valid, {"rule_version": RULE_VERSION, "source": "llm"}
        except Exception:
            pass
    return _rule_plan(db, state, ctx)
