# -*- coding: utf-8 -*-
"""冒烟验证：一次派活闭环 + checkpoint 落库 + 时间旅行回放。

运行（先装依赖、配好 .env）：
    python -m app.graph.cli_smoke --ticket-no GD-SMOKE-001 --setup
    python -m app.graph.cli_smoke --ticket-no GD-SMOKE-001

预期节点序列：chief → classifier → chief（共 3 次 updates）。
"""
from __future__ import annotations

import argparse

from langchain_core.messages import HumanMessage

from app.graph.build import build_graph
from app.graph.checkpointer import make_saver, setup_checkpointer


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ticket-no", default="GD-SMOKE-001")
    ap.add_argument("--text", default="设备停机，异响，请维修")
    ap.add_argument("--setup", action="store_true", help="先调用 PostgresSaver.setup()")
    args = ap.parse_args()

    if args.setup:
        setup_checkpointer()
        print("[setup] PostgresSaver.setup() OK")

    config = {"configurable": {"thread_id": args.ticket_no}}
    initial = {
        "ticket_no": args.ticket_no,
        "tenant_id": 1,
        "status": "raised",
        "stage": "chief",
        "messages": [HumanMessage(content=args.text)],
    }

    # 所有图调用必须在 with 块内：退出后连接归还，再调用会 connection closed
    with make_saver() as saver:
        graph = build_graph(checkpointer=saver)
        events = 0
        for chunk in graph.stream(initial, config=config, stream_mode="updates"):
            for node, upd in chunk.items():
                events += 1
                print(
                    f"  [{node:<10}] stage={upd.get('stage', '-'):<10} "
                    f"category={upd.get('category', '-')} "
                    f"confidence={upd.get('confidence', '-')}"
                )
        print(f"[stream] 节点更新次数 = {events}（预期 3：chief→classifier→chief）")

        snap = graph.get_state(config)
        print(
            f"[state]  stage={snap.values.get('stage')} "
            f"result={snap.values.get('result')} "
            f"next={snap.next}"
        )
        history = list(graph.get_state_history(config))
        print(f"[replay] checkpoint 历史步数 = {len(history)}（预期 ≥3）")
        for i, h in enumerate(history[:5]):
            print(f"    step {i}: stage={h.values.get('stage')} id={h.config.get('configurable', {}).get('__checkpoint_id', '')[:12]}")

        if events != 3:
            raise SystemExit("冒烟失败：节点更新次数不等于 3")
        if len(history) < 3:
            raise SystemExit("冒烟失败：checkpoint 历史不足")
    print("[PASS] 派活闭环 + 状态持久化 + 回放 全部通过")


if __name__ == "__main__":
    main()
