"""内置助手接口：悬浮对话入口（只读问答 + 工单/指标查询 + SOP 检索）。

纪律：
- 只读：不暴露任何写工具，避免「对话一句话改了业务状态」。
- 权限在服务层校验，问题文本不进权限判断。
- 每次问答写审计（assistant.ask），便于复盘助手被问了什么。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.db import get_db
from app.deps import CurrentUser, get_current_user
from app.services.assistant import SUGGESTIONS_DEFAULT, answer as assistant_answer
from app.services.audit import write_audit

router = APIRouter(prefix="/assistant", tags=["内置助手"])


class ChatTurn(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(max_length=2000)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    history: list[ChatTurn] = Field(default_factory=list, max_length=12)


@router.get("/suggestions")
def suggestions(user: CurrentUser = Depends(get_current_user)):
    """按权限给出快捷问题，避免推荐用户无权查看的内容。"""
    items = list(SUGGESTIONS_DEFAULT)
    if "knowledge:view" in user.permissions:
        items.append("SOP 里主轴异响怎么处理？")
    if "ticket:report" in user.permissions or "ticket:view" in user.permissions:
        items.append("现在有多少单卡在待审核？")
    return {"suggestions": items[:6]}


@router.post("/chat")
def chat(
    payload: ChatRequest,
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    db=Depends(get_db),
):
    history = [h.model_dump() for h in payload.history]
    ans = assistant_answer(db, user=user, message=payload.message, history=history)
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="assistant.ask",
        actor_type="agent",  # audit_events.actor_type 枚举无 user，助手侧统一记 agent
        actor_id=user.id,
        thread_id=None,
        detail={
            "q": payload.message[:200],
            "intent": ans.intent,
            "tools": ans.tools,
            "degraded": ans.degraded,
        },
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        commit=True,
    )
    return ans.to_dict()
