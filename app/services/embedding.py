"""B2 向量化 provider（真实向量模型优先）。

选择顺序：
  1) EMBED_BASE_URL + EMBED_API_KEY + EMBED_MODEL  → 独立向量模型（推荐，可与大模型不同端点）
  2) LLM_BASE_URL + LLM_API_KEY                    → 回退：与大模型同网关（旧配置兼容）
  3) 都没有                                        → 本地确定性哈希 local-hash-v1（仅骨架验证）

纪律：
- 强制维度校验：真实模型返回维度必须 == kb_embedding_dim（DDL vector(N)），不符直接报错，
  避免静默把 768/1024 维写进 1536 列导致检索全乱。
- embedding_model 随块落库；检索时模型不匹配即拒，避免不同向量空间混算 cosine。
- 换向量模型 = 换向量空间，必须重灌知识库。
"""
from __future__ import annotations

import hashlib
import math
import re

import httpx

from app.config import settings

_TOKEN_RE = re.compile(r"[\w\u4e00-\u9fff]+")


class EmbeddingDimensionError(RuntimeError):
    """向量模型返回维度与 DDL 列维度不一致。"""


def _local_embed(text: str, dim: int) -> list[float]:
    """确定性 hashing trick：token 哈希到桶，累加权重后 L2 归一化。"""
    vec = [0.0] * dim
    tokens = _TOKEN_RE.findall(text.lower())
    for tok in tokens:
        units = list(tok) if len(tok) <= 2 else [tok] + [tok[i : i + 2] for i in range(len(tok) - 1)]
        for u in units:
            h = int.from_bytes(hashlib.md5(u.encode("utf-8")).digest()[:8], "big")
            vec[h % dim] += 1.0
    norm = math.sqrt(sum(v * v for v in vec))
    if norm:
        vec = [v / norm for v in vec]
    return vec


def _resolve_provider() -> tuple[str, str, str] | None:
    """返回 (base_url, api_key, model)；未配置真实 provider 返回 None。"""
    if settings.embed_base_url and settings.embed_api_key:
        return (
            settings.embed_base_url,
            settings.embed_api_key,
            settings.embed_model or "text-embedding-3-small",
        )
    if settings.llm_base_url and settings.llm_api_key:
        return (
            settings.llm_base_url,
            settings.llm_api_key,
            settings.embed_model or settings.llm_model or "text-embedding-3-small",
        )
    return None


def _check_dim(vec: list[float], model: str) -> None:
    expected = settings.kb_embedding_dim
    if len(vec) != expected:
        raise EmbeddingDimensionError(
            f"向量模型 {model} 返回 {len(vec)} 维，但 DDL knowledge_documents.embedding "
            f"是 vector({expected})。二选一：① 用 {expected} 维的模型；"
            f"② 把 DDL/ORM 的维度改成 {len(vec)} 并重建该列后重灌知识库。"
        )


def embed_texts(texts: list[str]) -> tuple[list[list[float]], str]:
    """返回（向量列表, 模型标识）。"""
    provider = _resolve_provider()
    if provider:
        base_url, api_key, model = provider
        try:
            url = base_url.rstrip("/") + "/embeddings"
            payload: dict = {"model": model, "input": texts}
            if settings.embed_dimensions > 0:
                payload["dimensions"] = settings.embed_dimensions
            resp = httpx.post(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
                timeout=60,
            )
            resp.raise_for_status()
            data = resp.json()["data"]
            vectors = [d["embedding"] for d in sorted(data, key=lambda x: x.get("index", 0))]
            for v in vectors:
                _check_dim(v, model)
            return vectors, model
        except EmbeddingDimensionError:
            raise  # 维度错必须显式暴露，不降级
        except Exception as e:
            body = ""
            try:
                body = resp.text[:300]
            except Exception:
                pass
            raise RuntimeError(
                f"调用向量模型 {model} 的 {base_url}/embeddings 失败：{e}。{body} "
                "请检查 EMBED_BASE_URL/EMBED_API_KEY/EMBED_MODEL，或临时清空这三项目用本地哈希。"
            ) from e
    return [_local_embed(t, settings.kb_embedding_dim) for t in texts], settings.kb_embedding_model


def embed_query(text: str) -> tuple[list[float], str]:
    vectors, model = embed_texts([text])
    return vectors[0], model


def to_pgvector(vec: list[float]) -> str:
    """转 pgvector 字面量 '[0.1,0.2,...]'（仅原生 SQL 查询参数用）。"""
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"
