"""可控智能化接口：运行 / 人审续跑 / 追溯 / 工具清单 / 灰度指标 / 回滚。

业务含义：智能体在人工闸门批准后，按计划调用受控工具改动数据（区别于起草图只产出文本）。
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from langchain_core.messages import HumanMessage
from langgraph.types import Command
from pydantic import BaseModel, Field
from sqlalchemy import text as sqltext

from app.api.agent import _persist_ai_fields
from app.db import SessionLocal, get_db
from app.deps import CurrentUser, require_permission
from app.graph.build_automation import build_automation_graph
from app.graph.checkpointer import make_saver
from app.services.audit import write_audit
from app.services.metrics import summary as metrics_summary
from app.services.tickets import get_ticket
from app.services.tool_registry import allowed_tools

# 审计动作名沿用历史字面值：库里已有记录，且 /pending 的 mode 判别依赖它，改字面值等于篡改证据链。
ACTION_RUN = "agent.run.b4"
ACTION_DECISION = "agent.human_decision.b4"

router = APIRouter(prefix="/automation", tags=["可控智能化"])


class AutomationRunRequest(BaseModel):
    ticket_no: str = Field(min_length=1, max_length=64)
    text: str | None = Field(default=None, max_length=4000)
    # 无人值守：低风险（分档 auto + 未降级）时自动放行闸门，含派单；默认 False 保守走人审
    auto_mode: bool = False
    # ReAct 自主纠错：失败后观察→反思→换方案重试（非直接转人工）；默认关闭
    react_mode: bool = False
    # 演示注入：首轮派单模拟一次资源冲突，用于稳定复现 ReAct 案例；默认关闭
    react_demo: bool = False


class AutomationResumeRequest(BaseModel):
    decision: str = Field(pattern="^(approve|reject|edit)$")
    note: str | None = Field(default=None, max_length=1000)
    draft: str | None = Field(default=None, max_length=4000)


class AutomationOut(BaseModel):
    ticket_no: str
    stage: str
    category: str | None = None
    confidence: float | None = None
    decision: str | None = None
    waiting_human: bool = False
    next: list[str] = []
    result: str | None = None
    planned_tools: list[str] = []
    tool_results: list[dict[str, Any]] = []
    dispatch_explanation: dict[str, Any] = {}
    failure_kind: str | None = None
    degraded: bool = False
    auto_mode: bool = False
    auto_release_reason: str | None = None
    amount: float = 0.0
    critical: bool = False
    risk_hits: list[str] = []
    risk_reason: str | None = None
    react_enabled: bool = False
    react_round: int = 0
    reflections: list[dict[str, Any]] = []
    react_trace: list[str] = []


def _out(ticket_no: str, snap: Any) -> AutomationOut:
    v = snap.values or {}
    # planned_tools 是 planner 的便捷副本；resume 后若缺失，从 tool_plan 反推，避免前端显示空
    planned = list(v.get("planned_tools") or [])
    if not planned:
        planned = [p.get("tool") for p in (v.get("tool_plan") or []) if p.get("tool")]
    return AutomationOut(
        ticket_no=ticket_no,
        stage=v.get("stage", "done"),
        category=v.get("category"),
        confidence=v.get("confidence"),
        decision=v.get("decision"),
        # 收尾后（stage=done）不再显示「等待人工」——工具失败转人工关注由 failure_kind/result 体现，
        # 不能和「停在闸门」混淆（闸门未解除时 stage 不会是 done）。
        waiting_human=bool(v.get("waiting_human")) and str(v.get("stage") or "") != "done",
        next=list(snap.next or []),
        result=v.get("result"),
        planned_tools=planned,
        tool_results=list(v.get("tool_results") or []),
        dispatch_explanation=v.get("dispatch_explanation") or {},
        failure_kind=v.get("failure_kind") or None,
        degraded=bool(v.get("degraded")),
        auto_mode=bool(v.get("auto_mode")),
        auto_release_reason=v.get("auto_release_reason") or None,
        amount=float(v.get("amount") or 0),
        critical=bool(v.get("critical")),
        risk_hits=list(v.get("risk_hits") or []),
        risk_reason=v.get("risk_reason") or None,
        react_enabled=bool(v.get("react_enabled")),
        react_round=int(v.get("react_round") or 0),
        reflections=list(v.get("reflections") or []),
        react_trace=list(v.get("react_trace") or []),
    )


def _ctx(request: Request):
    return (
        request.client.host if request.client else None,
        request.headers.get("user-agent"),
    )


def _reset_thread(db, thread_id: str) -> None:
    """重新触发时清掉旧 checkpoint：graph.invoke 是增量更新，不会覆盖 done 状态。"""
    for table in ("checkpoint_blobs", "checkpoint_writes", "checkpoints"):
        db.execute(sqltext(f"DELETE FROM {table} WHERE thread_id = :th"), {"th": thread_id})
    db.commit()


@router.post("/run", response_model=AutomationOut)
def run_automation(
    payload: AutomationRunRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("ticket:edit")),
    db=Depends(get_db),
):
    ticket = get_ticket(db, tenant_id=user.tenant_id, ticket_no=payload.ticket_no)
    text = payload.text or str(getattr(ticket, "fault_phenomenon", "") or "")
    ip, ua = _ctx(request)
    _reset_thread(db, payload.ticket_no)
    config = {"configurable": {"thread_id": payload.ticket_no}}
    initial = {
        "ticket_no": payload.ticket_no,
        "thread_id": payload.ticket_no,
        "tenant_id": user.tenant_id,
        "status": str(getattr(ticket, "status", "raised")),
        "stage": "chief",
        "source_text": text,
        "auto_mode": bool(payload.auto_mode),
        # ReAct 回路状态（默认关闭/0 轮，不影响既有链路）
        "react_enabled": bool(payload.react_mode),
        "react_round": 0,
        "react_max_rounds": 2,
        "reflections": [],
        "react_trace": [],
        "react_demo": bool(payload.react_demo),
        "ai_actor_id": user.id,
        "messages": [HumanMessage(content=text)],
    }
    with make_saver() as saver:
        graph = build_automation_graph(checkpointer=saver)
        graph.invoke(initial, config=config)
        snap = graph.get_state(config)
    values = snap.values or {}
    _persist_ai_fields(values, user.tenant_id)
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action=ACTION_RUN,
        actor_id=user.id,
        ticket_id=ticket.id,
        thread_id=payload.ticket_no,
        detail={"stage": values.get("stage"), "next": list(snap.next or [])},
        ip=ip,
        user_agent=ua,
    )
    db.commit()
    return _out(payload.ticket_no, snap)


@router.post("/{ticket_no}/resume", response_model=AutomationOut)
def resume_automation(
    ticket_no: str,
    payload: AutomationResumeRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("ticket:edit")),
    db=Depends(get_db),
):
    config = {"configurable": {"thread_id": ticket_no}}
    ip, ua = _ctx(request)
    answer: dict[str, Any] = {"decision": payload.decision, "note": payload.note or ""}
    if payload.decision == "edit" and payload.draft:
        answer["draft"] = payload.draft
    with make_saver() as saver:
        graph = build_automation_graph(checkpointer=saver)
        snap = graph.get_state(config)
        if not snap or "gate" not in (snap.next or []):
            raise HTTPException(409, "该工单不在「可控智能化」人工闸门等待状态")
        # 先把「谁在什么时候批准了什么」落库，再续跑；否则审计时间会晚于工具执行，时间线顺序就错了
        ticket = get_ticket(db, tenant_id=user.tenant_id, ticket_no=ticket_no)
        write_audit(
            db,
            tenant_id=user.tenant_id,
            action=ACTION_DECISION,
            actor_id=user.id,
            ticket_id=ticket.id,
            thread_id=ticket_no,
            detail={"decision": payload.decision, "note": payload.note, "stage": "gate"},
            ip=ip,
            user_agent=ua,
        )
        db.commit()
        graph.invoke(Command(resume=answer), config=config)
        final = graph.get_state(config)
    values = final.values or {}
    _persist_ai_fields(values, user.tenant_id)
    return _out(ticket_no, final)


# ── 执行过程「人话化」词表：业务人员不用懂内部代号也能看懂每一步 ──
CATEGORY_CN = {"equipment": "设备故障", "quality": "质量问题", "finance": "费用问题",
               "safety": "安全隐患", "general": "综合咨询"}
DECISION_CN = {"auto": "低风险，可自动处理", "cross_check": "需人工确认后处理",
               "human_gate": "必须人工处理", "approve": "批准", "reject": "驳回",
               "edit": "修改后批准", "auto_release": "AI 自动放行"}
TOOL_CN = {
    "ticket.read": "核对工单当前信息",
    "ticket.assign": "指派维修人员",
    "ticket.add_comment": "写入处理建议（内部草稿，不对客户公开）",
    "kb.search": "检索知识库里的同类处置依据",
    "user.load": "查询人员技能与在手工单量",
    "erp.sync": "同步 ERP", "config.update": "修改系统配置", "control_command": "下发控制指令",
}
STATUS_CN = {"succeeded": "已完成", "failed": "失败", "skipped": "跳过", "denied": "被系统拦截",
             "invalid": "参数不合法", "degraded": "降级", "ok": "正常"}


def _tech_lines(detail: dict) -> list[str]:
    """把技术参数整理成可折叠的明细行，主视图不展示，排查时才展开。"""
    lines: list[str] = []
    for key, val in (detail or {}).items():
        if val is None or val == "" or val == {} or val == []:
            continue
        if isinstance(val, (dict, list)):
            val = json.dumps(val, ensure_ascii=False, default=str)
        lines.append(f"{key} = {val}")
    return lines


def _build_timeline(v: dict[str, Any], tools: list[dict], audits: list[dict]) -> list[dict]:
    """把审计 + 工具执行拼成一条人可读的执行时间线（供页面与说明书引用）。

    只收可控智能化链路自身的事件；工单业务审计属于证据链，见工单详情页。
    每条同时给出：plain_title/plain_note（人话主展示）、tech（折叠的技术细节）；
    title/note/detail 保留原样，供回归脚本与旧说明书引用，不破坏既有消费方。
    """
    events: list[dict] = []
    # 每项：(标题, kind, 说明, 归因) —— 归因 ai/human/system 供前端「电流跟踪」着色：
    # ai=智能体自主识别决策，human=人工闸门/回滚，system=工具层强制拒绝
    label = {
        ACTION_RUN: ("触发可控智能化", "run", "发起运行，图从 chief 开始路由", "human"),
        "agent.auto_release": ("低风险自动放行", "auto_release", "无人值守：分档 auto + 未降级，闸门自动放行", "ai"),
        "agent.risk_guard": ("高危信号拦截", "risk_guard", "命中高危词或大额，强制转人工，不允许自动放行", "system"),
        ACTION_DECISION: ("人工闸门决策", "gate", "批准/编辑/拒绝后从断点续跑", "human"),
        "agent.plan": ("生成工具计划", "plan", "按风险与权限筛出可执行工具", "ai"),
        "agent.reflect": ("ReAct 观察与反思", "reflect", "失败后自主找原因、换方案再试一次", "ai"),
        "agent.verify": ("复核与收尾", "verify", "汇总成功/跳过/失败并写结论", "ai"),
        "ticket.assign": ("工具副作用：派单落库", "effect", "写 tickets.assignee_id + 审计", "ai"),
        "agent.rollback": ("回滚派单", "rollback", "把责任人恢复到上一次派单前", "human"),
        "tool.denied": ("工具被拒绝（权限/风险）", "deny", "权限在工具层校验，不进提示词", "system"),
        "tool.invalid": ("工具参数非法", "deny", "schema 校验失败，未执行", "system"),
    }
    # 从派单打分结果里取候选人姓名，让「指派给谁」能显示人名而不是工号
    cand_names = {
        str(c.get("user_id")): c.get("name")
        for c in (v.get("dispatch_explanation") or {}).get("candidates", [])
        if isinstance(c, dict) and c.get("name")
    }
    conf = v.get("confidence")
    conf_txt = f"{float(conf) * 100:.0f}%" if conf is not None else "未评估"
    cat_txt = CATEGORY_CN.get(str(v.get("category") or ""), v.get("category") or "未分类")
    dec_txt = DECISION_CN.get(str(v.get("decision") or ""), v.get("decision") or "未分档")
    # 本次是否走了无人值守自动放行：决定「发起」这一步的收尾措辞，避免全自动单说成「交人确认」
    auto_released = any(a.get("action") == "agent.auto_release" for a in audits) or bool(v.get("auto_release_reason"))
    # ReAct 轮次：反思事件本身属于当前轮，之后的规划/执行/复核属于下一轮。
    # 审计的落库顺序与时间顺序不一致（触发审计最后写），必须按 occurred_at 判定，不能靠遍历顺序累加。
    reflect_times = sorted(
        str(a.get("occurred_at") or "") for a in audits
        if a.get("action") == "agent.reflect" and a.get("occurred_at")
    )

    for a in audits:
        action = a.get("action")
        if action not in label:
            continue
        title, kind, hint, actor = label[action]
        detail = a.get("detail") or {}
        plain_title, plain_note = title, hint
        tech = _tech_lines(detail)
        # 事件最终会按时间升序展示，轮次同样以时间为准；run 审计最后落库，强制归第 1 轮
        ev_round = 1 if action == ACTION_RUN else (
            1 + sum(1 for rt in reflect_times if rt and str(a.get("occurred_at") or "") > rt)
        )

        if action == ACTION_RUN:
            # 分类、起草与触发在同一时刻完成，合并进这一条，避免时间线出现无来源的空白步骤
            hard_gated = any(a.get("action") == "agent.risk_guard" for a in audits)
            bits = []
            if v.get("category"):
                bits.append(f"分类 {v.get('category')}")
            if conf is not None:
                bits.append(f"置信度 {conf_txt}")
            if v.get("decision"):
                bits.append(f"分档 {v.get('decision')}")
            bits.append(f"暂停于 {', '.join(detail.get('next') or []) or '无'}")
            note = "｜".join(bits)
            plain_title = "主管发起智能处理"
            if hard_gated:
                tail = "系统同时识别到高危信号，按规则这类工单必须人工处理，不会自动放行（见下一步）。"
            elif auto_released:
                tail = "无人值守模式下系统自动判定可放行，直接进入执行（见下一步）。"
            else:
                tail = "系统先不动作，把处置方案交给人确认，工具执行前必须有人点头。"
            plain_note = (f"AI 读完故障描述，判定为「{cat_txt}」，把握度 {conf_txt}，"
                          f"结论是「{dec_txt}」。{tail}")
            tech = [f"分类 = {v.get('category')}", f"置信度 = {conf_txt}",
                    f"分档 = {v.get('decision')}", "说明 = 分类、方案起草与本次触发在同一步完成"] + tech
            if v.get("risk_hits"):
                tech.append("高危命中 = " + "、".join(str(x) for x in v["risk_hits"]))

        elif action == "agent.risk_guard":
            reason = str(detail.get("reason") or "高危信号")
            note = f"高危拦截｜{reason}"
            plain_title = "系统识别到高危信号，强制转人工"
            plain_note = (f"原文里 {reason}。按规则这类工单必须由人确认，"
                          "即使开着无人值守也不会自动放行；系统已拦下并停在人工闸门，"
                          "未执行任何工具。")

        elif action == "agent.plan":
            tool_names = detail.get("tools") or []
            cn = [TOOL_CN.get(t, t) for t in tool_names]
            note = "计划工具：" + ("、".join(tool_names) or "无")
            plain_title = "AI 排出操作步骤"
            prefix = f"第 {ev_round} 轮：" if ev_round > 1 else ""
            plain_note = (f"{prefix}AI 列出本次要做的 {len(cn)} 步：" + "；".join(cn) +
                          "。只允许调用权限内的低／中风险工具，高风险动作被系统禁用。")

        elif action == "agent.reflect":
            rnd = detail.get("round") or "?"
            note = (f"第 {rnd} 轮反思｜{detail.get('retry_plan') or '换方案重试'}")
            plain_title = f"AI 自主纠错 · 第 {rnd} 轮"
            plain_note = (f"刚才那一步没成功，AI 没有直接甩给人，而是先看清原因："
                          f"{detail.get('reflection') or hint}。随后回到工具规划，按新方案重跑（第 {ev_round + 1} 轮）。")

        elif action == ACTION_DECISION:
            d = str(detail.get("decision") or "")
            note = f"决策 {d}｜备注 {detail.get('note') or '-'}"
            who = DECISION_CN.get(d, d)
            remark = detail.get("note") or "无"
            plain_title = "维修主管审核处置方案"
            if d == "reject":
                plain_note = f"主管驳回，本次不执行任何操作。备注：{remark}"
            elif d == "edit":
                plain_note = f"主管修改方案后批准继续。备注：{remark}"
            else:
                plain_note = f"主管审核通过（{who}），同意继续执行后面的操作。备注：{remark}"

        elif action == "agent.auto_release":
            note = str(detail.get("reason") or hint)
            plain_title = "AI 判定低风险，自动放行"
            plain_note = (f"无人值守模式下，AI 判定把握度 {conf_txt} 且未降级、风险可控，"
                          "无需人工确认，直接进入执行。操作仅限已登记的低／中风险动作。")

        elif action == "agent.verify":
            note = (f"成功 {detail.get('succeeded')} / 跳过 {detail.get('skipped')} / "
                    f"失败 {detail.get('failed')}｜失败类型 {detail.get('failure_kind') or '无'}")
            s, k, f = detail.get("succeeded"), detail.get("skipped"), detail.get("failed")
            plain_title = "复核与收尾"
            if detail.get("failure_kind") and detail.get("next_stage") == "reflect":
                plain_note = (f"复核发现 {f} 步失败（{detail.get('failure_kind')}），"
                              f"但 AI 判断这类问题能自己修正，正在换方案重试，暂时不用人工介入（见下一步反思）。")
            elif detail.get("failure_kind"):
                plain_note = (f"复核完成：{s} 步成功、{k} 步跳过、{f} 步失败。"
                              f"出现「{detail.get('failure_kind')}」，这类问题不能靠重试解决，已转人工跟进。")
            else:
                prefix = f"第 {ev_round} 轮复核完成" if ev_round > 1 else "复核完成"
                plain_note = f"{prefix}：{s} 步成功、{k} 步跳过、{f} 步失败，本次处理闭环，结论已写入工单。"

        elif action == "ticket.assign":
            plain_title = "派单结果写入工单"
            plain_note = "上一步指派的维修人员已正式写入工单，并留下审计记录（与上一步是同一次操作，不是重复派单）。"

        elif action == "agent.rollback":
            plain_title = "撤销本次派单"
            plain_note = "人工撤销派单，把责任人恢复到指派前的状态，操作同样留痕。"

        elif action in ("tool.denied", "tool.invalid"):
            plain_title = "系统拦截了一次操作"
            plain_note = "权限或参数校验未通过，系统拒绝执行该动作，不会改动任何数据。"

        events.append({
            "at": a.get("occurred_at"),
            "kind": kind,
            "actor": actor,
            "title": title,
            "note": note,
            "plain_title": plain_title,
            "plain_note": plain_note,
            "tech": tech,
            "status": "degraded" if a.get("degraded") else "ok",
            "detail": detail,
            "round": ev_round,
        })

    for t in tools:
        status = t.get("status")
        # 工具执行按时间落在哪一轮：反思之后的重跑工具归入第 2 轮及以后
        tool_round = 1 + sum(1 for rt in reflect_times if rt and str(t.get("created_at") or "") >= rt)
        name = str(t.get("tool_name") or "")
        cn = TOOL_CN.get(name, name)
        st = STATUS_CN.get(str(status), status)
        args = t.get("tool_args")
        result = t.get("result")
        err = t.get("error")
        plain_note = ""
        if status == "succeeded":
            if name == "ticket.assign" and isinstance(result, dict):
                uid = str(result.get("assignee_id") or "")
                who = cand_names.get(uid) or (f"工号 {uid}" if uid else "维修人员")
                plain_note = f"把工单指派给「{who}」，已生效；只改责任人，不改工单业务状态。"
            elif name == "ticket.read":
                plain_note = "读取工单当前状态、优先级、责任人和组织信息，作为派单依据。"
            else:
                plain_note = f"{cn}，执行成功。"
        elif status == "failed":
            plain_note = (f"{cn}执行失败（{err or '工具返回失败'}），系统记录了失败原因，"
                          "下一步由 AI 判断是否自主换方案重试；不能自行修正时才转人工。")
        elif status in ("skipped", "denied"):
            plain_note = f"{cn}被跳过／拦截：{result.get('reason') if isinstance(result, dict) else (result or '按规则不执行')}，未改动数据。"
        else:
            plain_note = f"{cn}，状态 {st}。"
        if tool_round > 1:
            plain_note = f"第 {tool_round} 轮：{plain_note}"
        tech = [f"工具 = {name}", f"状态 = {st}", f"重试次数 = {t.get('retry_count') or 0}"]
        if t.get("idempotency_key"):
            tech.append(f"幂等键 = {t.get('idempotency_key')}")
        if args:
            tech.append("入参 = " + json.dumps(args, ensure_ascii=False, default=str))
        if result:
            tech.append("返回 = " + json.dumps(result, ensure_ascii=False, default=str))
        if err:
            tech.append("错误 = " + str(err))
        events.append({
            "at": t.get("created_at"),
            "kind": "tool",
            "actor": "system" if status in ("denied", "invalid") else "ai",
            "title": f"执行工具 {name}",
            "note": f"状态 {status}｜重试 {t.get('retry_count') or 0}｜幂等键 {(t.get('idempotency_key') or '-')[:16]}…",
            "plain_title": cn,
            "plain_note": plain_note,
            "tech": tech,
            "status": status,
            "detail": {"args": args, "result": result, "error": err},
            "round": tool_round,
        })

    # 触发事件（run）的审计是在图跑完后才落库的，时间戳最晚；但语义上它是整条链路的
    # 第一步，若不提前，前端时间线会出现最后一步标着「触发可控智能化」的倒错，电流
    # 跟踪的事件流也随之错乱。故恒定排首位，其余按时间升序。
    events.sort(key=lambda e: (0 if e.get("kind") == "run" else 1, str(e.get("at") or "")))
    return events


@router.get("/pending")
def list_pending(
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    """等待人工闸门的工单队列（审核闸门页顶部列表用）。

    stage='gate' 由智能体运行时回写；last_run 决定续跑走「起草图」还是「可控智能化图」。
    """
    rows = db.execute(
        sqltext("""
            SELECT t.ticket_no, t.status, t.priority, t.ticket_type,
                   t.ai_category, t.ai_confidence, t.fault_phenomenon, t.updated_at,
                   (SELECT a.action FROM audit_events a
                     WHERE a.tenant_id = t.tenant_id AND a.thread_id = t.ticket_no
                       AND a.action IN ('agent.run', :act_run)
                     ORDER BY a.occurred_at DESC LIMIT 1) AS last_run
            FROM tickets t
            WHERE t.tenant_id = :tid AND t.stage = 'gate' AND t.status <> 'closed'
            ORDER BY t.updated_at DESC
            LIMIT 50
        """),
        {"tid": user.tenant_id, "act_run": ACTION_RUN},
    ).mappings().all()
    return {
        "items": [
            {
                **dict(r),
                "mode": "automation" if r["last_run"] == ACTION_RUN else "draft",
                "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
            }
            for r in rows
        ]
    }


@router.get("/recent-auto")
def recent_auto(
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    """最近执行「实况」：有 ReAct 反思的工单优先展示，再配一张互补策略卡做对比。

    无 ReAct 时保持原逻辑：各取 1 张全自动放行 + 1 张人工闸门决策。
    两张卡走不同电路与电流节奏（全自动整条紫电流；人工闸门橙节点、电流停留更久），
    所以这里必须带回 strategy / decision / mode，前端据此渲染，不能只回置信度。
    数据取自审计 events（auto_release / human_decision / agent.reflect），按 thread_id 去重取最近一次。
    """
    def _fetch(action: str, with_decision: bool):
        decision_col = "a.detail->>'decision' AS decision," if with_decision else "NULL AS decision,"
        return db.execute(
            sqltext(f"""
                SELECT DISTINCT ON (a.thread_id)
                       a.thread_id AS ticket_no, a.occurred_at,
                       {decision_col}
                       a.detail->>'reason' AS reason,
                       a.detail->>'confidence' AS audit_confidence,
                       t.status, t.ai_category AS category,
                       t.ai_confidence AS confidence,
                       t.fault_phenomenon AS symptom
                FROM audit_events a
                LEFT JOIN tickets t
                       ON t.tenant_id = a.tenant_id AND t.ticket_no = a.thread_id
                WHERE a.tenant_id = :tid AND a.action = :act
                ORDER BY a.thread_id, a.occurred_at DESC
            """),
            {"tid": user.tenant_id, "act": action},
        ).mappings().all()

    newest = lambda rows: sorted(rows, key=lambda r: str(r["occurred_at"] or ""), reverse=True)

    auto_rows = newest(_fetch("agent.auto_release", False))
    human_rows = newest(_fetch(ACTION_DECISION, True))

    # ReAct 反思审计：同一工单多轮只取最近一轮；有回边执行的工单优先展示。
    react_rows = newest(db.execute(
        sqltext("""
            SELECT DISTINCT ON (a.thread_id)
                   a.thread_id AS ticket_no, a.occurred_at,
                   NULL AS decision,
                   a.detail->>'retry_plan' AS reason,
                   a.detail->>'round' AS round,
                   a.detail->>'reflection' AS reflection,
                   EXISTS (SELECT 1 FROM audit_events r
                           WHERE r.tenant_id = a.tenant_id AND r.thread_id = a.thread_id
                             AND r.action = 'agent.auto_release') AS auto_released,
                   t.status, t.ai_category AS category,
                   t.ai_confidence AS confidence,
                   t.fault_phenomenon AS symptom
            FROM audit_events a
            LEFT JOIN tickets t
                   ON t.tenant_id = a.tenant_id AND t.ticket_no = a.thread_id
            WHERE a.tenant_id = :tid AND a.action = 'agent.reflect'
            ORDER BY a.thread_id, a.occurred_at DESC
        """),
        {"tid": user.tenant_id},
    ).mappings().all())

    def _approve(rows, exclude: set[str]):
        """从人工决策里取「批准/编辑批准」，取不到再退而取任意一条。"""
        cands = [r for r in rows if r["ticket_no"] not in exclude]
        picked_h = next((r for r in cands if str(r["decision"] or "") in ("approve", "edit")), None)
        return picked_h or (cands[0] if cands else None)

    def _auto(rows, exclude: set[str]):
        cands = [r for r in rows if r["ticket_no"] not in exclude]
        return cands[0] if cands else None

    picked: list[tuple[object, str]] = []
    react = react_rows[0] if react_rows else None
    exclude: set[str] = set()
    if react is not None:
        exclude.add(react["ticket_no"])
        # 第二张取互补策略：ReAct 自己放行的就配一张人审，ReAct 走人审的就配一张全自动。
        react_auto = bool(react["auto_released"])
        companion = None
        if react_auto:
            companion = _approve(human_rows, exclude) or _auto(auto_rows, exclude)
        else:
            companion = _auto(auto_rows, exclude) or _approve(human_rows, exclude)
        picked.append((react, "react_auto" if react_auto else "react_human"))
        if companion is not None:
            auto_nos = {r["ticket_no"] for r in auto_rows}
            strategy = ("auto" if companion["ticket_no"] in auto_nos
                        else str(companion["decision"] or "approve"))
            picked.append((companion, strategy))
    else:
        # 无 ReAct：保持原逻辑——全自动 + 人工批准对比。
        first = _auto(auto_rows, exclude)
        if first is not None:
            exclude.add(first["ticket_no"])
            picked.append((first, "auto"))
        human = _approve(human_rows, exclude)
        if human is not None:
            picked.append((human, str(human["decision"] or "approve")))
        elif len(auto_rows) > 1:
            # 没有人审历史时回退成两张全自动，仍保证页面有对比内容
            second = _auto(auto_rows, {first["ticket_no"]} if first is not None else set())
            if second is not None:
                picked.append((second, "auto"))

    def mode_of(strategy: str) -> str:
        if strategy.startswith("react"):
            return "auto" if strategy == "react_auto" else "human"
        return "auto" if strategy == "auto" else ("reject" if strategy == "reject" else "human")

    return {
        "items": [
            {
                "ticket_no": r["ticket_no"],
                "status": r["status"],
                "category": r["category"],
                "confidence": float(r["confidence"] if r["confidence"] is not None else (r["audit_confidence"] or 0)),
                "symptom": r["symptom"],
                "reason": r["reason"],
                "decision": r["decision"],
                "strategy": strategy,
                "mode": mode_of(strategy),
                "is_react": strategy.startswith("react"),
                "react_round": int(str(r["round"] or 0)) if strategy.startswith("react") else None,
                "react_reflection": (r["reflection"] if strategy.startswith("react") else None),
                "released_at": r["occurred_at"].isoformat() if r["occurred_at"] else None,
            }
            for r, strategy in picked[:2]
        ]
    }


@router.get("/{ticket_no}/trace")
def trace_automation(
    ticket_no: str,
    user: CurrentUser = Depends(require_permission("ticket:view")),
):
    config = {"configurable": {"thread_id": ticket_no}}
    with make_saver() as saver:
        graph = build_automation_graph(checkpointer=saver)
        snap = graph.get_state(config)
    if not snap or not snap.values:
        raise HTTPException(404, "该工单无可控智能化执行记录")
    v = snap.values
    db = SessionLocal()
    try:
        tools = db.execute(
            sqltext("""
                SELECT id, tool_name, status, tool_args, result, error,
                       retry_count, idempotency_key, created_at
                FROM tool_executions WHERE tenant_id=:tid AND thread_id=:th
                ORDER BY id
            """),
            {"tid": user.tenant_id, "th": ticket_no},
        ).mappings().all()
        audit = db.execute(
            sqltext("""
                SELECT action, detail, degraded, failure_reason, occurred_at
                FROM audit_events WHERE tenant_id=:tid AND thread_id=:th
                ORDER BY occurred_at DESC LIMIT 100
            """),
            {"tid": user.tenant_id, "th": ticket_no},
        ).mappings().all()
    finally:
        db.close()
    tool_rows = [dict(r) for r in tools]
    audit_rows = [dict(r) for r in audit]
    return {
        "ticket_no": ticket_no,
        "stage": v.get("stage"),
        "state": {
            k: v.get(k) for k in (
                "category", "priority", "confidence", "decision", "human_decision",
                "human_note", "tool_plan", "tool_results", "dispatch_explanation",
                "failure_kind", "degraded", "result", "waiting_human",
            )
        },
        "tool_executions": tool_rows,
        "audit_events": audit_rows,
        "timeline": _build_timeline(v, tool_rows, audit_rows),
    }


@router.get("/tools")
def list_tools(user: CurrentUser = Depends(require_permission("ticket:view"))):
    return {"tools": allowed_tools(user.permissions)}


@router.get("/metrics")
def get_metrics(user: CurrentUser = Depends(require_permission("ticket:report"))):
    db = SessionLocal()
    try:
        return metrics_summary(db, tenant_id=user.tenant_id)
    finally:
        db.close()


@router.post("/{ticket_no}/rollback")
def rollback_assign(
    ticket_no: str,
    request: Request,
    user: CurrentUser = Depends(require_permission("ticket:approve")),
    db=Depends(get_db),
):
    ticket = get_ticket(db, tenant_id=user.tenant_id, ticket_no=ticket_no)
    row = db.execute(
        sqltext("""
            SELECT detail->'from' AS old_assignee
            FROM audit_events
            WHERE tenant_id=:tid AND ticket_id=:tk AND action='ticket.assign'
            ORDER BY occurred_at DESC LIMIT 1
        """),
        {"tid": user.tenant_id, "tk": ticket.id},
    ).mappings().first()
    if row is None:
        raise HTTPException(404, "该工单没有可回滚的派单记录")
    # 首次派单的 from 是 JSON null（原本无责任人）：回滚应清空责任人，而不是报错
    raw_old = row["old_assignee"]
    old = int(raw_old) if raw_old is not None else None
    new = ticket.assignee_id
    ticket.assignee_id = old
    db.flush()
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="agent.rollback",
        actor_id=user.id,
        ticket_id=ticket.id,
        thread_id=ticket_no,
        detail={"from": new, "to": old},
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    db.commit()
    return {"ticket_no": ticket_no, "assignee_id": old, "restored_from": new}
