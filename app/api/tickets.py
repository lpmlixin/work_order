"""工单接口 B1：CRUD / 流转 / 派单 / 审计。"""
from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy import text as sqltext

from app.config import settings
from app.deps import CurrentUser, get_current_user, require_flow_actor, require_permission
from app.models import AuditEvent, Role, User, UserRole
from app.services.masking import mask_ticket_dict
from app.schemas.ticket import (
    AssignRequest,
    AuditOut,
    ProgressOut,
    RemindOut,
    RemindRequest,
    TicketCreate,
    TicketListOut,
    TicketOut,
    TicketPatch,
    TimelineEventOut,
    TransitionRequest,
)
from app.services.audit import write_audit
from app.services.remind import remind_ticket
from app.services.timeline import get_progress, get_timeline
from app.services.tickets import (
    assign_ticket,
    create_ticket,
    get_ticket,
    list_tickets,
    patch_ticket,
    transition_ticket,
)
from app.db import get_db

router = APIRouter(prefix="/tickets", tags=["工单"])


def _ctx(request: Request):
    return (
        request.client.host if request.client else None,
        request.headers.get("user-agent"),
    )


@router.get("/meta/assets", response_model=list[dict])
def meta_assets(
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    """资产台账（本租户 active）：建单表单下拉数据源。"""
    from app.models import Asset
    rows = db.execute(
        select(Asset).where(Asset.tenant_id == user.tenant_id, Asset.status == "active").order_by(Asset.asset_no)
    ).scalars().all()
    return [
        {"id": int(a.id), "asset_no": a.asset_no, "name": a.name,
         "model": a.model, "serial_no": a.serial_no, "location": a.location}
        for a in rows
    ]


@router.get("/meta/customers", response_model=list[dict])
def meta_customers(
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    """客户主数据（本租户）：建单表单下拉数据源（联系方式已脱敏字段不外露）。"""
    from app.models import Customer
    rows = db.execute(
        select(Customer).where(Customer.tenant_id == user.tenant_id).order_by(Customer.customer_no)
    ).scalars().all()
    return [
        {"id": int(c.id), "customer_no": c.customer_no, "name": c.name,
         "level": c.level, "sla_tier": c.sla_tier}
        for c in rows
    ]


@router.post("", response_model=TicketOut, status_code=201)
def create(
    payload: TicketCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("ticket:edit")),
    db=Depends(get_db),
):
    ip, ua = _ctx(request)
    return create_ticket(
        db,
        tenant_id=user.tenant_id,
        creator_id=user.id,
        payload=payload,
        creator_role=user.roles[0] if user.roles else None,
        ip=ip,
        user_agent=ua,
    )


def _mask_out(db, user: CurrentUser, obj) -> dict:
    """V3 读时脱敏：先序列化为 dict 再按角色脱敏，默认全脱敏白名单放行。"""
    data = TicketOut.model_validate(obj).model_dump()
    if settings.mask_read_enabled:
        mask_ticket_dict(db, user.tenant_id, data, user.roles)
    # 责任人姓名不在 tickets 表里，列表/详情都要能显示名字而不是 ID
    if obj.assignee_id:
        name = db.execute(
            sqltext("SELECT display_name FROM users WHERE id = :uid"),
            {"uid": obj.assignee_id},
        ).scalar()
        data["assignee_name"] = name
    return data


@router.get("", response_model=TicketListOut)
def list_(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: str | None = None,
    priority: str | None = None,
    assignee_id: int | None = None,
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    total, rows = list_tickets(
        db,
        tenant_id=user.tenant_id,
        page=page,
        page_size=page_size,
        status_filter=status,
        priority=priority,
        assignee_id=assignee_id,
    )
    items = [_mask_out(db, user, r) for r in rows]
    return TicketListOut(total=total, page=page, page_size=page_size, items=items)


@router.get("/assignees")
def list_assignees(
    ticket_no: str | None = Query(default=None, max_length=64),
    category: str | None = Query(default=None, max_length=64),
    user: CurrentUser = Depends(require_permission("ticket:assign")),
    db=Depends(get_db),
):
    """可派单候选人（手工下拉与自动派单共用同一候选集与权重）。

    候选集：engineer/vendor 角色，或持有对应品类认证技能的人；
    打分：技能×0.4 + 负载×0.25 + 就近×0.15 + 紧急×0.2（与 _rule_plan 一致）。
    传 ticket_no 时按该单的分类/组织/优先级打分；不传则用 category 参数或 general。
    """
    from app.services.planner import _score, suggest_assignees

    cat = category or "general"
    ticket_org = None
    priority = ""
    if ticket_no:
        t = db.execute(
            sqltext("SELECT ai_category, org_unit_id, priority FROM tickets WHERE tenant_id=:tid AND ticket_no=:no"),
            {"tid": user.tenant_id, "no": ticket_no},
        ).mappings().first()
        if t:
            cat = t["ai_category"] or cat
            ticket_org = int(t["org_unit_id"]) if t["org_unit_id"] else None
            priority = str(t["priority"] or "")

    rows = suggest_assignees(db, tenant_id=user.tenant_id, category=cat, limit=20)
    users = db.execute(
        select(User).where(User.tenant_id == user.tenant_id)
    ).scalars().all()
    username_map = {int(u.id): u.username for u in users}
    role_names = {int(r.id): r.code for r in db.execute(select(Role)).scalars().all()}
    roles_map: dict[int, list[str]] = {}
    for ur in db.execute(
        select(UserRole).where(
            UserRole.tenant_id == user.tenant_id, UserRole.revoked_at.is_(None)
        )
    ).scalars().all():
        code = role_names.get(int(ur.role_id))
        if code:
            roles_map.setdefault(int(ur.user_id), []).append(code)

    items = [
        {
            "id": int(r["id"]),
            "username": username_map.get(int(r["id"]), ""),
            "display_name": r["display_name"],
            "roles": roles_map.get(int(r["id"]), []),
            "org_unit_id": int(r["org_unit_id"]) if r["org_unit_id"] else None,
            "skill_hit": int(r["skill_hit"]),
            "skill_level": int(r["skill_level"]),
            "active_load": int(r["active_load"]),
            "score": round(_score(dict(r), ticket_org=ticket_org, priority=priority), 4),
        }
        for r in rows
    ]
    items.sort(key=lambda x: x["score"], reverse=True)
    return {"category": cat, "items": items}


@router.get("/{ticket_no}", response_model=TicketOut)
def detail(
    ticket_no: str,
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    t = get_ticket(db, user.tenant_id, ticket_no)
    return _mask_out(db, user, t)


@router.patch("/{ticket_no}", response_model=TicketOut)
def patch(
    ticket_no: str,
    payload: TicketPatch,
    request: Request,
    user: CurrentUser = Depends(require_permission("ticket:edit")),
    db=Depends(get_db),
):
    ip, ua = _ctx(request)
    return patch_ticket(
        db,
        tenant_id=user.tenant_id,
        actor_id=user.id,
        ticket_no=ticket_no,
        patch=payload,
        ip=ip,
        user_agent=ua,
    )


@router.post("/{ticket_no}/transition")
def transition(
    ticket_no: str,
    payload: TransitionRequest,
    request: Request,
    user: CurrentUser = Depends(require_flow_actor()),
    db=Depends(get_db),
):
    ip, ua = _ctx(request)
    t, rule, approval = transition_ticket(
        db,
        tenant_id=user.tenant_id,
        actor_id=user.id,
        roles=user.roles,
        # V3：权限码流转判定；关开关则传 None 回退 required_role 别名
        permissions=user.permissions if settings.flow_permissions_enabled else None,
        ticket_no=ticket_no,
        to_status=payload.to_status,
        reason=payload.reason,
        interrupt_payload=payload.interrupt_payload,
        ip=ip,
        user_agent=ua,
    )
    reused = bool(getattr(approval, "_reused", False))
    if reused:
        message = f"该流转已提交审批，请勿重复提交（审批单 #{approval.id}）"
    elif approval:
        message = f"已生成审批申请 #{approval.id}，请在「业务审批」处理"
    else:
        message = f"流转完成：{rule.from_status} → {rule.to_status}"
    return {
        "ticket_no": t.ticket_no,
        "status": t.status,
        "stage": t.stage,
        "requested": rule.to_status,
        "need_approval": rule.need_approval,
        "approval_id": approval.id if approval else None,
        "reused_approval": reused,
        "message": message,
    }


@router.post("/{ticket_no}/assign", response_model=TicketOut)
def assign(
    ticket_no: str,
    payload: AssignRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("ticket:assign")),
    db=Depends(get_db),
):
    ip, ua = _ctx(request)
    return assign_ticket(
        db,
        tenant_id=user.tenant_id,
        actor_id=user.id,
        ticket_no=ticket_no,
        assignee_id=payload.assignee_id,
        reason=payload.reason,
        ip=ip,
        user_agent=ua,
    )


@router.get("/{ticket_no}/audit", response_model=list[AuditOut])
def audit(
    ticket_no: str,
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    t = get_ticket(db, user.tenant_id, ticket_no)
    return (
        db.query(AuditEvent)
        .filter(AuditEvent.tenant_id == user.tenant_id, AuditEvent.ticket_id == t.id)
        .order_by(AuditEvent.occurred_at.desc())
        .limit(200)
        .all()
    )


@router.get("/{ticket_no}/timeline", response_model=list[TimelineEventOut])
def timeline(
    ticket_no: str,
    action: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    """工单时间线：从 audit_events 投影，正序（早→晚），可读标题+结构化 detail。"""
    return get_timeline(
        db,
        tenant_id=user.tenant_id,
        ticket_no=ticket_no,
        action_filter=action,
        limit=limit,
        offset=offset,
    )


@router.get("/{ticket_no}/progress", response_model=ProgressOut)
def progress(
    ticket_no: str,
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    """进度查询：当前状态 + SLA 剩余 + 已走节点 + 下一步可流转动作（含角色判定）。"""
    return get_progress(
        db,
        tenant_id=user.tenant_id,
        ticket_no=ticket_no,
        roles=user.roles,
        # V3：下一步可流转按权限码判定；关开关回退别名
        permissions=user.permissions if settings.flow_permissions_enabled else None,
    )


@router.post("/{ticket_no}/remind", response_model=RemindOut)
def remind(
    ticket_no: str,
    payload: RemindRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    """催单提醒：写通知 + 审计留痕 + 进入 timeline；冷却窗口防刷。"""
    ip, ua = _ctx(request)
    return remind_ticket(
        db,
        tenant_id=user.tenant_id,
        actor_id=user.id,
        ticket_no=ticket_no,
        note=payload.note,
        ip=ip,
        user_agent=ua,
    )
