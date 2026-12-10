from fastapi import APIRouter

from app.api import (
    agent,
    approvals,
    assistant,
    audit,
    auth,
    automation,
    dashboard,
    feedback,
    knowledge,
    notify_admin,
    quality,
    rbac,
    reply,
    resources,
    tickets,
)

api_router = APIRouter(prefix="/api")
api_router.include_router(auth.router)
api_router.include_router(tickets.router)
api_router.include_router(knowledge.router)
api_router.include_router(agent.router)
api_router.include_router(automation.router)      # 可控智能化：运行/续跑/追溯/工具/指标/回滚
api_router.include_router(feedback.router)
api_router.include_router(quality.router)
api_router.include_router(dashboard.router)
api_router.include_router(rbac.router)            # V3：角色/权限管理
api_router.include_router(notify_admin.router)    # V3：通知规则管理
api_router.include_router(reply.router)           # V3.1：审核后对客回复发布
api_router.include_router(audit.router)           # 审计中心：全局审计查询
api_router.include_router(assistant.router)       # 内置助手：悬浮对话（只读）
# 主数据与配置资源（需求 §3.2/§4.1/§4.2/§4.4/§5.7 补齐）
api_router.include_router(resources.assets_router)
api_router.include_router(resources.spare_router)
api_router.include_router(resources.customers_router)
api_router.include_router(resources.configs_router)
api_router.include_router(resources.inbox_router)
api_router.include_router(resources.comments_router)
api_router.include_router(resources.evaluation_router)
api_router.include_router(approvals.router)       # 业务审批：流转挂起后的同意/驳回
