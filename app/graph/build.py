"""编译图：START → chief ─Command→ classifier ─静态回边→ chief → END。"""
from langgraph.graph import START, StateGraph

from app.graph.nodes import chief, classifier
from app.graph.state import TicketGraphState


def build_graph(checkpointer=None):
    b = StateGraph(TicketGraphState)
    b.add_node("chief", chief)
    b.add_node("classifier", classifier)
    b.add_edge(START, "chief")
    # 回边：worker 干完回到 chief（Command 派活 + 静态回边，缺一不可）
    b.add_edge("classifier", "chief")
    return b.compile(checkpointer=checkpointer)
