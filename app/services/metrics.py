"""灰度指标：只出数据，界面留前端阶段。

- summary()：可控智能化已有基础指标（保留兼容）。
- dashboard()：数据看板指标（需求报告 9.2 验收口径），全部按工单 ID 去重、tenant 隔离。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import text as sqltext
from sqlalchemy.orm import Session


def summary(db: Session, *, tenant_id: int) -> dict[str, Any]:
    def one(sql: str, params: dict[str, Any] | None = None) -> int:
        return int(db.execute(sqltext(sql), params or {"tid": tenant_id}).scalar() or 0)

    total = one("SELECT count(*) FROM tickets WHERE tenant_id=:tid", {"tid": tenant_id})
    pending = one("SELECT count(*) FROM tickets WHERE tenant_id=:tid AND ai_review_status='pending'", {"tid": tenant_id})
    reviewed = one("SELECT count(*) FROM tickets WHERE tenant_id=:tid AND ai_review_status='approved'", {"tid": tenant_id})
    tool_rows = db.execute(
        sqltext("""
            SELECT status, count(*) AS n FROM tool_executions
            WHERE tenant_id=:tid GROUP BY status
        """),
        {"tid": tenant_id},
    ).mappings().all()
    tools = {str(r["status"]): int(r["n"]) for r in tool_rows}
    feedback_rows = db.execute(
        sqltext("""
            SELECT kind, absorbed, count(*) AS n FROM feedback_corrections
            WHERE tenant_id=:tid GROUP BY kind, absorbed
        """),
        {"tid": tenant_id},
    ).mappings().all()
    feedback = {
        f"{r['kind']}_{'absorbed' if r['absorbed'] else 'pending'}": int(r["n"])
        for r in feedback_rows
    }
    decisions = db.execute(
        sqltext("""
            SELECT detail->>'decision' AS decision, count(*) AS n
            FROM audit_events
            WHERE tenant_id=:tid AND action='agent.human_decision'
            GROUP BY detail->>'decision'
        """),
        {"tid": tenant_id},
    ).mappings().all()
    human = {str(r["decision"]): int(r["n"]) for r in decisions}
    degraded = one("SELECT count(*) FROM audit_events WHERE tenant_id=:tid AND degraded=true", {"tid": tenant_id})
    auto_rate = round(reviewed / total, 4) if total else 0.0
    return {
        "tenant_id": tenant_id,
        "tickets": total,
        "ai_pending": pending,
        "ai_approved": reviewed,
        "automation_rate": auto_rate,
        "tool_executions": tools,
        "human_decisions": human,
        "feedback": feedback,
        "degraded_events": degraded,
    }


def _rate(num: int, den: int) -> float:
    return round(num / den, 4) if den else 0.0


def dashboard(db: Session, *, tenant_id: int) -> dict[str, Any]:
    """数据看板指标：需求报告 9.2 验收口径，按工单去重。"""
    p = {"tid": tenant_id}

    def scalar(sql: str) -> int:
        return int(db.execute(sqltext(sql), p).scalar() or 0)

    total = scalar("SELECT count(*) FROM tickets WHERE tenant_id=:tid")
    closed = scalar("SELECT count(*) FROM tickets WHERE tenant_id=:tid AND status='closed'")
    with_response = scalar(
        "SELECT count(*) FROM tickets WHERE tenant_id=:tid AND first_response_at IS NOT NULL"
    )
    # 首响达标：first_response_at <= created_at + response_minutes（自然分钟近似；
    # 精确工作分钟计算在 sla.py，看板口径按 DDL 时间戳做一阶近似，标注 approximate）
    on_time_response = scalar("""
        SELECT count(*) FROM tickets t
        JOIN sla_policies s ON s.tenant_id=t.tenant_id AND s.priority=t.priority AND s.active=true
        WHERE t.tenant_id=:tid AND t.first_response_at IS NOT NULL
          AND t.first_response_at <= t.created_at + (s.response_minutes || ' minutes')::interval
    """)
    overdue_resolve = scalar("""
        SELECT count(*) FROM tickets t
        WHERE t.tenant_id=:tid
          AND t.status NOT IN ('completed','pending_review','closed')
          AND t.sla_deadline IS NOT NULL AND t.sla_deadline < now()
    """)
    human_tickets = scalar("""
        SELECT count(DISTINCT ticket_id) FROM audit_events
        WHERE tenant_id=:tid AND action='agent.human_decision' AND ticket_id IS NOT NULL
    """)
    closed_clean = scalar("""
        SELECT count(*) FROM tickets t
        WHERE t.tenant_id=:tid AND t.status='closed'
          AND NOT EXISTS (
            SELECT 1 FROM qc_inspections q
            WHERE q.tenant_id=t.tenant_id AND q.ticket_id=t.id AND q.result='rework'
          )
    """)
    qc_rows = db.execute(
        sqltext("""
            SELECT result, count(DISTINCT ticket_id) AS n FROM qc_inspections
            WHERE tenant_id=:tid AND inspector_id IS NULL
            GROUP BY result
        """), p,
    ).mappings().all()
    qc = {str(r["result"]): int(r["n"]) for r in qc_rows}
    qc_total = sum(qc.values())
    # SLA 升级分布按「当前仍超时且已升级过的工单」实时推导，而非历史审计计数。
    # 好处：评测痕迹、已恢复工单不会让历史数字虚高；口径 = 当前实际处于超时升级状态。
    sla_rows = db.execute(
        sqltext("""
            SELECT a.detail->>'level' AS level, count(DISTINCT a.ticket_id) AS n
            FROM audit_events a
            JOIN tickets t ON t.id=a.ticket_id AND t.tenant_id=a.tenant_id
            WHERE a.tenant_id=:tid AND a.action='sla.escalated'
              AND t.status NOT IN ('completed','pending_review','closed')
              AND t.sla_deadline IS NOT NULL AND t.sla_deadline < now()
            GROUP BY a.detail->>'level'
        """), p,
    ).mappings().all()
    sla_dist = {str(r["level"]): int(r["n"]) for r in sla_rows}
    sla_hist_total = scalar("SELECT count(*) FROM audit_events WHERE tenant_id=:tid AND action='sla.escalated'")
    tool_rows = db.execute(
        sqltext("""
            SELECT status, count(*) AS n FROM tool_executions
            WHERE tenant_id=:tid GROUP BY status
        """), p,
    ).mappings().all()
    tools = {str(r["status"]): int(r["n"]) for r in tool_rows}
    replay = int(tools.get("skipped", 0))
    tool_total = sum(tools.values())
    token_row = db.execute(
        sqltext("""
            SELECT count(DISTINCT ticket_id) AS tickets,
                   coalesce(sum(input_tokens+output_tokens),0) AS tokens
            FROM llm_calls WHERE tenant_id=:tid
        """), p,
    ).mappings().first()
    llm_tickets = int(token_row["tickets"] or 0) if token_row else 0
    llm_tokens = int(token_row["tokens"] or 0) if token_row else 0
    degraded = scalar("SELECT count(*) FROM audit_events WHERE tenant_id=:tid AND degraded=true")

    # MTTR：已关闭工单的平均修复时长（闭单时间 - 建单时间），自然时长近似
    mttr_row = db.execute(
        sqltext("""
            SELECT count(*) AS n,
                   avg(EXTRACT(EPOCH FROM (coalesce(closed_at, updated_at) - created_at)) / 3600.0) AS hours
            FROM tickets
            WHERE tenant_id=:tid AND status='closed'
        """), p,
    ).mappings().first()
    mttr_n = int(mttr_row["n"] or 0)
    mttr_h = float(mttr_row["hours"] or 0)
    mttr_block = {
        "closed_samples": mttr_n,
        "mttr_hours": round(mttr_h, 2),
        "basis": "已关闭工单 平均(闭单时间-建单时间)，自然时长近似；挂起时段未扣除",
    }

    return {
        "tenant_id": tenant_id,
        "total_tickets": total,
        "closed_tickets": closed,
        "response_metrics": {
            "with_response": with_response,
            "on_time": on_time_response,
            "on_time_rate": _rate(on_time_response, with_response),
            "rate_basis": "approximate: 自然分钟近似，精确工作分钟见 sla.py",
            "target": 0.95,
        },
        "sla": {
            "overdue_open": overdue_resolve,
            "overdue_rate": _rate(overdue_resolve, max(0, total - closed)),
            "escalation_by_level": sla_dist,
            "escalation_audit_total": sla_hist_total,
            "note": "按当前超时工单实时推导；audit_total 为历史累计（含评测痕迹，不可删）",
        },
        "automation": {
            "human_takeover_tickets": human_tickets,
            "human_takeover_rate": _rate(human_tickets, total),
            "target_range": [0.10, 0.30],
        },
        "end_to_end": {
            "closed_clean": closed_clean,
            "success_rate": _rate(closed_clean, total),
            "target": 0.90,
        },
        "duration": mttr_block,
        "quality": {
            "inspections": qc_total,
            "by_result": qc,
            "pass_rate": _rate(qc.get("pass", 0), qc_total),
        },
        "tool_executions": {
            "by_status": tools,
            "success_rate": _rate(tools.get("succeeded", 0), tool_total),
            "idempotent_replay_rate": _rate(replay, tool_total),
        },
        "cost": {
            "llm_tickets": llm_tickets,
            "total_tokens": llm_tokens,
            "tokens_per_ticket": round(llm_tokens / llm_tickets, 1) if llm_tickets else 0.0,
        },
        "degraded_events": degraded,
    }
