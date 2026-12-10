"""B2.2 rerank provider：dashscope 原生 text-rerank 端点。

探测结论（2026-11-30，实测）：
- OpenAI 兼容路径 /rerank、/v1/rerank 全部 404——该网关不提供兼容端点；
- dashscope 原生 /api/v1/services/rerank/text-rerank/text-rerank 可用（HTTP 200）；
- body 必须包在 input 里：{"model":..., "input":{"query":..., "documents":[], "top_n":...}}；
- 阿里云 MaaS 网关（LLM_BASE_URL 去掉 /compatible-mode/v1 后拼原生路径）同样可用。
- 实测 qwen3.7-text-rerank：相关 0.945，无关 <0.001——区分度极高。

降级纪律：rerank 失败时退回原排序（不阻断检索），并在结果中标注 degraded。
"""
from __future__ import annotations

import httpx

from app.config import settings


def _resolve_rerank() -> tuple[str, str, str] | None:
    """返回 (endpoint_url, api_key, model)；未启用返回 None。"""
    if not settings.rerank_enabled:
        return None
    key = settings.rerank_api_key or settings.llm_api_key
    if not key:
        return None
    model = settings.rerank_model or "qwen3.7-text-rerank"
    if settings.rerank_base_url:
        base = settings.rerank_base_url.rstrip("/")
    elif settings.llm_base_url:
        base = settings.llm_base_url.rstrip("/").replace("/compatible-mode/v1", "")
    else:
        return None
    path = "/api/v1/services/rerank/text-rerank/text-rerank"
    # 兼容两种写法：用户给了完整原生路径，或只给了根地址
    if "text-rerank" in base:
        url = base
    else:
        url = base + path
    return url, key, model


def rerank(query: str, documents: list[str], top_n: int | None = None) -> list[dict] | None:
    """返回 [{"index": 原索引, "relevance_score": float}, ...]，失败返回 None（降级）。"""
    provider = _resolve_rerank()
    if provider is None or not documents:
        return None
    url, key, model = provider
    body = {
        "model": model,
        "input": {
            "query": query,
            "documents": documents,
            "top_n": top_n or settings.rerank_top_n,
            "return_documents": False,
        },
    }
    try:
        resp = httpx.post(
            url,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=body,
            timeout=60,
        )
        resp.raise_for_status()
        results = resp.json()["output"]["results"]
        return [
            {"index": int(r["index"]), "relevance_score": float(r["relevance_score"])}
            for r in results
        ]
    except Exception:
        return None  # 降级：调用方退回原排序
