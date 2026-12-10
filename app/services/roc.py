"""可控智能化灰度 ROC 标定：用纠错池真实人工反馈校准置信度分档阈值。

不直接改 .env：只产出建议值与报告，由人确认后再固参。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import text as sqltext
from sqlalchemy.orm import Session

from app.config import settings


def _auc(labels: list[int], scores: list[float]) -> float:
    pos = sum(labels)
    neg = len(labels) - pos
    if not pos or not neg:
        return 0.0
    order = sorted(range(len(scores)), key=lambda i: scores[i])
    ranks = [0.0] * len(scores)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and scores[order[j + 1]] == scores[order[i]]:
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    rank_sum = sum(r for r, y in zip(ranks, labels) if y == 1)
    return (rank_sum - pos * (pos + 1) / 2) / (pos * neg)


def calibrate(db: Session, *, tenant_id: int, min_samples: int | None = None) -> dict[str, Any]:
    min_samples = min_samples if min_samples is not None else settings.roc_calibration_min_samples
    rows = db.execute(
        sqltext("""
            SELECT f.id AS feedback_id, f.target, f.kind, f.corrected_value,
                   t.ticket_no, t.ai_category, t.ai_confidence, t.fault_phenomenon
            FROM feedback_corrections f
            JOIN tickets t ON t.id = f.ticket_id AND t.tenant_id = f.tenant_id
            WHERE f.tenant_id = :tid AND f.target = 'category' AND t.ai_confidence IS NOT NULL
            ORDER BY f.id
        """),
        {"tid": tenant_id},
    ).mappings().all()
    samples = [
        {
            "feedback_id": int(r["feedback_id"]),
            "ticket_no": r["ticket_no"],
            "label": 1 if r["kind"] == "correct" else 0,
            "score": float(r["ai_confidence"]),
            "ai_category": r["ai_category"],
            "corrected_value": r["corrected_value"],
        }
        for r in rows
    ]
    n = len(samples)
    if n < min_samples:
        return {
            "status": "insufficient",
            "tenant_id": tenant_id,
            "samples": n,
            "min_samples": min_samples,
            "message": f"真实反馈仅 {n} 条，少于最小标定样本数 {min_samples}；继续灰度积累",
        }

    labels = [s["label"] for s in samples]
    scores = [s["score"] for s in samples]
    pos, neg = sum(labels), n - sum(labels)
    sweep = []
    for step in range(20, 96):
        th = step / 100
        tp = sum(1 for y, x in zip(labels, scores) if y == 1 and x >= th)
        fp = sum(1 for y, x in zip(labels, scores) if y == 0 and x >= th)
        fn = pos - tp
        tn = neg - fp
        tpr = tp / pos if pos else 0.0
        fpr = fp / neg if neg else 0.0
        precision = tp / (tp + fp) if tp + fp else 0.0
        sweep.append({
            "threshold": round(th, 2),
            "tpr": round(tpr, 4),
            "fpr": round(fpr, 4),
            "precision": round(precision, 4),
            "youden_j": round(tpr - fpr, 4),
        })
    best = max(sweep, key=lambda r: r["youden_j"])
    auto_th = min(0.99, round(best["threshold"] + 0.10, 2))
    return {
        "status": "ok",
        "tenant_id": tenant_id,
        "samples": n,
        "positive": pos,
        "negative": neg,
        "auc": round(_auc(labels, scores), 4),
        "best_youden_threshold": best["threshold"],
        "suggested_auto_min": auto_th,
        "suggested_cross_check_min": best["threshold"],
        "suggested_human_gate_below": best["threshold"],
        "current_env_thresholds": {"auto": 0.85, "cross_check": 0.60},
        "note": "Suggestions only; .env 未改动，需人工确认后固参。",
        "sweep": sweep,
    }
