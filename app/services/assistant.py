"""工单系统内置助手：确定性意图路由 + 只读工具 + LLM 兜底。

设计纪律（与智能体总体原则一致）：
- 工具只读：查工单、查指标、查知识、查权限；不提供任何写操作入口。
- 权限在服务层校验：模型只是「想查」，能不能查由 current_user.permissions 决定。
- 每条回答带依据（页面/规则/知识片段/工具），便于核对，不编造数据。
- 确定性意图先走规则（毫秒级），未命中才调 LLM；LLM 失败降级为引导语，不抛错。
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from sqlalchemy import text as sqltext
from sqlalchemy.orm import Session

from app.config import settings
from app.services.llm import llm_available, llm_json

TICKET_RE = re.compile(r"\bGD\d{6,16}\b", re.I)

PAGES = {
    "tickets": "工单列表",
    "ticket-new": "新建工单",
    "ticket-detail": "工单详情",
    "review": "审核闸门",
    "automation": "可控智能化",
    "knowledge": "知识库",
    "quality": "质检中心",
    "feedback": "纠错反馈",
    "roles": "角色与权限",
    "notifications": "通知规则",
    "audit": "审计中心",
    "dashboard": "数据看板",
}

# 系统使用问答（确定性部分）。每条都可以带 page 跳转与所需权限。
FAQ: list[dict[str, Any]] = [
    {
        "keys": ["建单", "创建工单", "新建工单", "报修"],
        "q": "怎么创建一张工单？",
        "a": "进入「新建工单」，填写工单类型、故障现象、优先级，并关联资产或客户（系统禁止自由文本，必须从台账选）。"
             "提交后状态为「已创建」，再点「提交复核」进入审核。",
        "page": "ticket-new",
    },
    {
        "keys": ["提交复核", "复核", "审核"],
        "q": "提交复核有什么前置条件？",
        "a": "两个硬条件：① 故障现象不能为空；② 必须已关联资产或客户。缺一条会被状态机守卫拦下（422）。"
             "通过后进入「待审核」，主管在详情页或审核闸门页做通过/退回。",
        "page": "review",
    },
    {
        "keys": ["挂起", "等备件", "暂停"],
        "q": "工单怎么挂起？",
        "a": "处理中的工单可转「挂起」，但必须填写挂起原因（等备件/等停机窗口/等客户确认）。"
             "挂起期间 SLA 计时暂停，恢复后继续计，避免把等备件算成无人处理。",
        "page": "ticket-detail",
    },
    {
        "keys": ["重开", "再次反馈", " reopened"],
        "q": "关闭后同一个问题又出现了怎么办？",
        "a": "用「重开」：系统会生成关联新单并引用原单号（parent_ticket_id），原单保持关闭状态，"
             "这样统计不会因为反复改写而失真。重开需要审批。",
        "page": "ticket-detail",
    },
    {
        "keys": ["完工", "完成", "关闭", "验收"],
        "q": "完工和关闭分别要填什么？",
        "a": "完工（→已完成）必须先填处理方案；提交验收（→待验收）由调度/主管操作；"
             "关闭（→已关闭）前必须同时有根因与解决方案，否则守卫拒绝。验收不通过可退回「处理中」重新处理。",
        "page": "ticket-detail",
    },
    {
        "keys": ["派单", "指派", "分配"],
        "q": "派单是怎么做的？",
        "a": "在详情页「派单」或用可控智能化由 AI 建议。AI 派单按技能熟练度、当前负载、就近、SLA 紧急度加权打分，"
             "打分过程写在执行追溯里（候选、命中、得分、权重），可核对也可回滚。",
        "page": "automation",
    },
    {
        "keys": ["可控智能化", "受控自动化", "自动化", "b4", "运行", "trace", "追溯"],  # 旧称/代号作兼容别名
        "q": "可控智能化点「运行」之后发生了什么？",
        "a": "输入工单号点运行后：图从 chief 路由 → 分类 → 置信度分档 → 起草 → 停在人工闸门（高风险动作前中断）；"
             "在「审核闸门」批准/编辑/拒绝后，从断点续跑：生成工具计划 → 逐个执行（权限+风险+幂等校验）→ 复核收尾。"
             "全过程在「可控智能化」页的执行追溯里可见：链路、工具明细、审计、派单解释。",
        "page": "automation",
    },
    {
        "keys": ["闸门", "人工", "审批", "approve", "拒绝"],
        "q": "人工闸门在哪里确认？",
        "a": "在「审核闸门」页，看到待审工单和智能体给出的动作、草稿与依据。可选批准、编辑后批准、拒绝；"
             "拒绝不会执行任何工具，工单保持原状。",
        "page": "review",
    },
    {
        "keys": ["通知", "提醒", "通知规则", "告警"],
        "q": "什么问题该通知谁，在哪里配？",
        "a": "在「通知规则」页配置：事件类型（建单/派单/超时/闸门待审等）+ 条件 + 收件人（角色/指定人/动态）+ 模板 + 优先级，"
             "可按 stop_on_match 控制是否继续匹配后续规则；改完可先用预览验证收件人。",
        "page": "notifications",
    },
    {
        "keys": ["权限", "角色", "rbac", "开通"],
        "q": "权限和角色怎么配？",
        "a": "在「角色与权限」页：新增角色 → 勾选权限码 → 给用户授权。流转权限单独成组（flow:*），"
             "比如质检员需要 flow:acceptance_pass 才能验收关闭；管理员有 flow:admin_override 可越权处理。",
        "page": "roles",
    },
    {
        "keys": ["审计", "证据链", "留痕", "日志"],
        "q": "怎么查操作留痕？",
        "a": "工单详情「审计」页签看这张单的完整证据链；「审计中心」看全域事件（可按动作/人/时间筛）。"
             "审计表只允许插入，不允许改删，智能体的每次工具调用都会留痕。",
        "page": "audit",
    },
    {
        "keys": ["指标", "看板", "闭环", "达标", "mttr", "sla"],
        "q": "看板上的指标怎么读？",
        "a": "「数据看板」汇总工单量、按期闭环率、首响达标率、人工接管率、自动化率与工具成功率。"
             "人工接管率不应为 0——归零通常意味着闸门失效。",
        "page": "dashboard",
    },
    {
        # 只认「怎么用」这类泛问；明确的「查知识库/SOP」要让给下面的 kb 检索路由
        "keys": ["知识库怎么用", "知识库入口", "什么是知识库"],
        "q": "知识库怎么用？",
        "a": "「知识库」页可入库文档（自动清洗脱敏、分块向量化）并做混合检索；"
             "检索结果带文档号与相似度，低于阈值会明确判定「无依据」，智能体不会编造方案。",
        "page": "knowledge",
    },
    {
        "keys": ["质检", "质量", "复核结论"],
        "q": "质检在流程里起什么作用？",
        "a": "「质检中心」对智能体给出的方案做合规与完整性检查（是否覆盖安全步骤、是否有依据、是否可执行）。"
             "质检不通过会带失败项回到处理环节或转人工，不会直接写入对客回复。",
        "page": "quality",
    },
    {
        "keys": ["纠错", "标注", "回流"],
        "q": "纠错反馈有什么用？",
        "a": "「纠错反馈」把人工判断（分类对不对、方案是否采纳）写进纠错池，供后续评测与阈值标定；"
             "这是让系统越用越准的数据入口。",
        "page": "feedback",
    },
]

SUGGESTIONS_DEFAULT = [
    "我有哪些权限？",
    "可控智能化点运行后发生了什么？",
    "看板上的闭环率怎么算？",
    "帮我查 GD1201173117",
]


@dataclass
class AssistantAnswer:
    answer: str
    intent: str
    citations: list[dict[str, Any]] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=lambda: list(SUGGESTIONS_DEFAULT))
    degraded: bool = False
    # 结构化知识命中：前端统一渲染卡片，无需再单独切「查知识库」模式
    kb_hits: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _page_cite(key: str) -> dict[str, Any]:
    return {"type": "page", "label": f"打开「{PAGES.get(key, key)}」", "route": f"/{key}"}


def _faq_hit(message: str) -> dict[str, Any] | None:
    low = message.lower()
    best = None
    for item in FAQ:
        score = sum(1 for k in item["keys"] if k.lower() in low)
        if score and (best is None or score > best[0]):
            best = (score, item)
    return best[1] if best else None


def _capability_lines(permissions: tuple[str, ...]) -> list[str]:
    groups = {
        "工单": [p for p in permissions if p.startswith("ticket:")],
        "流程流转": [p for p in permissions if p.startswith("flow:")],
        "知识库": [p for p in permissions if p.startswith("knowledge:")],
        "质检": [p for p in permissions if p.startswith("qc:")],
        "审计": [p for p in permissions if p.startswith("audit:")],
        "配置与权限": [p for p in permissions if p.startswith(("config:", "user:"))],
        "报表导出": [p for p in permissions if p.startswith(("report:", "finance:"))],
    }
    return [f"{k}：{'、'.join(sorted(v))}" for k, v in groups.items() if v]


def _ticket_lookup(db: Session, tenant_id: int, ticket_no: str) -> AssistantAnswer | None:
    row = db.execute(
        sqltext("""
            SELECT t.ticket_no, t.status, t.priority, t.ticket_type, t.fault_phenomenon,
                   t.ai_category, t.ai_confidence, t.ai_review_status,
                   u.display_name AS assignee, t.sla_deadline, t.created_at,
                   t.root_cause IS NOT NULL AND t.solution IS NOT NULL AS has_result
            FROM tickets t
            LEFT JOIN users u ON u.id = t.assignee_id
            WHERE t.tenant_id = :tid AND t.ticket_no = :no
        """),
        {"tid": tenant_id, "no": ticket_no},
    ).mappings().first()
    if not row:
        return AssistantAnswer(
            answer=f"没有找到工单 {ticket_no}（可能不属于当前租户或单号有误）。",
            intent="ticket_lookup",
            suggestions=["查一下我负责的工单", "看板现在什么情况？"],
        )
    status_cn = {
        "raised": "已创建", "reviewing": "待审核", "assigned": "已派单",
        "in_progress": "处理中", "awaiting": "挂起", "completed": "已完成",
        "pending_review": "待验收", "closed": "已关闭", "reopened": "重开",
    }.get(row["status"], row["status"])
    parts = [
        f"工单 {row['ticket_no']} 当前状态「{status_cn}」，优先级 {row['priority'] or '-'}。",
        f"故障现象：{(row['fault_phenomenon'] or '')[:60]}。",
        f"责任人：{row['assignee'] or '未派单'}。",
    ]
    if row["ai_category"]:
        conf = float(row["ai_confidence"] or 0)
        parts.append(f"AI 建议分类 {row['ai_category']}（置信度 {conf:.2f}，审核状态 {row['ai_review_status'] or '-'}）。")
    if row["sla_deadline"]:
        parts.append(f"SLA 截止：{row['sla_deadline']:%m-%d %H:%M}。")
    if not row["has_result"]:
        parts.append("根因/方案尚未填写，关闭前必须补全。")
    return AssistantAnswer(
        answer=" ".join(parts),
        intent="ticket_lookup",
        citations=[{"type": "page", "label": f"打开工单 {row['ticket_no']}", "route": f"/tickets/{row['ticket_no']}"}],
        tools=["ticket.read"],
        suggestions=["它走到哪一步了？", "可控智能化能做什么？", "看板闭环率是多少？"],
    )


def _stats(db: Session, tenant_id: int) -> AssistantAnswer:
    rows = db.execute(
        sqltext("SELECT status, count(*) c FROM tickets WHERE tenant_id=:tid GROUP BY status"),
        {"tid": tenant_id},
    ).mappings().all()
    by = {r["status"]: r["c"] for r in rows}
    total = sum(by.values()) or 0
    closed = by.get("closed", 0)
    rate = f"{closed / total * 100:.1f}%" if total else "-"
    detail = "、".join(f"{k} {v}" for k, v in sorted(by.items(), key=lambda x: -x[1]))
    return AssistantAnswer(
        answer=f"当前租户共 {total} 张工单：{detail}。按「已关闭 / 总量」粗算闭环率约 {rate}（精确口径见「数据看板」，"
               f"含按期达标与人工接管率）。",
        intent="stats",
        citations=[_page_cite("dashboard")],
        tools=["metrics.summary"],
        suggestions=["人工接管率多少？", "有多少单卡在待审核？", "可控智能化跑了多少单？"],
    )


def _kb(db: Session, tenant_id: int, query: str, actor_id: int) -> AssistantAnswer:
    from app.services.knowledge import search_documents  # 延迟导入，避免循环依赖

    try:
        res = search_documents(db, tenant_id=tenant_id, actor_id=actor_id, query=query, top_k=3)
    except Exception as e:  # noqa: BLE001
        return AssistantAnswer(answer=f"知识检索暂时不可用（{type(e).__name__}），可以稍后重试或直接打开知识库页。",
                               intent="kb_search", citations=[_page_cite("knowledge")], degraded=True)
    hits = (res or {}).get("hits") or []
    if not hits:
        return AssistantAnswer(
            answer="知识库里没有找到足够依据（低于相似度阈值）。按规则我不会编造方案，建议补充 SOP 文档或转人工处理。",
            intent="kb_search",
            citations=[_page_cite("knowledge")],
            tools=["kb.search"],
        )
    lines = []
    cites = []
    kb_hits = []
    for h in hits[:3]:
        # search_documents 返回的是 chunk_text（不是 content/snippet）；旧写法会显示空片段
        snippet = h.get("chunk_text") or h.get("content") or h.get("snippet") or ""
        raw_score = h.get("score")
        if raw_score is None:
            raw_score = h.get("similarity")
        loc = f"{h.get('doc_no') or '文档'}（{h.get('source_version') or '-'} · 块 {h.get('chunk_index')}）"
        lines.append(f"· {loc}{('《' + h['title'] + '》') if h.get('title') else ''}："
                     f"{snippet[:80]}…（得分 {float(raw_score or 0):.2f}）")
        cites.append({"type": "kb", "label": h.get("doc_no") or "知识片段",
                      "doc_no": h.get("doc_no"), "chunk_index": h.get("chunk_index"),
                      "score": raw_score, "route": "/knowledge"})
        kb_hits.append({
            "doc_no": h.get("doc_no"), "title": h.get("title"),
            "source_version": h.get("source_version"),
            "chunk_index": h.get("chunk_index"),
            "chunk_text": snippet[:400],
            "similarity": raw_score,
        })
    return AssistantAnswer(
        answer="检索到以下依据：\n" + "\n".join(lines),
        intent="kb_search",
        citations=cites + [_page_cite("knowledge")],
        tools=["kb.search"],
        suggestions=["按这个依据该怎么处理？", "还有别的 SOP 吗？"],
        kb_hits=kb_hits,
    )


def _llm_fallback(message: str, user, history: list[dict[str, str]]) -> AssistantAnswer | None:
    if not llm_available():
        return None
    sys_prompt = (
        "你是制造业智能工单系统的内置助手。只回答与工单系统使用、流程、权限、指标、智能体能力相关的问题。"
        "回答用简体中文，分点、简短（不超过 150 字），不要编造具体工单数据或数字。"
        "如果问题超出范围，就说明你只负责本系统，并建议去哪个页面查看。"
        "必须输出 JSON：{\"answer\": \"...\", \"suggestions\": [\"...\", \"...\"]}"
    )
    ctx = f"当前用户角色：{', '.join(user.roles) or '未知'}；拥有权限：{', '.join(user.permissions[:12]) or '无'}"
    msgs = [{"role": "system", "content": sys_prompt},
            {"role": "system", "content": ctx}]
    for h in history[-4:]:
        role = "user" if h.get("role") == "user" else "assistant"
        msgs.append({"role": role, "content": str(h.get("content") or "")[:500]})
    msgs.append({"role": "user", "content": message[:500]})
    data, meta = llm_json(msgs, temperature=0.2, timeout=12.0, retry=0)
    if not data:
        return None
    return AssistantAnswer(
        answer=str(data.get("answer") or "").strip() or "这个问题我暂时答不上来，可以换成具体页面或工单号再问一次。",
        intent="llm",
        citations=[],
        tools=[],
        suggestions=[s for s in (data.get("suggestions") or []) if isinstance(s, str)][:3] or list(SUGGESTIONS_DEFAULT),
        degraded=bool(meta.get("degraded")),
    )


def answer(
    db: Session,
    *,
    user,
    message: str,
    history: list[dict[str, str]] | None = None,
) -> AssistantAnswer:
    """意图路由：工单号 → 权限 → 指标 → FAQ → 知识 → LLM 兜底。"""
    msg = (message or "").strip()
    history = history or []
    perms = set(user.permissions)

    m = TICKET_RE.search(msg)
    if m:
        if "ticket:view" not in perms and "*" not in perms:
            return AssistantAnswer(
                answer="你没有查看工单的权限（ticket:view），无法查询工单详情。可联系管理员在「角色与权限」开通。",
                intent="denied", citations=[_page_cite("roles")],
            )
        found = _ticket_lookup(db, user.tenant_id, m.group(0).upper())
        if found:
            return found

    low = msg.lower()
    if any(k in low for k in ("权限", "角色", "我能做什么", "能干什么", "capabilit")):
        lines = _capability_lines(tuple(sorted(perms)))
        return AssistantAnswer(
            answer=("你当前的角色是 " + ("、".join(user.roles) or "未知") + "。可用权限：\n" + "\n".join(lines))
                   if lines else "你当前没有业务权限，请联系管理员授权。",
            intent="capabilities",
            citations=[_page_cite("roles")],
            suggestions=["怎么把工单挂起？", "可控智能化怎么跑？"],
        )

    if any(k in low for k in ("多少单", "统计", "看板", "闭环率", "指标", "超时")):
        if "ticket:view" in perms or "*" in perms:
            return _stats(db, user.tenant_id)

    hit = _faq_hit(msg)
    if hit:
        return AssistantAnswer(
            answer=hit["a"],
            intent="faq",
            citations=[_page_cite(hit["page"])] if hit.get("page") else [],
            suggestions=list(SUGGESTIONS_DEFAULT[:3]),
        )

    if any(k in low for k in ("sop", "手册", "怎么处理", "方案", "依据", "知识")):
        if "knowledge:view" in perms or "*" in perms:
            return _kb(db, user.tenant_id, msg, user.id)
        return AssistantAnswer(
            answer="你的角色没有知识库查看权限（knowledge:view），无法检索 SOP。",
            intent="denied", citations=[_page_cite("roles")],
        )

    llm_ans = _llm_fallback(msg, user, history)
    if llm_ans:
        return llm_ans

    return AssistantAnswer(
        answer="我可以帮你：① 查工单状态（直接发工单号）② 说明流程和规则（建单/复核/挂起/关闭/闸门/通知/权限）"
               "③ 查看板指标 ④ 检索 SOP 依据。你也可以点下面的推荐问题。",
        intent="help",
        suggestions=list(SUGGESTIONS_DEFAULT),
        degraded=True,
    )
