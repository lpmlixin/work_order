"""V3 通知规则出入参：notification_rules / notification_templates 管理。"""
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

_CODE_RE = r"^[A-Za-z][A-Za-z0-9_-]{1,63}$"


class NotificationRuleCreate(BaseModel):
    code: str = Field(pattern=_CODE_RE, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    event_type: str = Field(min_length=3, max_length=64, examples=["sla.escalated", "approval.pending"])
    conditions: dict[str, Any] = Field(default_factory=dict)
    recipients: dict[str, Any] = Field(default_factory=dict)
    channels: list[str] = Field(default_factory=lambda: ["in_app"])
    template_id: int | None = None
    priority: int = Field(default=100, ge=1, le=9999)
    stop_on_match: bool = False
    enabled: bool = True
    description: str | None = None


class NotificationRuleUpdate(BaseModel):
    """部分更新；None 字段不动。"""
    name: str | None = None
    event_type: str | None = None
    conditions: dict[str, Any] | None = None
    recipients: dict[str, Any] | None = None
    channels: list[str] | None = None
    template_id: int | None = None
    priority: int | None = None
    stop_on_match: bool | None = None
    enabled: bool | None = None
    description: str | None = None


class NotificationRuleOut(BaseModel):
    id: int
    tenant_id: int
    code: str
    name: str
    event_type: str
    conditions: dict[str, Any]
    recipients: dict[str, Any]
    channels: list[str]
    template_id: int | None = None
    priority: int
    stop_on_match: bool
    enabled: bool
    description: str | None = None

    model_config = {"from_attributes": True}


class NotificationTemplateCreate(BaseModel):
    code: str = Field(pattern=_CODE_RE, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    channel: str = "in_app"
    title_tmpl: str = Field(min_length=1, max_length=255)
    body_tmpl: str
    description: str | None = None


class NotificationTemplateOut(BaseModel):
    id: int
    tenant_id: int | None = None
    code: str
    name: str
    channel: str
    title_tmpl: str
    body_tmpl: str
    description: str | None = None

    model_config = {"from_attributes": True}


class NotificationPreviewRequest(BaseModel):
    """试算：给定 event_type 和样例上下文，返回会命中哪些规则、通知谁（不落库）。"""
    event_type: str
    context: dict[str, Any] = Field(default_factory=dict)
    ticket_id: int | None = None
