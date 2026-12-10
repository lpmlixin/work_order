"""可控智能化幂等键：tool_executions 唯一键声明 + 状态落库。

统一用原生 SQL，避免 ORM 枚举/JSONB 绑定差异。
幂等键 = sha256(thread_id | node_name | canonical_json(args))[:64]。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text as sqltext
from sqlalchemy.orm import Session


def make_key(thread_id: str, node_name: str, args: dict[str, Any]) -> str:
    canonical = json.dumps(
        args, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )
    raw = f"{thread_id}|{node_name}|{canonical}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:64]


def claim(
    db: Session,
    *,
    tenant_id: int,
    thread_id: str,
    node_name: str,
    tool_name: str,
    args: dict[str, Any],
    ticket_id: int | None = None,
    approval_id: int | None = None,
) -> tuple[int, bool]:
    """抢占执行权。返回 (execution_id, created)；created=False 表示命中重放。"""
    key = make_key(thread_id, node_name, args)
    row = db.execute(
        sqltext("""
            INSERT INTO tool_executions
                (tenant_id, ticket_id, approval_id, tool_name, tool_args,
                 thread_id, node_name, idempotency_key, status)
            VALUES
                (:tid, :ticket_id, :approval_id, :tool_name, CAST(:args AS jsonb),
                 :thread_id, :node_name, :key, 'running')
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
        """),
        {
            "tid": tenant_id,
            "ticket_id": ticket_id,
            "approval_id": approval_id,
            "tool_name": tool_name,
            "args": json.dumps(args, ensure_ascii=False, default=str),
            "thread_id": thread_id,
            "node_name": node_name,
            "key": key,
        },
    ).mappings().first()
    if row:
        db.commit()
        return int(row["id"]), True

    existing = db.execute(
        sqltext("SELECT id FROM tool_executions WHERE idempotency_key = :key"),
        {"key": key},
    ).mappings().first()
    db.commit()
    if not existing:
        raise RuntimeError("幂等键冲突但原记录不存在，请检查唯一索引")
    return int(existing["id"]), False


def finish(
    db: Session,
    execution_id: int,
    *,
    status: str,
    result: dict[str, Any] | None = None,
    error: str | None = None,
    duration_ms: int | None = None,
    retry_count: int | None = None,
    scheduled_retry_at: datetime | None = None,
) -> None:
    sets = ["status = :status", "error = :error", "duration_ms = :duration_ms"]
    params: dict[str, Any] = {
        "id": execution_id,
        "status": status,
        "error": error,
        "duration_ms": duration_ms,
        "result": None,
    }
    if result is not None:
        sets.append("result = CAST(:result AS jsonb)")
        params["result"] = json.dumps(result, ensure_ascii=False, default=str)
    if retry_count is not None:
        sets.append("retry_count = :retry_count")
        params["retry_count"] = retry_count
    if scheduled_retry_at is not None:
        sets.append("scheduled_retry_at = :scheduled_retry_at")
        params["scheduled_retry_at"] = scheduled_retry_at
    db.execute(
        sqltext(f"UPDATE tool_executions SET {', '.join(sets)} WHERE id = :id"),
        params,
    )
    db.commit()


def record_retry(
    db: Session,
    execution_id: int,
    *,
    retry_count: int,
    backoff_sec: int,
    error: str,
) -> datetime:
    when = datetime.now(timezone.utc) + timedelta(seconds=backoff_sec)
    finish(
        db,
        execution_id,
        status="failed",
        error=error,
        retry_count=retry_count,
        scheduled_retry_at=when,
    )
    return when


def get(db: Session, execution_id: int) -> dict[str, Any] | None:
    row = db.execute(
        sqltext("SELECT * FROM tool_executions WHERE id = :id"),
        {"id": execution_id},
    ).mappings().first()
    return dict(row) if row else None


def consecutive_failures(db: Session, *, tenant_id: int, thread_id: str) -> int:
    """当前连续失败数：最近一次 succeeded 之后的 failed 次数。"""
    last_ok = db.execute(
        sqltext("""
            SELECT max(created_at) AS ts FROM tool_executions
            WHERE tenant_id = :tid AND thread_id = :th AND status = 'succeeded'
        """),
        {"tid": tenant_id, "th": thread_id},
    ).scalar()
    sql = """
        SELECT count(*) FROM tool_executions
        WHERE tenant_id = :tid AND thread_id = :th AND status = 'failed'
    """
    params: dict[str, Any] = {"tid": tenant_id, "th": thread_id}
    if last_ok:
        sql += " AND created_at > :ts"
        params["ts"] = last_ok
    return int(db.execute(sqltext(sql), params).scalar() or 0)
