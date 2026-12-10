"""B3 分类器：LLM 结构化分类 + 槽位抽取，失败降级规则版。

与 app/graph/nodes.py:classify_text（规则版）并存：
- 线上用 LLM 版；影子评测逐条 diff 两版；
- LLM 不可用/输出非法 → 降级规则版并标 degraded=true，不阻断流程。

方案 A：分类阶段硬抽取「高危词 / 金额」并传给 confidence.tier()，
让「停机、人身安全、资金动作、金额>2000」无条件转人工，不受置信度高低影响。
抽取走规则（与闸门兜底方案 B 同源），不信任 LLM 自报；LLM 输出的
amount/critical 只作影子对照写进结果，避免模型幻觉把普通单误判成高危。
"""
from __future__ import annotations

from typing import Any

from app.services.confidence import (
    VALID_CATEGORIES,
    extract_risk_signals,
    risk_reason,
    score,
    tier,
)
from app.services.llm import llm_json
from app.graph.nodes import classify_text

SYSTEM_PROMPT = """你是制造业工单分类助手。只输出 JSON object，不要解释文字。
从工单文本抽取：category（equipment/quality/finance/safety/general 之一）、
priority（P1/P2/P3/P4）、slots（equipment设备/model型号/symptom故障现象，未知填空字符串）、
amount（文中提到的金额，换算成「元」的数字，没有填 0）、
critical（是否涉及停机/停产/人身伤害/消防/危化品/资金动作，布尔）、
self_score（0-1，你对分类把握的自评，仅作审计）、reason（一句话理由）。
受控词表：设备/故障/维修/停机/异响/漏油/轴承/刀具/机床→equipment；
质量/缺陷/检验/不合格/返工→quality；价格/费用/退款/账单→finance；
人身安全/工伤/消防/危化品/化学品泄漏/安全隐患→safety；其余→general。
边界规则（重要）：设备自身的"漏油/异响/飞出/卡死"是设备故障，归 equipment 不归 safety；
只有涉及人身伤害、消防、危化品、合规隐患才归 safety。办公/餐饮/行政类归 general。
停机或人身安全类优先 P1。禁止输出词表外的 category。
amount/critical 如实填写即可，系统还会用规则硬抽取再校验一次风险。"""

USER_TEMPLATE = "工单文本：\n{text}"


def classify_llm(text: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """返回 (结果, 元信息)。

    结果: category/priority/confidence/confidence_detail/decision/amount/critical/
          risk_hits/risk_reason/slots/source/degraded
    元信息: LLM 调用 meta + 降级原因
    """
    parsed, meta = llm_json([
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": USER_TEMPLATE.format(text=text[:2000])},
    ])

    # 风险信号一律用规则硬抽取：LLM 降级、幻觉或输出非法时仍然生效（方案 A）。
    # 与闸门兜底（方案 B）共用 confidence.extract_risk_signals，保证两处口径一致。
    risk = extract_risk_signals(text)

    if parsed is None:
        return _fallback(text, meta.get("error", "LLM 不可用"), risk=risk), meta

    category = str(parsed.get("category", "general")).lower()
    if category not in VALID_CATEGORIES:
        category = "general"
    priority = str(parsed.get("priority", "P4")).upper()
    if priority not in {"P1", "P2", "P3", "P4"}:
        priority = "P2"
    slots = parsed.get("slots") or {}
    if not isinstance(slots, dict):
        slots = {}

    # 规则版命中数作为独立信号（不信任 LLM 自评作为置信度）
    _rc, _rp, _rconf, _rsig = classify_text(text)
    rule_hits = max(0, round((_rsig.get("rule_hit", 0.5) - 0.5) / 0.15))

    try:
        self_score = max(0.0, min(1.0, float(parsed.get("self_score", 0.5))))
    except (TypeError, ValueError):
        self_score = 0.5

    # LLM 自报的风险只做影子对照，不参与分档：避免模型把"异响"之类误报成高危
    try:
        llm_amount = max(0.0, float(parsed.get("amount", 0) or 0))
    except (TypeError, ValueError):
        llm_amount = 0.0
    llm_critical = bool(parsed.get("critical", False))

    conf, signals = score(
        category=category,
        llm_self_score=self_score,
        slots=slots,
        rule_hits=rule_hits,
    )
    result = {
        "category": category,
        "priority": priority,
        "confidence": conf,
        "confidence_detail": signals,
        # 关键：把硬抽取的高危信号传给 tier()，让"停机/大额"不再被高置信度放行
        "decision": tier(conf, amount=risk["amount"], critical=risk["critical"]),
        "amount": risk["amount"],
        "critical": risk["critical"],
        "risk_hits": risk["hits"],
        "risk_reason": risk_reason(risk) if risk["hits"] else "",
        "slots": {k: str(v or "") for k, v in slots.items()},
        "self_score": self_score,
        "reason": str(parsed.get("reason", ""))[:200],
        "source": "llm",
        "degraded": False,
        "llm_risk": {"amount": llm_amount, "critical": llm_critical},
    }
    meta["llm_self_score"] = self_score
    meta["risk_hits"] = risk["hits"]
    return result, meta


def _fallback(text: str, reason: str, risk: dict[str, Any] | None = None) -> dict[str, Any]:
    """规则版兜底：复用现网 classify_text，保持分档口径一致（含高危硬抽取）。"""
    risk = risk or extract_risk_signals(text)
    category, priority, conf, signals = classify_text(text)
    return {
        "category": category,
        "priority": priority,
        "confidence": conf,
        "confidence_detail": signals,
        "decision": tier(conf, amount=risk["amount"], critical=risk["critical"]),
        "amount": risk["amount"],
        "critical": risk["critical"],
        "risk_hits": risk["hits"],
        "risk_reason": risk_reason(risk) if risk["hits"] else "",
        "slots": {},
        "self_score": None,
        "reason": f"规则版降级：{reason}",
        "source": "rule_fallback",
        "degraded": True,
        "llm_risk": None,
    }
