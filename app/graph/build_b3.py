"""B3 图编译：START → chief ─Command→ classifier/drafter/gate ─静态回边→ chief → END。

与 B1 的 build.py 并存（B1 cli_smoke 仍用旧图，预期 3 次更新不变）。
"""
from langgraph.graph import START, StateGraph

from app.graph.nodes_b3 import chief, classifier_node, drafter_node, gate_node
from app.graph.state import TicketGraphState


def build_graph_b3(checkpointer=None):
    b = StateGraph(TicketGraphState)
    for name, fn in (
        ("chief", chief),
        ("classifier", classifier_node),
        ("drafter", drafter_node),
        ("gate", gate_node),
    ):
        b.add_node(name, fn)
    b.add_edge(START, "chief")
    for worker in ("classifier", "drafter", "gate"):
        b.add_edge(worker, "chief")
    return b.compile(checkpointer=checkpointer)
