"""B3 置信度：四信号加权业务分 + 分档决策。

报告 5.1：这不是模型 softmax 概率，而是多信号加权得到的综合分，
用于分档自动化、闸门触发与评测归因。阈值须影子模式标定，不拍脑袋。
"""
from __future__ import annotations

import re
from typing import Any

# 权重与 app/graph/nodes.py:WEIGHTS 保持一致（单一事实源在此，nodes 引用）
WEIGHTS: dict[str, float] = {
    "intent_match": 0.4,
    "slot_complete": 0.2,
    "rule_hit": 0.2,
    "history_consistency": 0.2,
}

# 分档阈值（需求报告表 13 样例值，影子期可调；不写死在图节点里）
HIGH_CONFIDENCE = 0.85   # ≥ 且低风险 → 自动
MEDIUM_CONFIDENCE = 0.60  # ≥ 且 <0.85 → 交叉复判；< → 强制人工
HIGH_RISK_AMOUNT = 300.0   # 高风险金额线：即使高置信也交叉复判
CRITICAL_AMOUNT = 2000.0   # 极高风险：强制人工 + 双人复核

VALID_CATEGORIES = {"equipment", "quality", "finance", "safety", "general"}
SLOT_KEYS = ("equipment", "model", "symptom")


def score(
    *,
    category: str,
    llm_self_score: float | None = None,
    slots: dict[str, Any] | None = None,
    rule_hits: int = 0,
    history_agreement: float | None = None,
) -> tuple[float, dict[str, float]]:
    """计算四信号加权置信度。

    - intent_match: 类别在受控词表=1.0 否则 0.3；LLM 自评只入审计不入分，
      避免把模型自我感觉当好证据（报告 5.1 明确反对拿 softmax 当置信度）。
    - slot_complete: 已填槽位 / 应填槽位。
    - rule_hit: 复用规则版命中数，min(0.95, 0.5+0.15*hits)。
    - history_consistency: 相似历史工单标签一致率；无历史取 0.7 中性。
    """
    slots = slots or {}
    signals = {
        "intent_match": 1.0 if category in VALID_CATEGORIES else 0.3,
        "slot_complete": sum(1 for k in SLOT_KEYS if slots.get(k)) / len(SLOT_KEYS),
        "rule_hit": min(0.95, 0.5 + 0.15 * max(0, rule_hits)),
        "history_consistency": history_agreement if history_agreement is not None else 0.7,
    }
    total = round(sum(signals[k] * w for k, w in WEIGHTS.items()), 3)
    return total, {k: round(v, 3) for k, v in signals.items()}


def tier(confidence: float, *, amount: float = 0.0, critical: bool = False) -> str:
    """分档：auto / cross_check / human_gate。

    critical（停机/资金动作 或 金额>2000）无条件 human_gate；
    高风险金额（>300）至少 cross_check。
    """
    if critical or amount > CRITICAL_AMOUNT:
        return "human_gate"
    if amount > HIGH_RISK_AMOUNT:
        return "cross_check"
    if confidence >= HIGH_CONFIDENCE:
        return "auto"
    if confidence >= MEDIUM_CONFIDENCE:
        return "cross_check"
    return "human_gate"


def explain(confidence: float, signals: dict[str, float], decision: str) -> str:
    """可读解释，写进 ai_evidence / 审计，供人工闸门查看置信度怎么算出。"""
    parts = [f"{k}={v:.2f}×{WEIGHTS[k]}" for k, v in signals.items()]
    return f"置信度 {confidence:.3f} = {' + '.join(parts)} → 分档 {decision}"


# ── 高危信号：分类器分档（方案 A）与闸门兜底（方案 B）共用的单一事实源 ──
# 需求：「停机 / 人身安全 / 资金动作」或「金额 > CRITICAL_AMOUNT」无条件转人工，
# 不受置信度高低影响。这里用规则硬匹配，不信任 LLM 自报：模型漏判、幻觉或
# 降级到 rule_fallback 时，高危单仍然必须被拦下。
CRITICAL_KEYWORDS: tuple[str, ...] = (
    # 停产停机
    "停机", "停产", "停线", "全线停", "产线停", "整线停", "断供", "产线瘫痪", "全面停机",
    # 人身与消防安全
    "人身伤害", "工伤", "伤亡", "触电", "爆炸", "起火", "火灾", "消防",
    "危化品", "化学品泄漏", "有毒气体", "中毒", "高处坠落", "夹伤", "卷入",
    # 资金动作（对应 tier 文档里的「资金动作」）
    "付款", "转账", "打款", "汇款", "结算", "预付", "退款", "垫付",
)

# 只认带货币/金额单位的数字，避免把「CK6140」「3号机床」「5台设备」误当金额。
_AMOUNT_UNIT_RE = re.compile(
    r"(?:￥|¥|RMB|rmb)?\s*(\d[\d,]*(?:\.\d+)?)\s*(万元|万|w|W|千元|千|元|块)"
)
_AMOUNT_PREFIX_RE = re.compile(r"(?:￥|¥|RMB|rmb)\s*(\d[\d,]*(?:\.\d+)?)")
_UNIT_MULTIPLIER = {
    "万元": 10000.0, "万": 10000.0, "w": 10000.0, "W": 10000.0,
    "千元": 1000.0, "千": 1000.0, "元": 1.0, "块": 1.0,
}


def _to_amount(s: str) -> float:
    try:
        return float(str(s).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


def extract_risk_signals(text: str) -> dict[str, Any]:
    """从工单原文硬抽取高危信号（纯规则、零外部依赖）。

    返回 {amount, critical, keyword_hits, amount_hits, hits}；
    amount 取文中出现的最大金额（保守：任一金额超线就拦）。
    """
    raw = str(text or "")
    kw_hits = [kw for kw in CRITICAL_KEYWORDS if kw in raw]

    amounts: list[tuple[float, str]] = []
    for m in _AMOUNT_UNIT_RE.finditer(raw):
        val = _to_amount(m.group(1)) * _UNIT_MULTIPLIER.get(m.group(2), 1.0)
        if val > 0:
            amounts.append((val, m.group(0).strip()))
    for m in _AMOUNT_PREFIX_RE.finditer(raw):
        val = _to_amount(m.group(1))
        if val > 0:
            amounts.append((val, m.group(0).strip()))

    amount = round(max((v for v, _ in amounts), default=0.0), 2)
    amount_hits = [s for _, s in amounts[:3]]
    hits = list(kw_hits)
    if amount_hits:
        hits.append(f"金额 {amount:,.0f} 元（{'、'.join(amount_hits)}）")
    return {
        "amount": amount,
        "critical": bool(kw_hits),
        "keyword_hits": kw_hits,
        "amount_hits": amount_hits,
        "hits": hits,
    }


def must_human_gate(amount: float, critical: bool) -> bool:
    """是否无条件强制人工：命中高危词，或金额超过极高风险线。"""
    return bool(critical) or float(amount or 0.0) > CRITICAL_AMOUNT


def risk_reason(risk: dict[str, Any]) -> str:
    """人话版拦截理由，写进闸门载荷与审计，供审核员一眼看懂为什么必须人工。"""
    bits: list[str] = []
    if risk.get("keyword_hits"):
        bits.append("命中高危词（" + "、".join(risk["keyword_hits"]) + "）")
    if risk.get("amount"):
        bits.append(f"识别到金额 {float(risk['amount']):,.0f} 元"
                    + (f"，超过 {CRITICAL_AMOUNT:,.0f} 元极高风险线"
                       if float(risk["amount"]) > CRITICAL_AMOUNT else ""))
    return "；".join(bits) or "高危信号"
