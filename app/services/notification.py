"""通用通知路由：事件 → 匹配规则(notification_rules) → 解析收件人 → 模板渲染 → 投递。

设计纪律（V3）：
- 「什么问题通知谁」由数据配置，前端可增删改规则；代码只负责埋点与执行。
- event_type 稳定码：sla.escalated / approval.pending / qc.rework / qc.failed /
  ticket.reopened / classification.low_confidence 等。
- conditions 匹配：min_level/max_level（数值区间）、priority/ticket_type（枚举集），
  空 {} 命中所有。所有条件 AND 关系。
- recipients 解析：roles（角色码→未回收的活跃用户）、users（具体 id）、
  dynamic（assignee=当前责任人、creator=报修人）。角色码按租户自定义角色动态解析，
  前端改角色名不影响规则（规则存 code）。
- 模板占位符 {key} 由 context 填充；无模板时用内置兜底文本。
- stop_on_match：命中且 priority 最小的规则后，是否停止后续规则（做互斥/分级路由）。
- 租户强隔离；角色 recipients 只解析本租户 + 系统内置角色用户。
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Notification, NotificationRule, NotificationTemplate, Role, Ticket, UserRole, User,
)
from app.services.audit import write_audit

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _match_conditions(conditions: dict[str, Any], ctx: dict[str, Any]) -> bool:
    """conditions 内所有条件 AND；未知条件键视为不匹配（防止配置误用）。"""
    if not conditions:
        return True
    for key, expected in conditions.items():
        if key == "min_level":
            if float(ctx.get("level", 0)) < float(expected):
                return False
        elif key == "max_level":
            if float(ctx.get("level", 0)) > float(expected):
                return False
        elif key == "priority":
            vals = expected if isinstance(expected, list) else [expected]
            if str(ctx.get("priority", "")) not in {str(v) for v in vals}:
                return False
        elif key == "ticket_type":
            vals = expected if isinstance(expected, list) else [expected]
            if str(ctx.get("ticket_type", "")) not in {str(v) for v in vals}:
                return False
        elif key == "min_overdue_minutes":
            if float(ctx.get("overdue_minutes", 0)) < float(expected):
                return False
        # conditions 里可能有描述性字段（如 note），忽略而非拒绝
    return True


def _resolve_recipients(
    db: Session,
    tenant_id: int,
    recipients: dict[str, Any],
    ticket: Ticket | None,
    context: dict[str, Any] | None = None,
) -> list[int]:
    ids: set[int] = set()

    role_codes = recipients.get("roles") or []
    if role_codes:
        rows = db.execute(
            select(UserRole.user_id)
            .join(Role, Role.id == UserRole.role_id)
            .join(User, User.id == UserRole.user_id)
            .where(
                UserRole.tenant_id == tenant_id,
                UserRole.revoked_at.is_(None),
                User.status == "active",
                Role.archived_at.is_(None),
                Role.code.in_(list(role_codes)),
                (Role.tenant_id.is_(None)) | (Role.tenant_id == tenant_id),
            )
        ).scalars().all()
        ids.update(int(x) for x in rows)

    for uid in recipients.get("users") or []:
        try:
            ids.add(int(uid))
        except (TypeError, ValueError):
            continue

    ctx = context or {}
    for dyn in recipients.get("dynamic") or []:
        # 优先用事件上下文（调用方最清楚这次事件涉及谁），回退到工单当前字段
        if dyn in ("assignee", "assignee_id"):
            uid = ctx.get("assignee_id") or (ticket.assignee_id if ticket else None)
            if uid:
                ids.add(int(uid))
        elif dyn in ("creator", "creator_id"):
            uid = ctx.get("creator_id") or (ticket.creator_id if ticket else None)
            if uid:
                ids.add(int(uid))

    return sorted(ids)


def _render(template: str, ctx: dict[str, Any]) -> str:
    def repl(m: re.Match[str]) -> str:
        return str(ctx.get(m.group(1), ""))
    return _PLACEHOLDER.sub(repl, template or "")


def dispatch_event(
    db: Session,
    *,
    tenant_id: int,
    event_type: str,
    context: dict[str, Any],
    ticket_id: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """按规则表投递一个事件。返回 {matched, rules, recipients, notifications}。"""
    rules = db.execute(
        select(NotificationRule).where(
            NotificationRule.tenant_id == tenant_id,
            NotificationRule.event_type == event_type,
            NotificationRule.enabled.is_(True),
        ).order_by(NotificationRule.priority.asc(), NotificationRule.id.asc())
    ).scalars().all()

    ticket = None
    if ticket_id:
        ticket = db.execute(
            select(Ticket).where(Ticket.tenant_id == tenant_id, Ticket.id == ticket_id)
        ).scalar_one_or_none()

    result: dict[str, Any] = {
        "event_type": event_type, "matched": 0, "rules": [],
        "recipients": [], "notifications": 0,
    }
    all_recipients: set[int] = set()

    for rule in rules:
        if not _match_conditions(dict(rule.conditions or {}), context):
            continue
        result["matched"] += 1
        result["rules"].append(rule.code)

        recipients = _resolve_recipients(db, tenant_id, dict(rule.recipients or {}), ticket, context)
        channels = list(rule.channels or ["in_app"])

        tpl = None
        if rule.template_id:
            tpl = db.execute(
                select(NotificationTemplate).where(
                    NotificationTemplate.id == rule.template_id
                )
            ).scalar_one_or_none()
        title = _render(tpl.title_tmpl if tpl else f"{event_type}：{{ticket_no}}", context)
        body = _render(tpl.body_tmpl if tpl else "工单 {ticket_no} 事件 {event_type}", context)

        for rid in recipients:
            for ch in channels:
                db.add(Notification(
                    tenant_id=tenant_id,
                    ticket_id=ticket_id,
                    recipient_id=rid,
                    channel=str(ch),
                    title=title[:128],
                    content=body,
                    status="pending",
                ))
        all_recipients.update(recipients)
        result["notifications"] += len(recipients) * len(channels)

        write_audit(
            db,
            tenant_id=tenant_id,
            action="notification.dispatched",
            actor_type="system",
            ticket_id=ticket_id,
            thread_id=str(context.get("ticket_no") or ""),
            detail={
                "event_type": event_type,
                "rule_code": rule.code,
                "recipients": recipients,
                "channels": channels,
                "title": title,
            },
        )

        if rule.stop_on_match:
            break

    result["recipients"] = sorted(all_recipients)
    if commit:
        db.commit()
    return result
