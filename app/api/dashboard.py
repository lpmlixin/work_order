"""数据看板接口：闭环率、首响、接管率、自动化率等验收指标。

命名说明：早期开发批次代号 B5 已废弃，对外统一称「数据看板」。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import CurrentUser, require_permission
from app.services.metrics import dashboard

router = APIRouter(prefix="/dashboard", tags=["数据看板"])


@router.get("/metrics")
def metrics_dashboard(
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """需求报告 9.2 验收指标汇总；租户隔离，按工单 ID 去重。"""
    return dashboard(db, tenant_id=user.tenant_id)
