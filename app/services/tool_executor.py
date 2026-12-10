"""可控智能化 ToolNode 执行器：注册表校验 → 幂等抢占 → handler → 审计 / 失败分流。"""
from __future__ import annotations

import time
from decimal import Decimal
from typing import Any

from sqlalchemy import text as sqltext
from sqlalchemy.orm import Session

from app.config import settings
from app.services import idempotency
from app.services.audit import write_audit
from app.services.failure import classify, decide
from app.services.tool_handlers import HANDLERS, ToolContext
from app.services.tool_registry import get_spec, validate_args


def _jsonable(value: Any) -> Any:
    """Decimal/datetime 等在写 JSONB 与 checkpoint 前统一降级。"""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if hasattr(value, "isoformat") and not isinstance(value, str):
        return value.isoformat()
    return value


def _audit(
    db: Session,
    ctx: ToolContext,
    *,
    action: str,
    detail: dict[str, Any],
    degraded: bool = False,
    failure_reason: str | None = None,
    retry_count: int = 0,
) -> None:
    write_audit(
        db,
        tenant_id=ctx.tenant_id,
        action=action,
        actor_type="agent",
        actor_id=ctx.actor_id,
        ticket_id=ctx.ticket_id,
        thread_id=ctx.thread_id,
        detail=detail,
        ip=ctx.ip,
        user_agent=ctx.user_agent,
        failure_reason=failure_reason,
        retry_count=retry_count,
        degraded=degraded,
        commit=False,
    )


def execute_tool(
    db: Session,
    *,
    name: str,
    args: dict[str, Any],
    ctx: ToolContext,
    node_name: str = "tool",
    reuse_execution_id: int | None = None,
) -> dict[str, Any]:
    spec = get_spec(name)
    if spec is None or not spec.enabled or not spec.permission:
        reason = f"工具 {name} 未注册 / 已禁用 / 禁止自动调用"
        _audit(db, ctx, action="tool.denied", detail={"tool": name, "reason": reason}, degraded=True)
        return {"tool": name, "status": "denied", "reason": reason, "need_human": True}

    if spec.permission not in ctx.permissions:
        reason = f"缺少权限 {spec.permission}，模型意图被工具层拒绝"
        _audit(db, ctx, action="tool.denied", detail={"tool": name, "permission": spec.permission, "risk": spec.risk}, degraded=True)
        return {"tool": name, "status": "denied", "reason": reason, "need_human": True, "degraded": True}

    problem = validate_args(spec, args)
    if problem:
        _audit(db, ctx, action="tool.invalid", detail={"tool": name, "reason": problem}, degraded=True)
        return {"tool": name, "status": "failed", "failure_kind": "deterministic", "reason": problem, "need_human": True}

    # _actor_id 随参数落库，供 DB 轮询 worker 重试时重建权限上下文。
    claim_args = {**args, "_actor_id": ctx.actor_id}
    if reuse_execution_id is not None:
        execution_id, created = int(reuse_execution_id), True
        db.execute(
            sqltext("UPDATE tool_executions SET status='running', scheduled_retry_at=NULL WHERE id=:id"),
            {"id": execution_id},
        )
        db.commit()
    else:
        execution_id, created = idempotency.claim(
            db,
            tenant_id=ctx.tenant_id,
            thread_id=ctx.thread_id,
            node_name=node_name,
            tool_name=name,
            args=claim_args,
            ticket_id=ctx.ticket_id,
        )
    if not created:
        row = idempotency.get(db, execution_id) or {}
        return {
            "tool": name,
            "status": "skipped",
            "reason": "idempotent_replay",
            "execution_id": execution_id,
            "result": row.get("result"),
        }

    started = time.monotonic()
    common = {"tool": name, "execution_id": execution_id, "risk": spec.risk}

    # 影子模式：计划照常生成并留痕，但不产生真实副作用。
    if name == "ticket.assign" and not settings.tool_auto_dispatch:
        reason = "TOOL_AUTO_DISPATCH=false，当前仅影子模式"
        idempotency.finish(db, execution_id, status="skipped", result={"reason": reason}, duration_ms=0)
        _audit(db, ctx, action="tool.execution", detail={**common, "status": "skipped", "reason": reason})
        return {**common, "status": "skipped", "reason": reason, "need_human": False}

    try:
        handler = HANDLERS.get(spec.handler)
        if handler is None:
            raise RuntimeError(f"未找到工具 handler: {spec.handler}")
        result = _jsonable(handler(db, args, ctx))
        duration = int((time.monotonic() - started) * 1000)
        idempotency.finish(db, execution_id, status="succeeded", result=result, duration_ms=duration, retry_count=0)
        _audit(db, ctx, action="tool.execution", detail={**common, "status": "succeeded", "args": args, "result": result})
        return {**common, "status": "succeeded", "result": result, "need_human": False}
    except Exception as exc:  # 显式分流，禁止静默吞异常
        # handler 内 SQL 失败会让 session 进入 aborted 事务；先回滚，再写失败状态/审计。
        db.rollback()
        kind = classify(exc)
        prior = idempotency.consecutive_failures(db, tenant_id=ctx.tenant_id, thread_id=ctx.thread_id)
        current = idempotency.get(db, execution_id) or {}
        attempt = int(current.get("retry_count") or 0) + 1
        decision = decide(kind, retry_count=attempt, consecutive_failures=prior + 1)
        duration = int((time.monotonic() - started) * 1000)
        if decision["should_retry"]:
            idempotency.record_retry(
                db, execution_id,
                retry_count=attempt,
                backoff_sec=decision["backoff_sec"],
                error=f"{kind}: {exc}",
            )
        else:
            idempotency.finish(
                db, execution_id, status="failed",
                error=f"{kind}: {exc}", duration_ms=duration, retry_count=attempt,
                scheduled_retry_at=None,
            )
        _audit(
            db, ctx, action="tool.execution",
            detail={**common, "status": "failed", "failure_kind": kind, "args": args, "decision": decision},
            degraded=bool(decision["degraded"]),
            failure_reason=decision["reason"],
            retry_count=attempt,
        )
        return {
            **common,
            "status": "failed",
            "failure_kind": kind,
            "reason": str(exc),
            "decision": decision["reason"],
            "degraded": bool(decision["degraded"]),
            "need_human": bool(decision["need_human"]),
        }
