"""SLA 计时与自动升级。

设计纪律：
- 只通知 + 审计，不改工单业务状态/责任人（受控升级，SLA_ESCALATION_ASSIGN 默认 false）。
- 工作时间计算：work_calendars.workdays/work_start/work_end + holidays（含调休 is_workday=true）。
- 挂起（awaiting）区间从 audit_events 的 status transition 推导，暂停时长不计入 SLA。
- 幂等：同一 ticket_id + level 只升级一次（audit_events.sla.escalated 去重）。
- 全部查询强制 tenant_id 隔离。

时间统一用 UTC 存储（数据库 TIMESTAMPTZ）；时区转换通过 zoneinfo.ZoneInfo(calendar.timezone)。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AuditEvent, Holiday, Notification, Role, SlaEscalation, SlaPolicy, Ticket, UserRole, WorkCalendar
from app.services.audit import write_audit
from app.services.notification import dispatch_event

# 已修复/待验收/关闭：不再计入 SLA 解决超时；reopened（重开）仍需重新计时
TERMINAL_STATUSES = {"completed", "pending_review", "closed"}


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _calendar(db: Session, tenant_id: int, policy: SlaPolicy) -> WorkCalendar | None:
    if policy.calendar_id:
        return db.execute(
            select(WorkCalendar).where(
                WorkCalendar.tenant_id == tenant_id, WorkCalendar.id == policy.calendar_id
            )
        ).scalar_one_or_none()
    return db.execute(
        select(WorkCalendar).where(WorkCalendar.tenant_id == tenant_id).order_by(WorkCalendar.id)
    ).scalars().first()


def _holiday_set(db: Session, tenant_id: int, calendar_id: int) -> tuple[set[date], set[date]]:
    """返回 (非工作日集合, 调休工作日集合)，按日历维度。"""
    rows = db.execute(
        select(Holiday).where(Holiday.tenant_id == tenant_id, Holiday.calendar_id == calendar_id)
    ).scalars().all()
    off = {r.holiday_date for r in rows if not r.is_workday}
    make_up = {r.holiday_date for r in rows if r.is_workday}
    return off, make_up


def business_minutes_between(
    db: Session,
    *,
    tenant_id: int,
    start: datetime,
    end: datetime,
    policy: SlaPolicy | None,
) -> float:
    """按工作日历计算 [start, end) 内的工作分钟数。

    policy.work_hours_only=false 时退化为自然分钟。含调休与节假日。
    """
    start, end = _aware(start), _aware(end)
    if end <= start:
        return 0.0
    if policy is None or not policy.work_hours_only:
        return (end - start).total_seconds() / 60

    cal = _calendar(db, tenant_id, policy)
    if cal is None:
        return (end - start).total_seconds() / 60  # 无日历配置 → 自然分钟兜底，绝不静默阻塞

    tz = ZoneInfo(cal.timezone)
    work_start: time = cal.work_start
    work_end: time = cal.work_end
    workdays = set(int(x) for x in (cal.workdays or []))
    off_days, make_up_days = _holiday_set(db, tenant_id, cal.id)

    total = 0.0
    cursor = start.astimezone(tz).date()
    last = end.astimezone(tz).date()
    while cursor <= last:
        # isoweekday: 周一=1..周日=7，与 workdays 语义一致
        is_workday = cursor.isoweekday() in workdays or cursor in make_up_days
        if cursor in off_days:
            is_workday = False
        if is_workday and cursor not in off_days:
            day_start = datetime.combine(cursor, work_start, tzinfo=tz)
            day_end = datetime.combine(cursor, work_end, tzinfo=tz)
            lo = max(start.astimezone(tz), day_start)
            hi = min(end.astimezone(tz), day_end)
            if hi > lo:
                total += (hi - lo).total_seconds() / 60
        cursor += timedelta(days=1)
    return round(total, 1)


def suspended_minutes(
    db: Session,
    *,
    tenant_id: int,
    ticket_id: int,
    start: datetime,
    end: datetime,
    policy: SlaPolicy | None = None,
) -> float:
    """从 audit_events 推导 awaiting（挂起）的暂停时长（工作分钟）。

    成对读取 ticket.transition 的 to='awaiting'（进入）与其后的 from='awaiting'（恢复）。
    未恢复的挂起按 end 截断（仍在挂起中不应计入超时）。
    """
    start, end = _aware(start), _aware(end)
    if end <= start:
        return 0.0
    evs = db.execute(
        select(AuditEvent)
        .where(
            AuditEvent.tenant_id == tenant_id,
            AuditEvent.ticket_id == ticket_id,
            AuditEvent.action == "ticket.transition",
            AuditEvent.occurred_at >= start - timedelta(days=365),
            AuditEvent.occurred_at <= end,
        )
        .order_by(AuditEvent.occurred_at.asc(), AuditEvent.id.asc())
    ).scalars().all()

    spans: list[tuple[datetime, datetime]] = []
    pending_start: datetime | None = None
    for ev in evs:
        d = dict(ev.detail or {})
        to, frm = d.get("to"), d.get("from")
        at = _aware(ev.occurred_at)
        assert at is not None
        if to == "awaiting" and pending_start is None:
            pending_start = at
        elif frm == "awaiting" and pending_start is not None:
            spans.append((pending_start, min(at, end)))
            pending_start = None
    if pending_start is not None:
        spans.append((pending_start, end))

    total = 0.0
    for s, e in spans:
        s = max(s, start)
        if e > s:
            total += business_minutes_between(
                db, tenant_id=tenant_id, start=s, end=e, policy=policy
            )
    return round(total, 1)


def effective_elapsed(
    db: Session,
    *,
    tenant_id: int,
    ticket: Ticket,
    policy: SlaPolicy | None,
    now: datetime,
) -> float:
    """从建单到 now 的有效工作分钟（扣除挂起）。"""
    start = _aware(ticket.created_at)
    assert start is not None
    elapsed = business_minutes_between(
        db, tenant_id=tenant_id, start=start, end=now, policy=policy
    )
    pause = suspended_minutes(
        db, tenant_id=tenant_id, ticket_id=int(ticket.id),
        start=start, end=now, policy=policy,
    )
    return round(max(0.0, elapsed - pause), 1)


def _resolve_policy(db: Session, tenant_id: int, ticket: Ticket) -> SlaPolicy | None:
    """优先用工单绑定 policy；否则按 priority + ticket_type('*' 兜底) 匹配 active 策略。"""
    if ticket.sla_policy_id:
        p = db.execute(
            select(SlaPolicy).where(
                SlaPolicy.tenant_id == tenant_id, SlaPolicy.id == ticket.sla_policy_id
            )
        ).scalar_one_or_none()
        if p:
            return p
    candidates = db.execute(
        select(SlaPolicy).where(
            SlaPolicy.tenant_id == tenant_id,
            SlaPolicy.active.is_(True),
            SlaPolicy.priority == ticket.priority,
        )
    ).scalars().all()
    for p in candidates:
        if p.ticket_type == ticket.ticket_type:
            return p
    for p in candidates:
        if p.ticket_type == "*":
            return p
    return None


def _role_recipients(db: Session, tenant_id: int, role_codes: list[str]) -> list[int]:
    if not role_codes:
        return []
    rows = db.execute(
        select(UserRole.user_id)
        .join(Role, Role.id == UserRole.role_id)
        .where(
            UserRole.tenant_id == tenant_id,
            UserRole.revoked_at.is_(None),
            Role.code.in_(role_codes),
            (Role.tenant_id.is_(None)) | (Role.tenant_id == tenant_id),  # V3：角色租户隔离
        )
        .distinct()
    ).scalars().all()
    return [int(x) for x in rows]


def _already_escalated(db: Session, tenant_id: int, ticket_id: int, level: int) -> bool:
    evs = db.execute(
        select(AuditEvent.detail).where(
            AuditEvent.tenant_id == tenant_id,
            AuditEvent.ticket_id == ticket_id,
            AuditEvent.action == "sla.escalated",
        )
    ).scalars().all()
    for d in evs:
        if d and int(d.get("level", -1)) == level:
            return True
    return False


def _escalation_rows(db: Session, tenant_id: int, policy_id: int) -> list[SlaEscalation]:
    return db.execute(
        select(SlaEscalation)
        .where(SlaEscalation.tenant_id == tenant_id, SlaEscalation.policy_id == policy_id)
        .order_by(SlaEscalation.level.asc())
    ).scalars().all()


def scan_tenant(
    db: Session,
    *,
    tenant_id: int,
    now: datetime | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """扫描单租户超时工单并执行逐级升级（幂等）。

    返回 {"scanned": n, "escalated": n, "skipped": n, "events": [...]}。
    """
    now = _aware(now) or datetime.now(timezone.utc)
    tickets = db.execute(
        select(Ticket).where(
            Ticket.tenant_id == tenant_id,
            Ticket.status.notin_(TERMINAL_STATUSES),
        )
    ).scalars().all()

    result: dict[str, Any] = {"tenant_id": tenant_id, "scanned": len(tickets), "escalated": 0, "skipped": 0, "events": []}

    for t in tickets:
        policy = _resolve_policy(db, tenant_id, t)
        if policy is None:
            result["skipped"] += 1
            continue

        elapsed = effective_elapsed(db, tenant_id=tenant_id, ticket=t, policy=policy, now=now)
        # 首响未达成时按响应时限，已响应则按解决时限；取已超时的工作分钟
        has_response = t.first_response_at is not None
        limit = policy.resolve_minutes if has_response else policy.response_minutes
        overdue_minutes = max(0.0, elapsed - limit)
        if overdue_minutes <= 0:
            continue

        for esc in _escalation_rows(db, tenant_id, int(policy.id)):
            if overdue_minutes < float(esc.trigger_minutes):
                continue
            if _already_escalated(db, tenant_id, int(t.id), int(esc.level)):
                result["skipped"] += 1
                continue

            roles = list(esc.notify_roles or [])
            recipients = _role_recipients(db, tenant_id, roles)
            impact = (
                {
                    "impact_scope": t.impact_scope,
                    "priority": str(t.priority),
                    "overdue_minutes": round(overdue_minutes, 1),
                    "status": t.status,
                }
                if esc.attach_impact
                else {}
            )
            title = f"SLA {'首次响应' if not has_response else '解决'}超时 L{esc.level}：{t.ticket_no}"
            content = (
                f"工单 {t.ticket_no} 已超时 {round(overdue_minutes, 1)} 工作分钟"
                f"（策略 {policy.code} / 阈值 {limit} 分钟）"
            )
            if impact:
                content += f"｜影响评估：{impact}"

            if not dry_run:
                # V3：默认走通用通知规则表（「什么问题通知谁」数据驱动）。
                # 关闭 notify_use_rules 时回退 V2 直发，保持评测基线不变。
                if settings.notify_use_rules:
                    evt_ctx = {
                        "ticket_no": t.ticket_no,
                        "level": int(esc.level),
                        "priority": str(t.priority),
                        "ticket_type": str(t.ticket_type),
                        "policy_code": policy.code,
                        "overdue_minutes": round(overdue_minutes, 1),
                        "limit_minutes": limit,
                    }
                    dispatched = dispatch_event(
                        db,
                        tenant_id=tenant_id,
                        event_type="sla.escalated",
                        context=evt_ctx,
                        ticket_id=int(t.id),
                        commit=False,  # 与下方 sla.escalated 审计同事务，统一 commit
                    )
                    if dispatched["matched"]:
                        # 收件人取规则解析结果，供返回体与审计展示（真实投递以 notification_rules 为准）
                        recipients = dispatched["recipients"]
                    else:
                        # 兜底：规则表无匹配（如规则被误删）→ 回退 V2 直发，绝不静默丢通知
                        for rid in recipients:
                            db.add(Notification(
                                tenant_id=tenant_id,
                                ticket_id=int(t.id),
                                recipient_id=rid,
                                channel="in_app",
                                title=title,
                                content=content,
                                status="pending",
                            ))
                else:
                    for rid in recipients:
                        db.add(Notification(
                            tenant_id=tenant_id,
                            ticket_id=int(t.id),
                            recipient_id=rid,
                            channel="in_app",
                            title=title,
                            content=content,
                            status="pending",
                        ))
                write_audit(
                    db,
                    tenant_id=tenant_id,
                    action="sla.escalated",
                    actor_type="system",
                    actor_id=None,
                    ticket_id=int(t.id),
                    thread_id=t.ticket_no,
                    detail={
                        "level": int(esc.level),
                        "policy_code": policy.code,
                        "limit_minutes": limit,
                        "overdue_minutes": round(overdue_minutes, 1),
                        "notify_roles": roles,
                        "recipients": recipients,
                        "attach_impact": bool(esc.attach_impact),
                        "impact": impact,
                        "action": esc.action,
                        "dry_run": False,
                        "via_rules": bool(settings.notify_use_rules),
                    },
                )
                db.commit()
            result["escalated"] += 1
            result["events"].append({
                "ticket_no": t.ticket_no,
                "level": int(esc.level),
                "overdue_minutes": round(overdue_minutes, 1),
                "recipients": recipients,
                "dry_run": dry_run,
            })
    return result
