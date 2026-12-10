"""工单接口出入参：字段与 V2 DDL tickets 表对齐，别名用前端习惯的驼峰由调用方自行转换。"""
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

ALLOWED_PRIORITY = {"P1", "P2", "P3", "P4"}


class TicketCreate(BaseModel):
    source_channel: str = Field(default="web", max_length=32)
    ticket_type: str = Field(min_length=1, max_length=32)
    fault_phenomenon: str | None = None
    priority: str = "P3"
    impact_scope: int | None = Field(default=None, ge=1, le=5)
    product_model: str | None = Field(default=None, max_length=64)
    serial_no: str | None = Field(default=None, max_length=64)
    asset_id: int | None = None
    customer_id: int | None = None
    org_unit_id: int | None = None

    @field_validator("priority")
    @classmethod
    def check_priority(cls, v: str) -> str:
        if v not in ALLOWED_PRIORITY:
            raise ValueError(f"priority 必须是 {sorted(ALLOWED_PRIORITY)} 之一")
        return v


class TicketPatch(BaseModel):
    """可编辑字段白名单；状态字段禁止走 PATCH，必须走 /transition。"""
    fault_phenomenon: str | None = None
    priority: str | None = None
    impact_scope: int | None = Field(default=None, ge=1, le=5)
    product_model: str | None = None
    serial_no: str | None = None
    asset_id: int | None = None
    customer_id: int | None = None
    root_cause: str | None = None
    solution: str | None = None
    downtime_minutes: int | None = Field(default=None, ge=0)
    work_hours: float | None = Field(default=None, ge=0, le=999)
    suspend_reason: str | None = None
    acceptance_result: str | None = None
    # 重开（closed→reopened）前需要引用原单号；与 tickets 表字段一致
    parent_ticket_id: int | None = None

    @field_validator("priority")
    @classmethod
    def check_priority(cls, v: str | None) -> str | None:
        if v is not None and v not in ALLOWED_PRIORITY:
            raise ValueError(f"priority 必须是 {sorted(ALLOWED_PRIORITY)} 之一")
        return v


class TransitionRequest(BaseModel):
    to_status: str
    reason: str | None = Field(default=None, max_length=200)
    # 需要审批时写入 approvals.interrupt_payload，供人工闸门续跑
    interrupt_payload: dict[str, Any] | None = None


class AssignRequest(BaseModel):
    assignee_id: int
    reason: str | None = Field(default=None, max_length=200)


class TicketOut(BaseModel):
    id: int
    tenant_id: int
    ticket_no: str
    ticket_type: str
    priority: str
    status: str
    stage: str | None = None
    source_channel: str
    fault_phenomenon: str | None = None
    # 处理过程与结果（关闭/验收/复盘都依赖这些字段，缺了详情页只能显示空）
    root_cause: str | None = None
    solution: str | None = None
    suspend_reason: str | None = None
    downtime_minutes: int | None = None
    work_hours: float | None = None
    acceptance_result: str | None = None
    spare_parts: list | dict | None = None
    # 关联对象与归属
    asset_id: int | None = None
    customer_id: int | None = None
    parent_ticket_id: int | None = None
    org_unit_id: int | None = None
    product_model: str | None = None
    serial_no: str | None = None
    impact_scope: int | None = None
    assignee_id: int | None = None
    assignee_name: str | None = None
    creator_id: int
    ai_category: str | None = None
    ai_confidence: float | None = None
    ai_evidence: list | dict | None = None
    ai_review_status: str | None = None
    sla_deadline: datetime | None = None
    first_response_at: datetime | None = None
    resolved_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    closed_at: datetime | None = None

    model_config = {"from_attributes": True}


class TicketListOut(BaseModel):
    total: int
    page: int
    page_size: int
    items: list[TicketOut]


class AuditOut(BaseModel):
    id: int
    action: str
    actor_type: str
    actor_id: int | None = None
    detail: dict[str, Any]
    failure_reason: str | None = None
    retry_count: int
    degraded: bool
    occurred_at: datetime

    model_config = {"from_attributes": True}


class TimelineEventOut(BaseModel):
    id: int
    event_id: str
    action: str
    title: str
    description: str | None = None
    actor_type: str
    actor_id: int | None = None
    detail: dict[str, Any]
    degraded: bool
    failure_reason: str | None = None
    occurred_at: datetime


class RemindRequest(BaseModel):
    note: str | None = Field(default=None, max_length=200)


class RemindOut(BaseModel):
    ticket_no: str
    notification_id: int
    recipient_id: int | None
    event_id: str
    message: str


class SlaProgress(BaseModel):
    deadline: datetime | None
    remaining_minutes: float | None
    overdue: bool | None


class NextAction(BaseModel):
    to_status: str
    description: str | None = None
    guard_expr: str | None = None
    required_role: str | None = None
    need_approval: bool
    allowed_for_current_user: bool | None = None
    required_fields: list[str] = []
    missing_fields: list[str] = []


class ProgressOut(BaseModel):
    ticket_no: str
    status: str
    stage: str | None = None
    priority: str
    assignee_id: int | None = None
    creator_id: int
    created_at: datetime
    updated_at: datetime
    first_response_at: datetime | None = None
    closed_at: datetime | None = None
    age_minutes: float | None = None
    sla: SlaProgress
    visited_statuses: list[str]
    next_actions: list[NextAction]
    pending_approvals: list[dict[str, Any]] = []
    progress_pct: int
