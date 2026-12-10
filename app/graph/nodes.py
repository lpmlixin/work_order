"""Chief（路由器）+ classifier（规则版专家）。

Chief 只做一次决策：派活或结束——与 langgraph-supervisor 的 transfer 同理，
但这里用 Command(goto=...) 显式控制，且 classifier 通过静态边回到 chief，
形成 chief → worker → chief 闭环（对应报告 5.8）。

权限不在提示词里：本骨架 chief 只路由，不执行写库工具。
"""
from langchain_core.messages import AIMessage
from langgraph.graph import END
from langgraph.types import Command

from app.graph.state import TicketGraphState

# 关键词 → 类别（规则版；B3 阶段替换为 LLM + 结构化输出）
CATEGORY_RULES = {
    "equipment": ("设备", "故障", "维修", "停机", "异响", "漏油"),
    "quality": ("质量", "缺陷", "不合格", "检验", "报废"),
    "finance": ("价格", "费用", "退款", "账单", "报价"),
    "safety": ("安全", "隐患", "工伤", "泄漏"),
}

# 四信号权重（报告 5.1：业务加权分，不是 softmax 概率）
WEIGHTS = {"intent_match": 0.4, "slot_complete": 0.2, "rule_hit": 0.2, "history_consistency": 0.2}


def chief(state: TicketGraphState) -> Command:
    """中枢：无分类结果就派给 classifier，有结果就收尾。"""
    if not state.get("category"):
        return Command(
            goto="classifier",
            update={"stage": "classifier", "messages": [AIMessage(content="chief → 派活 classifier")]},
        )
    return Command(
        goto=END,
        update={
            "stage": "done",
            "result": f"{state['ticket_no']} 分类={state['category']} 置信度={state['confidence']:.3f}",
            "messages": [AIMessage(content="chief → 收尾")],
        },
    )


def classify_text(text: str) -> tuple[str, str, float, dict]:
    """关键词规则分类 + 四信号置信度。纯字符串，不调用 LLM。"""
    hits = {cat: sum(1 for kw in kws if kw in text) for cat, kws in CATEGORY_RULES.items()}
    best = max(hits, key=lambda k: hits[k])
    hit_count = hits[best]
    category = best if hit_count else "general"
    priority = "P1" if "停机" in text or "安全" in text else ("P2" if hit_count else "P4")

    signals = {
        "intent_match": 0.9 if hit_count else 0.35,
        "slot_complete": 0.9 if text.strip() else 0.3,
        "rule_hit": min(0.95, 0.5 + 0.15 * hit_count),
        "history_consistency": 0.7,  # 阶段一无历史数据，取中性值
    }
    confidence = round(sum(signals[k] * WEIGHTS[k] for k in WEIGHTS), 3)
    return category, priority, confidence, signals


def classifier(state: TicketGraphState) -> dict:
    """规则版专家：读工单正文 → 输出分类/优先级/置信度/证据。"""
    text = ""
    for m in reversed(state.get("messages", [])):
        c = getattr(m, "content", "")
        if c and not str(c).startswith("chief"):
            text = str(c)
            break
    category, priority, confidence, signals = classify_text(text)
    return {
        "category": category,
        "priority": priority,
        "confidence": confidence,
        "confidence_detail": signals,
        "evidence": [{"source": "keyword_rule", "hit": category, "text": text[:80]}],
        "stage": "classifier",
        "messages": [AIMessage(content=f"[classifier] {category}/{priority} 置信度 {confidence}")],
    }
