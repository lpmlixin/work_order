"""可控智能化失败路径：显式分类 + 退避决策（报告 5.6，禁止静默 try/except）。"""
from __future__ import annotations

from typing import Any

import httpx

from app.config import settings

TRANSIENT = "transient"
DETERMINISTIC = "deterministic"
BUSINESS = "business"
DEPENDENCY = "dependency"
CONSECUTIVE = "consecutive"


class BusinessFailure(Exception):
    """质检不过、检索无依据、置信度不足等业务失败。"""


class DeterministicFailure(Exception):
    """坏输入 / schema 不匹配，原样重试必然再失败。"""


class DependencyFailure(Exception):
    """模型 / 向量库 / MCP 等外部依赖不可用。"""


def classify(exc: BaseException | None, *, kind: str | None = None) -> str:
    if kind in (TRANSIENT, DETERMINISTIC, BUSINESS, DEPENDENCY, CONSECUTIVE):
        return str(kind)
    if exc is None:
        return TRANSIENT
    if isinstance(exc, BusinessFailure):
        return BUSINESS
    if isinstance(exc, DeterministicFailure):
        return DETERMINISTIC
    if isinstance(exc, DependencyFailure):
        return DEPENDENCY
    if isinstance(exc, httpx.TimeoutException):
        return TRANSIENT
    if isinstance(exc, httpx.ConnectError):
        return DEPENDENCY
    if isinstance(exc, (ValueError, TypeError, KeyError)):
        return DETERMINISTIC

    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        if 500 <= status:
            return TRANSIENT
        if 400 <= status < 500:
            return DETERMINISTIC

    msg = str(exc).lower()
    if any(k in msg for k in ("timeout", "timed out", "rate limit", "too many requests", "temporarily")):
        return TRANSIENT
    if any(k in msg for k in ("connection refused", "vector", "embedding", "mcp", "model service")):
        return DEPENDENCY
    # 未知错误保守处理：不重试，转人工修输入。
    return DETERMINISTIC


def backoff_seconds(retry_count: int, base: int | None = None) -> int:
    base = base if base is not None else settings.tool_retry_backoff_sec
    return min(base * (2 ** max(0, retry_count - 1)), 15 * 60)


def decide(
    kind: str,
    *,
    retry_count: int,
    consecutive_failures: int = 0,
    max_retries: int | None = None,
) -> dict[str, Any]:
    """返回是否重试、工具执行状态、是否降级/转人工。"""
    max_retries = max_retries if max_retries is not None else settings.tool_max_retries
    if consecutive_failures >= 3:
        return {
            "should_retry": False,
            "status": "failed",
            "degraded": True,
            "need_human": True,
            "reason": f"{CONSECUTIVE}: 连续失败 {consecutive_failures} 次，强制审批门暂停",
            "backoff_sec": 0,
        }
    if kind == TRANSIENT and retry_count < max_retries:
        return {
            "should_retry": True,
            "status": "failed",
            "degraded": False,
            "need_human": False,
            "reason": f"{TRANSIENT}: 第 {retry_count}/{max_retries} 次退避重试",
            "backoff_sec": backoff_seconds(retry_count),
        }
    if kind == DEPENDENCY and retry_count < max_retries:
        return {
            "should_retry": True,
            "status": "failed",
            "degraded": True,
            "need_human": False,
            "reason": f"{DEPENDENCY}: 第 {retry_count}/{max_retries} 次降级重试",
            "backoff_sec": backoff_seconds(retry_count),
        }
    if kind == BUSINESS:
        reason = "业务失败：重生成配额耗尽，转人工" if retry_count else "业务失败：携带失败项转人工"
        return {
            "should_retry": False,
            "status": "failed",
            "degraded": False,
            "need_human": True,
            "reason": reason,
            "backoff_sec": 0,
        }
    return {
        "should_retry": False,
        "status": "failed",
        "degraded": kind == DEPENDENCY,
        "need_human": True,
        "reason": f"{kind}: 原样重试无意义，转人工修输入后重跑",
        "backoff_sec": 0,
    }
