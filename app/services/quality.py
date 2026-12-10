"""质检智能体复核。

设计纪律：
- 双通道：规则版（默认，零 token）做确定性字段校验；LLM 版（QC_USE_LLM=true）做根因—方案
  一致性/证据支撑/闭环完整性语义判定，失败降级规则版并标 degraded=true。
- AI 建议写 qc_inspections，inspector_id=NULL 表示 AI；人工复检写独立记录（inspector_id 非空），
  两者分离；conclusion 存结构化 JSON 字符串。
- 质检 pass 不自动关单（QC_AUTO_CLOSE=false），人工复检确认后走状态机；rework 带失败项回灌。
- 同工单同结论不重复写（幂等：查最近一条 AI 质检的 conclusion 指纹）。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import QcInspection, Ticket
from app.services.llm import llm_json

VALID_RESULTS = {"pass", "rework", "scrap"}


def _rule_check(t: Ticket) -> dict[str, Any]:
    """规则版：确定性字段与闭环完整性校验。"""
    issues: list[str] = []
    root = (t.root_cause or "").strip()
    solution = (t.solution or "").strip()
    if not root:
        issues.append("missing_root_cause: 根本原因未填写")
    if not solution:
        issues.append("missing_solution: 处理方案未填写")
    if root and len(root) < 5:
        issues.append("thin_root_cause: 根因描述过短（<5字），可疑敷衍")
    if solution and len(solution) < 8:
        issues.append("thin_solution: 方案描述过短（<8字）")
    if t.work_hours is not None and float(t.work_hours) < 0:
        issues.append("invalid_work_hours: 工时为负")
    if t.downtime_minutes is not None and t.downtime_minutes < 0:
        issues.append("invalid_downtime: 停机时长为负")

    evidence = t.ai_evidence or []
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except Exception:
            evidence = []
    has_evidence = bool(evidence) if isinstance(evidence, list) else False

    result = "pass" if not issues else "rework"
    return {
        "result": result,
        "issues": issues,
        "has_evidence": has_evidence,
        "summary": "规则校验通过" if not issues else f"规则校验发现 {len(issues)} 项问题",
        "source": "rule",
        "degraded": False,
    }


SYSTEM_PROMPT = """你是制造业工单质检助手。只输出 JSON object，不要解释文字。
输入是一张已完成工单的根因、处理方案、停机时长、工时与 AI 证据引用条数。
请判定：result（pass/rework/scrap 之一）、issues（问题字符串数组，pass 时为空）、
summary（一句话结论，不超过 60 字）、confidence（0-1 自评）。
判定标准：
- 根因是否具体（有部件/机理，非"已修好"之类空话）；
- 方案是否与根因匹配、可操作（步骤/更换件/验证方式）；
- 停机时长、工时是否合理；
- 无依据或自相矛盾 → rework；明显错误方案（可能损坏设备/人身风险）→ scrap。
禁止输出 result 之外的值。"""


def _llm_check(t: Ticket) -> tuple[dict[str, Any], dict[str, Any]]:
    evidence = t.ai_evidence or []
    payload = {
        "ticket_no": t.ticket_no,
        "root_cause": t.root_cause,
        "solution": t.solution,
        "downtime_minutes": t.downtime_minutes,
        "work_hours": float(t.work_hours) if t.work_hours is not None else None,
        "ai_evidence_count": len(evidence) if isinstance(evidence, list) else 0,
        "priority": str(t.priority),
    }
    parsed, meta = llm_json([
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ])
    if parsed is None or parsed.get("result") not in VALID_RESULTS:
        fallback = _rule_check(t)
        fallback["degraded"] = True
        fallback["degraded_reason"] = meta.get("error", "LLM 输出非法")
        return fallback, meta
    return {
        "result": parsed["result"],
        "issues": [str(x) for x in parsed.get("issues", [])],
        "summary": str(parsed.get("summary", "")),
        "confidence": parsed.get("confidence"),
        "has_evidence": payload["ai_evidence_count"] > 0,
        "source": "llm",
        "degraded": False,
    }, meta


def _fingerprint(t: Ticket, verdict: dict[str, Any]) -> str:
    import hashlib
    raw = f"{t.id}|{t.root_cause}|{t.solution}|{verdict['result']}|{verdict['source']}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def review_ticket(
    db: Session,
    *,
    tenant_id: int,
    ticket_no: str,
    force: bool = False,
) -> dict[str, Any]:
    """对一张工单执行质检复核并落库。force=true 忽略幂等指纹强制重检。"""
    t = db.execute(
        select(Ticket).where(Ticket.tenant_id == tenant_id, Ticket.ticket_no == ticket_no)
    ).scalar_one_or_none()
    if not t:
        raise ValueError(f"工单不存在: {ticket_no}")

    rule = _rule_check(t)  # 规则版始终跑，作为结构性兜底
    if settings.qc_use_llm:
        verdict, meta = _llm_check(t)
        # 结构性问题（缺字段）始终保留，不被 LLM 的 pass 覆盖
        merged = list(dict.fromkeys(rule["issues"] + verdict["issues"]))
        verdict["issues"] = merged
        if rule["issues"] and verdict["result"] == "pass":
            verdict["result"] = "rework"
            verdict["summary"] = "结构性问题未修复，LLM pass 判定不生效"
    else:
        verdict, meta = rule, {"model": "-", "attempts": 0, "degraded": False}

    fp = _fingerprint(t, verdict)
    recent = db.execute(
        select(QcInspection)
        .where(
            QcInspection.tenant_id == tenant_id,
            QcInspection.ticket_id == int(t.id),
            QcInspection.inspector_id.is_(None),
        )
        .order_by(QcInspection.id.desc())
    ).scalars().first()
    if recent and not force:
        try:
            old = json.loads(recent.conclusion or "{}")
        except Exception:
            old = {}
        if old.get("fingerprint") == fp:
            return {
                "ticket_no": ticket_no,
                "result": old.get("result", verdict["result"]),
                "issues": old.get("issues", verdict["issues"]),
                "summary": old.get("summary", verdict["summary"]),
                "source": old.get("source", verdict["source"]),
                "degraded": bool(old.get("degraded", verdict["degraded"])),
                "inspection_id": int(recent.id),
                "idempotent": True,
                "llm_meta": meta,
                "auto_closed": False,
            }

    conclusion = json.dumps({
        "fingerprint": fp,
        "result": verdict["result"],
        "issues": verdict["issues"],
        "summary": verdict["summary"],
        "source": verdict["source"],
        "degraded": verdict["degraded"],
        "degraded_reason": verdict.get("degraded_reason", ""),
        "confidence": verdict.get("confidence"),
        "has_evidence": verdict["has_evidence"],
    }, ensure_ascii=False)

    # defect_category 是 VARCHAR(64)，LLM issues 可能很长；这里只放短标签，
    # 完整问题列表在 conclusion JSON 里，避免 StringDataRightTruncation。
    defect_label = ",".join(i.split(":")[0] for i in verdict["issues"])
    if len(defect_label) > 64:
        defect_label = defect_label[:61] + "..."

    insp = QcInspection(
        tenant_id=tenant_id,
        ticket_id=int(t.id),
        inspector_id=None,  # AI 建议；人工复检另写 inspector_id 非空记录
        result=verdict["result"],
        defect_category=defect_label or None,
        conclusion=conclusion,
    )
    db.add(insp)
    db.flush()

    auto_closed = False
    if settings.qc_auto_close and verdict["result"] == "pass" and t.status == "completed":
        # QC_AUTO_CLOSE=true 时，字段齐全才走关闭；默认 false 保持人工闸门
        if (t.root_cause or "").strip() and (t.solution or "").strip():
            t.status = "closed"
            t.closed_at = datetime.now(timezone.utc)
            auto_closed = True

    db.commit()

    # 质检不通过（需返工）是典型「该通知谁」事件：通知当前责任人返工
    if verdict["result"] != "pass":
        try:
            from app.services.notification import dispatch_event

            dispatch_event(
                db,
                tenant_id=tenant_id,
                event_type="qc.rework",
                context={
                    "ticket_no": t.ticket_no,
                    "status": t.status,
                    "result": verdict["result"],
                    "iss_sum": "; ".join(verdict["issues"])[:300],
                    "assignee_id": t.assignee_id,
                    "creator_id": t.creator_id,
                    "tenant_id": tenant_id,
                },
                ticket_id=int(t.id),
                commit=False,
            )
            db.commit()
        except Exception:
            db.rollback()

    return {
        "ticket_no": ticket_no,
        "result": verdict["result"],
        "issues": verdict["issues"],
        "summary": verdict["summary"],
        "source": verdict["source"],
        "degraded": verdict["degraded"],
        "inspection_id": int(insp.id),
        "idempotent": False,
        "llm_meta": meta,
        "auto_closed": auto_closed,
    }
