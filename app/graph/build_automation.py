"""可控智能化图编译：START → chief → classifier/drafter/gate/planner/tool/verify → chief → END。

起草图（build_b3.py）保持不动，两套图共用 B3 的分类/起草节点，冒烟可继续回归。
节点 key（chief/gate/planner/tool/verify）保持与历史 checkpoint 一致，不随文件改名而变。
"""
from langgraph.graph import START, StateGraph

from app.graph.nodes_automation import (
    chief_automation,
    gate_automation_node,
    planner_node,
    tool_node,
    verify_node,
)
from app.graph.nodes_b3 import classifier_node, drafter_node
from app.graph.nodes_react import reflector_node
from app.graph.state import TicketGraphState


def build_automation_graph(checkpointer=None):
    b = StateGraph(TicketGraphState)
    for name, fn in (
        ("chief", chief_automation),
        ("classifier", classifier_node),
        ("drafter", drafter_node),
        ("gate", gate_automation_node),
        ("planner", planner_node),
        ("tool", tool_node),
        ("verify", verify_node),
        # ReAct 反射 worker：verify 发现可修正失败时回到这里，再经 chief 重派 planner
        ("reflector", reflector_node),
    ):
        b.add_node(name, fn)
    b.add_edge(START, "chief")
    for worker in ("classifier", "drafter", "gate", "planner", "tool", "verify", "reflector"):
        b.add_edge(worker, "chief")
    return b.compile(checkpointer=checkpointer)
