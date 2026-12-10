"""可控智能化工具具体实现：只读查询 + 受控写工具。所有 handler 都在工具层校验后调用。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text as sqltext
from sqlalchemy.orm import Session

from app.config import settings
from app.models import TicketComment
from app.services.failure import BusinessFailure, DeterministicFailure, DependencyFailure
from app.services.knowledge import search_documents
from app.services.tickets import assign_ticket


@dataclass(frozen=True)
class ToolContext:
    tenant_id: int
    actor_id: int
    thread_id: str
    ticket_no: str
    ticket_id: int | None
    permissions: tuple[str, ...]
    roles: tuple[str, ...]
    ip: str | None = None
    user_agent: str | None = None


def load_user_context(db: Session, *, tenant_id: int, actor_id: int, thread_id: str, ticket_no: str) -> ToolContext:
    """重试 worker 用：从 DB 重新读权限，不信任旧 JWT 快照。"""
    perms = db.execute(
        sqltext("""
            SELECT DISTINCT p.code
            FROM users u
            JOIN user_roles ur ON ur.user_id = u.id AND ur.revoked_at IS NULL
            JOIN role_permissions rp ON rp.role_id = ur.role_id AND rp.effect = 'allow'
            JOIN permissions p ON p.id = rp.permission_id
            WHERE u.id = :aid AND u.tenant_id = :tid
        """),
        {"aid": actor_id, "tid": tenant_id},
    ).scalars().all()
    roles = db.execute(
        sqltext("""
            SELECT DISTINCT r.code FROM users u
            JOIN user_roles ur ON ur.user_id = u.id AND ur.revoked_at IS NULL
            JOIN roles r ON r.id = ur.role_id
            WHERE u.id = :aid AND u.tenant_id = :tid
        """),
        {"aid": actor_id, "tid": tenant_id},
    ).scalars().all()
    t = db.execute(
        sqltext("SELECT id FROM tickets WHERE tenant_id = :tid AND ticket_no = :no"),
        {"tid": tenant_id, "no": ticket_no},
    ).mappings().first()
    return ToolContext(
        tenant_id=tenant_id,
        actor_id=actor_id,
        thread_id=thread_id,
        ticket_no=ticket_no,
        ticket_id=int(t["id"]) if t else None,
        permissions=tuple(str(p) for p in perms),
        roles=tuple(str(r) for r in roles),
    )


def kb_search(db: Session, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    r = search_documents(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.actor_id,
        query=str(args["query"]),
        top_k=int(args.get("top_k", 5)),
        ip=ctx.ip,
        user_agent=ctx.user_agent,
    )
    return {
        "answerable": bool(r.get("answerable")),
        "search_engine": r.get("search_engine"),
        "hits": [{"doc_no": h.get("doc_no"), "score": h.get("score")} for h in r.get("hits", [])[:5]],
    }


def ticket_read(db: Session, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    row = db.execute(
        sqltext("""
            SELECT ticket_no, status, priority, assignee_id, org_unit_id,
                   ai_category, ai_confidence, ai_review_status
            FROM tickets WHERE tenant_id = :tid AND ticket_no = :no
        """),
        {"tid": ctx.tenant_id, "no": args.get("ticket_no") or ctx.ticket_no},
    ).mappings().first()
    if not row:
        raise BusinessFailure("工单不存在或不属于当前租户")
    return dict(row)


def user_load(db: Session, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    uid = args.get("user_id")
    if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
        raise DeterministicFailure("user_id 必须是正整数")
    row = db.execute(
        sqltext("""
            SELECT u.id, u.username, u.display_name, u.status, u.org_unit_id,
                   (SELECT count(*) FROM tickets t
                    WHERE t.tenant_id = u.tenant_id AND t.assignee_id = u.id
                      AND t.status IN ('assigned','in_progress')) AS active_load
            FROM users u WHERE u.tenant_id = :tid AND u.id = :uid
        """),
        {"tid": ctx.tenant_id, "uid": uid},
    ).mappings().first()
    if not row:
        raise BusinessFailure("候选人不存在或不属于当前租户")
    skills = db.execute(
        sqltext("""
            SELECT skill_tag, proficiency, certified FROM user_skills
            WHERE tenant_id = :tid AND user_id = :uid
        """),
        {"tid": ctx.tenant_id, "uid": uid},
    ).mappings().all()
    out = dict(row)
    out["skills"] = [dict(s) for s in skills]
    return out


def ticket_assign(db: Session, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    # 演示注入：仅用于 ReAct 案例的首轮失败模拟，由 planner 在 react_demo 下写入；
    # 生产链路不会带这个参数。抛 BusinessFailure 是可自主修正类型，触发反思换候选。
    injected = args.get("_inject_fail")
    if injected:
        raise BusinessFailure(str(injected))
    if not settings.tool_auto_dispatch:
        raise DeterministicFailure("TOOL_AUTO_DISPATCH=false，当前仅影子模式")
    t = assign_ticket(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.actor_id,
        ticket_no=ctx.ticket_no,
        assignee_id=int(args["assignee_id"]),
        reason=str(args.get("reason") or "AI 受控自动派单"),
        ip=ctx.ip,
        user_agent=ctx.user_agent,
    )
    return {"ticket_no": t.ticket_no, "assignee_id": t.assignee_id, "status": t.status}


def ticket_add_comment(db: Session, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if not ctx.ticket_id:
        raise BusinessFailure("工单不存在，无法写备注")
    c = TicketComment(
        tenant_id=ctx.tenant_id,
        ticket_id=ctx.ticket_id,
        author_id=ctx.actor_id,
        author_type="ai_agent",
        content=str(args["content"]),
        visibility="internal",
        is_draft=True,
        created_at=datetime.now(timezone.utc),
    )
    db.add(c)
    db.flush()
    db.commit()
    return {"comment_id": c.id, "is_draft": True}


def erp_sync(db: Session, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if not settings.enable_external_writes:
        raise DependencyFailure("ENABLE_EXTERNAL_WRITES=false，外部回写默认关闭")
    raise DependencyFailure("ERP/MES 适配器尚未接入（当前只提供幂等骨架）")


def forbidden(db: Session, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    raise DeterministicFailure("该工具默认禁止自动调用，只能人工在前端发起")


HANDLERS = {
    "kb_search": kb_search,
    "ticket_read": ticket_read,
    "user_load": user_load,
    "ticket_assign": ticket_assign,
    "ticket_add_comment": ticket_add_comment,
    "erp_sync": erp_sync,
    "forbidden": forbidden,
}
