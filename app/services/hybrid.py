"""关键词召回双引擎：应用层 n-gram（零依赖）+ 数据库层 PGroonga（真词频权重）。

- app-bigram：早期 PostgreSQL 无中文分词器时的降级方案，纯 Python 简化 BM25。
- pgroonga  ：B2.3 起默认。用 TokenBigram 分词 + Groonga 词频打分（pgroonga_score），
              数据库层过滤 tenant/model，与向量召回做 RRF 融合。扩展不可用时自动降级到 app-bigram。

query 构造要点：中文无空格，`&@~` 直接传整句会因 TokenBigram AND 全匹配而 0 命中；
必须切成 bigram 后用 OR 连接（AND 组合实测全 0），靠 pgroonga_score 排序取 Top-K。
"""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any, Iterable

from sqlalchemy import text as sqltext
from sqlalchemy.orm import Session

from app.config import settings

_LATIN_RE = re.compile(r"[a-z0-9]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


def ngrams(text: str, n: int | None = None) -> list[str]:
    """中文按 n-gram 切，拉丁/数字按整词切（保留型号/代码）。"""
    n = n or settings.kb_ngram_n
    tokens: list[str] = []
    text = text.lower()
    for cjk in _CJK_RE.findall(text):
        if len(cjk) <= n:
            tokens.append(cjk)
        else:
            tokens.extend(cjk[i : i + n] for i in range(len(cjk) - n + 1))
    tokens.extend(_LATIN_RE.findall(text))
    return tokens


def keyword_search(
    query: str,
    corpus: list[dict],  # [{"key": 唯一键, "text": 文本}, ...]
    top_k: int | None = None,
) -> list[tuple[str, float]]:
    """返回 [(key, score), ...] 按 BM25 分降序，score<=0 的不返回。"""
    top_k = top_k or settings.kb_keyword_top_k
    if not corpus:
        return []
    q_tokens = ngrams(query)
    if not q_tokens:
        return []
    q_set = set(q_tokens)

    # 建索引 + 文档长度
    dfs: Counter[str] = Counter()
    doc_tfs: list[Counter[str]] = []
    doc_keys: list[str] = []
    for d in corpus:
        toks = ngrams(d["text"])
        tf = Counter(toks)
        doc_tfs.append(tf)
        doc_keys.append(d["key"])
        for t in q_set & tf.keys():
            dfs[t] += 1

    n_docs = len(corpus)
    avgdl = sum(sum(tf.values()) for tf in doc_tfs) / n_docs or 1.0
    k1, b = 1.5, 0.75

    scored: list[tuple[str, float]] = []
    for key, tf in zip(doc_keys, doc_tfs):
        dl = sum(tf.values())
        score = 0.0
        for t in q_set:
            tf_t = tf.get(t, 0)
            if not tf_t:
                continue
            df = dfs.get(t, 0)
            idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
            denom = tf_t + k1 * (1 - b + b * dl / avgdl)
            score += idf * (tf_t * (k1 + 1)) / denom
        if score > 0:
            scored.append((key, score))

    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:top_k]


def pgroonga_query(query: str) -> str:
    """把自然语言 query 转成 pgroonga query 语法：bigram/词的 OR 串。

    中文无空格时 `&@~` 会把整句当一个短语，TokenBigram 产生的所有 bigram 需全匹配 → 0 命中；
    用 OR 连接后任一 bigram 命中即可，靠 pgroonga_score 的词频权重排序。
    """
    toks: list[str] = []
    for t in ngrams(query):
        if t not in toks:  # 去重，保留顺序
            toks.append(t)
    return " OR ".join(toks)


def pgroonga_keyword_search(
    db: Session,
    query: str,
    *,
    tenant_id: int,
    model: str,
    category: str | None = None,
    top_k: int | None = None,
) -> list[tuple[str, float]]:
    """数据库层 PGroonga 关键词召回，返回 [(chunk_key, score), ...]。

    - 索引：idx_kb_chunk_pgroonga (chunk_text) USING pgroonga，TokenBigram 分词。
    - 评分：pgroonga_score(tableoid, ctid) —— Groonga 词频/TF 权重（整数，越高越相关）。
    - 安全：tenant_id / status / masked / embedding_model 全部在 SQL 层过滤。
    - 扩展未装或无索引时抛异常，由调用方降级到 app-bigram。
    """
    top_k = top_k or settings.kb_keyword_top_k
    pq = pgroonga_query(query)
    if not pq:
        return []
    params: dict[str, Any] = {
        "tid": tenant_id, "model": model, "q": pq, "top_k": top_k,
    }
    cat_clause = ""
    if category:
        cat_clause = " AND category = :category"
        params["category"] = category
    rows = db.execute(
        sqltext(f"""
            SELECT doc_no, source_version, chunk_index,
                   pgroonga_score(tableoid, ctid) AS kw_score
            FROM knowledge_documents
            WHERE tenant_id = :tid
              AND status = 'active'
              AND masked = true
              AND embedding_model = :model
              AND chunk_text IS NOT NULL
              AND chunk_text &@~ CAST(:q AS text)
              {cat_clause}
            ORDER BY kw_score DESC
            LIMIT :top_k
        """),
        params,
    ).mappings().all()
    return [
        (f"{r['doc_no']}|{r['source_version']}|{r['chunk_index']}", float(r["kw_score"]))
        for r in rows
    ]


def rrf_fuse(
    ranked_lists: Iterable[tuple[list[str], float]],
) -> list[tuple[str, float]]:
    """RRF 融合：rrf_fuse([([key1,key2...], weight), ...]) -> [(key, rrf_score)]。"""
    k = settings.kb_rrf_k
    scores: dict[str, float] = {}
    for keys, weight in ranked_lists:
        for rank, key in enumerate(keys, start=1):
            scores[key] = scores.get(key, 0.0) + weight / (k + rank)
    return sorted(scores.items(), key=lambda x: x[1], reverse=True)
