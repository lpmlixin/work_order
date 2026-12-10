"""可控智能化工具注册表：模型只给意图，权限/风险/参数由确定性代码校验。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ToolSpec:
    name: str
    risk: str                 # low / medium / high / critical
    permission: str | None    # 所需权限码（None 表示禁止自动调用）
    handler: str
    description: str
    required: tuple[str, ...] = ()
    enabled: bool = True


REGISTRY: dict[str, ToolSpec] = {
    "kb.search": ToolSpec(
        "kb.search", "low", "knowledge:view", "kb_search",
        "检索知识库作为派单/起草依据", ("query",),
    ),
    "ticket.read": ToolSpec(
        "ticket.read", "low", "ticket:view", "ticket_read",
        "读取工单字段用于规划", ("ticket_no",),
    ),
    "user.load": ToolSpec(
        "user.load", "low", "ticket:view", "user_load",
        "读取候选人技能与负载", ("user_id",),
    ),
    "ticket.assign": ToolSpec(
        "ticket.assign", "medium", "ticket:assign", "ticket_assign",
        "派单：只改 assignee_id，不改业务状态", ("assignee_id",),
    ),
    "ticket.add_comment": ToolSpec(
        "ticket.add_comment", "medium", "ticket:edit", "ticket_add_comment",
        "写入内部备注草稿，质检前 is_draft=true", ("content",),
    ),
    "erp.sync": ToolSpec(
        "erp.sync", "high", "config:edit", "erp_sync",
        "外部回写骨架，默认禁用", ("payload",),
        enabled=False,
    ),
    "config.update": ToolSpec(
        "config.update", "critical", None, "forbidden",
        "禁止自动调用，只能人工在前端发起", enabled=False,
    ),
    "control_command": ToolSpec(
        "control_command", "critical", None, "forbidden",
        "下发控制指令默认禁止", enabled=False,
    ),
}


def get_spec(name: str) -> ToolSpec | None:
    return REGISTRY.get(name)


def allowed_tools(permissions: tuple[str, ...] | list[str]) -> list[dict[str, Any]]:
    granted = set(permissions)
    return [
        {
            "name": s.name,
            "risk": s.risk,
            "permission": s.permission,
            "description": s.description,
        }
        for s in REGISTRY.values()
        if s.enabled and s.permission and s.permission in granted
    ]


def validate_args(spec: ToolSpec, args: dict[str, Any]) -> str | None:
    if not isinstance(args, dict):
        return "工具参数必须是 JSON 对象"
    missing = [k for k in spec.required if k not in args or args[k] in (None, "")]
    if missing:
        return f"缺少必填参数：{', '.join(missing)}"
    if spec.name == "ticket.assign":
        v = args.get("assignee_id")
        if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
            return "assignee_id 必须是正整数"
    if spec.name == "kb.search" and not isinstance(args.get("query"), str):
        return "query 必须是字符串"
    if spec.name == "ticket.add_comment" and not isinstance(args.get("content"), str):
        return "content 必须是字符串"
    return None
