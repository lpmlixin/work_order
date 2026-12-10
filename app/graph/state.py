"""图状态：业务字段 + messages（与 DDL tickets 的 ai_* 字段对应）。

B3 扩展 classification/draft/decision/human_decision 字段，
支持 chief → classifier → drafter → gate → chief 闭环 + interrupt 续跑。
所有字段必须可 JSON 序列化（checkpoint 持久化要求）。
"""
from typing import Annotated, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages


class TicketGraphState(TypedDict):
    ticket_no: str
    tenant_id: int
    status: str
    stage: str
    # 原有
    category: str
    priority: str
    confidence: float
    confidence_detail: dict
    evidence: list
    draft: str
    result: str
    waiting_human: bool
    # B3 新增
    source_text: str            # 工单原文（各节点读取，避免从 messages 猜）
    classifier_source: str      # llm / rule_fallback
    decision: str               # auto / cross_check / human_gate
    draft_steps: list[str]
    draft_questions: list[str]
    search_engine: str
    human_decision: str         # approve / reject / edit，仅 resume 时写入
    human_note: str
    ai_actor_id: int            # AI 行为审计主体（真实 users.id，FK 约束）
    # 可控智能化新增
    thread_id: str              # 幂等域：HTTP 场景=工单号；冒烟可传唯一值
    tool_plan: list[dict]       # 结构化工具意图（模型/规则只给意图，不执行）
    tool_results: list[dict]    # 工具执行结果 / 拒绝 / 幂等跳过
    dispatch_explanation: dict  # 派单候选、分数、权重、规则版本
    failure_kind: str           # transient/deterministic/business/dependency/consecutive
    degraded: bool              # 任一工具降级或越权拒绝
    approval_id: int | None
    auto_mode: bool             # 无人值守：低风险自动放行闸门（仍受分档/权限/风险三重判定）
    auto_release_reason: str    # 自动放行判定依据，写入审计供追溯
    # 方案 A/B：高危信号（分类器硬抽取 + 闸门独立兜底共用）
    amount: float               # 原文识别到的最大金额（元）
    critical: bool              # 是否命中高危词
    risk_hits: list[str]        # 命中的高危词 / 金额，供人话展示与审计
    risk_reason: str            # 人话版「为什么必须人工」
    risk_guard: str             # 闸门兜底拦截说明（仅 B 命中时写）
    # ReAct 反思回路（默认关闭，按需开启）：失败→观察→反思→换方案重试，而非直接转人工
    react_enabled: bool         # 是否开启 ReAct 自主纠错
    react_round: int            # 当前重试轮次（0=首次执行）
    react_max_rounds: int       # 最多重试轮次，超出强制转人工
    reflections: list[dict]     # 每轮观察/反思/修正建议，供审计与追溯
    react_trace: list[str]      # 人话版循环轨迹，前端时间线展示
    react_demo: bool            # 演示注入：首轮派单模拟资源冲突，仅用于测试，默认 False
    messages: Annotated[list[AnyMessage], add_messages]
