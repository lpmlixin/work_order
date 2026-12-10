"""V3 通知规则管理接口：前端可视化配置「什么问题通知谁」。

- 规则 CRUD：增删改查 notification_rules（租户隔离）。
- 模板 CRUD：notification_templates（系统内置只读，租户可自建）。
- 试算预览：给定 event_type + 样例上下文，返回命中的规则与收件人，不落库——
  前端配置后先试算再启用，避免配错通知对象。
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select

from app.db import get_db
from app.deps import CurrentUser, require_permission
from app.models import NotificationRule, NotificationTemplate
from app.schemas.notify_admin import (
    NotificationPreviewRequest, NotificationRuleCreate, NotificationRuleOut,
    NotificationRuleUpdate, NotificationTemplateCreate, NotificationTemplateOut,
)
from app.services.audit import write_audit
from app.services.notification import _match_conditions, _resolve_recipients

router = APIRouter(prefix="/notifications/admin", tags=["通知规则管理"])


@router.get("/rules", response_model=list[NotificationRuleOut])
def list_rules(
    enabled: bool | None = None,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    q = select(NotificationRule).where(NotificationRule.tenant_id == user.tenant_id)
    if enabled is not None:
        q = q.where(NotificationRule.enabled.is_(enabled))
    rows = db.execute(q.order_by(NotificationRule.priority, NotificationRule.id)).scalars().all()
    return [NotificationRuleOut.model_validate(r) for r in rows]


@router.post("/rules", response_model=NotificationRuleOut, status_code=201)
def create_rule(
    payload: NotificationRuleCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    exists = db.execute(
        select(NotificationRule).where(
            NotificationRule.tenant_id == user.tenant_id, NotificationRule.code == payload.code
        )
    ).scalar_one_or_none()
    if exists:
        raise HTTPException(409, f"规则码 {payload.code} 已存在")
    rule = NotificationRule(tenant_id=user.tenant_id, **payload.model_dump())
    db.add(rule)
    db.flush()
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="notification.rule.created",
        actor_id=user.id,
        thread_id=payload.code,
        detail={"code": payload.code, "event_type": payload.event_type},
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    db.commit()
    db.refresh(rule)
    return NotificationRuleOut.model_validate(rule)


@router.patch("/rules/{rule_id}", response_model=NotificationRuleOut)
def update_rule(
    rule_id: int,
    payload: NotificationRuleUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    rule = db.execute(
        select(NotificationRule).where(
            NotificationRule.id == rule_id, NotificationRule.tenant_id == user.tenant_id
        )
    ).scalar_one_or_none()
    if not rule:
        raise HTTPException(404, "规则不存在")
    for k, v in payload.model_dump(exclude_unset=True).items():
        setattr(rule, k, v)
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="notification.rule.updated",
        actor_id=user.id,
        thread_id=rule.code,
        detail={"rule_id": rule_id, **payload.model_dump(exclude_unset=True)},
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    db.commit()
    db.refresh(rule)
    return NotificationRuleOut.model_validate(rule)


@router.delete("/rules/{rule_id}", response_model=NotificationRuleOut)
def delete_rule(
    rule_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    """不可物理删除：停用规则（enabled=false），规则记录与审计均保留。"""
    rule = db.execute(
        select(NotificationRule).where(
            NotificationRule.id == rule_id, NotificationRule.tenant_id == user.tenant_id
        )
    ).scalar_one_or_none()
    if not rule:
        raise HTTPException(404, "规则不存在")
    rule.enabled = False
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="notification.rule.disabled",
        actor_id=user.id,
        thread_id=rule.code,
        detail={"code": rule.code, "event_type": rule.event_type,
                "note": "停用保留记录，不物理删除"},
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    db.commit()
    db.refresh(rule)
    return NotificationRuleOut.model_validate(rule)


@router.get("/templates", response_model=list[NotificationTemplateOut])
def list_templates(
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    rows = db.execute(
        select(NotificationTemplate).where(
            (NotificationTemplate.tenant_id.is_(None))
            | (NotificationTemplate.tenant_id == user.tenant_id)
        ).order_by(NotificationTemplate.tenant_id.is_(None).desc(), NotificationTemplate.code)
    ).scalars().all()
    return [NotificationTemplateOut.model_validate(t) for t in rows]


@router.post("/templates", response_model=NotificationTemplateOut, status_code=201)
def create_template(
    payload: NotificationTemplateCreate,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    exists = db.execute(
        select(NotificationTemplate).where(
            NotificationTemplate.tenant_id == user.tenant_id,
            NotificationTemplate.code == payload.code,
        )
    ).scalar_one_or_none()
    if exists:
        raise HTTPException(409, f"模板码 {payload.code} 已存在")
    tpl = NotificationTemplate(tenant_id=user.tenant_id, **payload.model_dump())
    db.add(tpl)
    db.commit()
    db.refresh(tpl)
    return NotificationTemplateOut.model_validate(tpl)


@router.post("/preview")
def preview_rules(
    payload: NotificationPreviewRequest,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    """试算：命中哪些规则、通知哪些用户（解析收件人），不写库不投递。"""
    rules = db.execute(
        select(NotificationRule).where(
            NotificationRule.tenant_id == user.tenant_id,
            NotificationRule.event_type == payload.event_type,
            NotificationRule.enabled.is_(True),
        ).order_by(NotificationRule.priority, NotificationRule.id)
    ).scalars().all()

    ticket = None
    if payload.ticket_id:
        from app.models import Ticket
        ticket = db.execute(
            select(Ticket).where(
                Ticket.tenant_id == user.tenant_id, Ticket.id == payload.ticket_id
            )
        ).scalar_one_or_none()

    matched: list[dict] = []
    for rule in rules:
        if not _match_conditions(dict(rule.conditions or {}), payload.context):
            continue
        recipients = _resolve_recipients(
            db, user.tenant_id, dict(rule.recipients or {}), ticket
        )
        matched.append({
            "rule_code": rule.code,
            "priority": rule.priority,
            "stop_on_match": bool(rule.stop_on_match),
            "recipients": recipients,
            "channels": list(rule.channels or []),
        })
        if rule.stop_on_match:
            break
    return {
        "event_type": payload.event_type,
        "matched": len(matched),
        "rules": matched,
    }
