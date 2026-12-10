"""B2 知识库业务服务：入库治理 + 检索拒答 + 审计。

纪律：
- 每条写操作同事务写 audit_events（证据链原子性）。
- 未脱敏（masked=false）或非 active 的块禁止进入检索。
- 相似度低于阈值 → answerable=false + fallback_to_human，禁止编造。
- 同一 doc_no+source_version+chunk_index 重灌走 UPSERT，幂等。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import text as sqltext
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.config import settings
from app.models import KnowledgeDocument
from app.services.audit import write_audit
from app.services.embedding import embed_query, embed_texts, to_pgvector
from app.services.hybrid import keyword_search, pgroonga_keyword_search, rrf_fuse
from app.services.rerank import rerank as rerank_call
from app.services.textutil import clean, mask, split_chunks


def ingest_document(
    db: Session,
    *,
    tenant_id: int,
    actor_id: int,
    doc_no: str,
    title: str,
    content: str,
    doc_type: str | None = None,
    category: str | None = None,
    source_uri: str | None = None,
    source_version: str = "v1",
    sensitivity: str = "internal",
    similarity_threshold: float | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    threshold = similarity_threshold if similarity_threshold is not None else settings.kb_default_threshold

    # 1) 清洗 → 脱敏（原文不落库）
    cleaned = clean(content)
    masked_text, applied_rules = mask(cleaned)
    # confidential 级别即使无规则命中也强制标记已脱敏策略应用
    if sensitivity == "confidential" and "mask_enforced" not in applied_rules:
        applied_rules.append("mask_enforced")

    # 2) 分块
    chunk_texts = split_chunks(masked_text, settings.kb_chunk_size, settings.kb_chunk_overlap)
    if not chunk_texts:
        from fastapi import HTTPException
        raise HTTPException(422, "清洗后内容为空，无可入库文本")

    # 3) 向量化（同一批次同一模型）
    vectors, model = embed_texts(chunk_texts)

    # 4) UPSERT 落库，幂等
    for idx, (chunk, vec) in enumerate(zip(chunk_texts, vectors)):
        values = dict(
            tenant_id=tenant_id,
            doc_no=doc_no,
            title=title,
            content=None,  # 脱敏后原文不落库，只存 chunk
            doc_type=doc_type,
            category=category,
            source_uri=source_uri,
            source_version=source_version,
            chunk_index=idx,
            chunk_text=chunk,
            embedding=vec,  # pgvector SQLAlchemy Vector 类型直接接收 list[float]
            embedding_model=model,
            embedding_version="1",
            similarity_threshold=threshold,
            sensitivity=sensitivity,
            masked=True,  # 已脱敏才置 true——检索准入硬门槛
            status="active",
        )
        stmt = pg_insert(KnowledgeDocument).values(**values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["tenant_id", "doc_no", "source_version", "chunk_index"],
            set_={
                "title": values["title"],
                "chunk_text": values["chunk_text"],
                "embedding": values["embedding"],
                "embedding_model": values["embedding_model"],
                "embedding_version": values["embedding_version"],
                "similarity_threshold": values["similarity_threshold"],
                "masked": values["masked"],
                "status": values["status"],
                "updated_at": sqltext("now()"),
            },
        )
        db.execute(stmt)

    # 5) 审计
    write_audit(
        db,
        tenant_id=tenant_id,
        action="kb.document.ingest",
        actor_id=actor_id,
        thread_id=doc_no,
        detail={
            "doc_no": doc_no,
            "source_version": source_version,
            "title": title,
            "chunk_count": len(chunk_texts),
            "embedding_model": model,
            "mask_rules_applied": applied_rules,
            "masked": True,
            "sensitivity": sensitivity,
            "threshold": threshold,
        },
        ip=ip,
        user_agent=user_agent,
    )
    db.commit()

    return {
        "doc_no": doc_no,
        "source_version": source_version,
        "title": title,
        "chunks": [
            {"chunk_index": i, "chunk_text": t, "char_count": len(t), "embedded": True}
            for i, t in enumerate(chunk_texts)
        ],
        "chunk_count": len(chunk_texts),
        "embedding_model": model,
        "masked": True,
        "mask_rules_applied": applied_rules,
        "similarity_threshold": threshold,
        "status": "active",
    }


def search_documents(
    db: Session,
    *,
    tenant_id: int,
    actor_id: int,
    query: str,
    top_k: int | None = None,
    threshold: float | None = None,
    category: str | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    k = top_k if top_k is not None else settings.kb_top_k
    th = threshold if threshold is not None else settings.kb_default_threshold
    mode = settings.kb_search_mode  # vector / hybrid

    qvec, model = embed_query(query)
    q_literal = to_pgvector(qvec)

    # 候选池放大：给混合融合与 rerank 留出重塑空间
    candidate_k = max(k * 5, settings.rerank_top_n * 2) if mode == "hybrid" else k

    params: dict[str, Any] = {
        "tid": tenant_id,
        "qvec": q_literal,
        "model": model,
        "top_k": candidate_k,
        "threshold": th if mode == "vector" else -1,  # hybrid 候选阶段不过滤阈值
    }
    cat_clause = ""
    if category:
        cat_clause = " AND category = :category"
        params["category"] = category

    # 向量召回（hybrid 时不过滤阈值，先取候选）
    threshold_clause = "" if mode == "hybrid" else " AND (1 - (embedding <=> CAST(:qvec AS vector))) >= :threshold"
    sql = sqltext(f"""
        SELECT doc_no, title, source_uri, source_version, category,
               chunk_index, chunk_text, (1 - (embedding <=> CAST(:qvec AS vector))) AS similarity
        FROM knowledge_documents
        WHERE tenant_id = :tid
          AND status = 'active'
          AND masked = true
          AND embedding IS NOT NULL
          AND embedding_model = :model
          {cat_clause}
          {threshold_clause}
        ORDER BY embedding <=> CAST(:qvec AS vector)
        LIMIT :top_k
    """)
    rows = db.execute(sql, params).mappings().all()
    # key 唯一标识一个 chunk
    def row_key(r): return f"{r['doc_no']}|{r['source_version']}|{r['chunk_index']}"
    row_map = {row_key(r): r for r in rows}

    engine = "vector"
    rerank_info: dict[str, Any] = {}

    kw_engine_used = ""
    if mode == "hybrid":
        vec_ranked = [row_key(r) for r in rows]
        kw_ranked: list[str] = []

        # 关键词引擎：优先 PGroonga（数据库层真词频），异常自动降级 app-bigram
        if settings.kb_keyword_engine == "pgroonga":
            try:
                kw_hits = pgroonga_keyword_search(
                    db, query, tenant_id=tenant_id, model=model, category=category,
                )
                kw_ranked = [key for key, _ in kw_hits]
                kw_engine_used = "pgroonga"
                # pgroonga 召回的 chunk 可能不在向量候选里，补查文本进 row_map
                missing = [k for k in kw_ranked if k not in row_map]
                if missing:
                    doc_vers = {(k.split("|")[0], k.split("|")[1]) for k in missing}
                    for doc_no, ver in doc_vers:
                        extra = db.execute(
                            sqltext("""
                                SELECT doc_no, title, source_uri, source_version, category,
                                       chunk_index, chunk_text, 0.0 AS similarity
                                FROM knowledge_documents
                                WHERE tenant_id = :tid AND doc_no = :doc
                                  AND source_version = :ver AND status = 'active' AND masked = true
                            """),
                            {"tid": tenant_id, "doc": doc_no, "ver": ver},
                        ).mappings().all()
                        for r in extra:
                            rk = row_key(r)
                            if rk not in row_map:
                                row_map[rk] = r
            except Exception:
                # 扩展未装/索引缺失/查询语法异常 → 降级到应用层 bigram
                # 必须 rollback：PG 在语句失败后会把整个事务标记为 aborted，
                # 不回滚的话后续降级查询会连锁报 InFailedSqlTransaction。
                db.rollback()
                kw_ranked = []
                kw_engine_used = "pgroonga-failed→app-bigram"

        if not kw_ranked:
            # 降级路径（或显式 app-bigram）：拉全库文本做应用层 BM25
            kw_params: dict[str, Any] = {"tid": tenant_id, "model": model}
            kw_cat = " AND category = :category" if category else ""
            if category:
                kw_params["category"] = category
            kw_rows = db.execute(
                sqltext(f"""
                    SELECT doc_no, source_version, chunk_index, chunk_text
                    FROM knowledge_documents
                    WHERE tenant_id = :tid AND status = 'active' AND masked = true
                      AND embedding_model = :model AND chunk_text IS NOT NULL
                      {kw_cat}
                """),
                kw_params,
            ).mappings().all()
            corpus = [
                {"key": f"{r['doc_no']}|{r['source_version']}|{r['chunk_index']}", "text": r["chunk_text"]}
                for r in kw_rows
            ]
            for r in kw_rows:
                rk = f"{r['doc_no']}|{r['source_version']}|{r['chunk_index']}"
                if rk not in row_map:
                    row_map[rk] = r
            kw_ranked = [key for key, _ in keyword_search(query, corpus)]
            kw_engine_used = kw_engine_used or "app-bigram"

        fused = rrf_fuse([
            (vec_ranked, settings.kb_hybrid_weight_vector),
            (kw_ranked, settings.kb_hybrid_weight_keyword),
        ])
        ordered_keys = [key for key, _ in fused][: settings.rerank_top_n]
        engine = f"hybrid-rrf[{kw_engine_used}]"
    else:
        ordered_keys = [row_key(r) for r in rows]

    # rerank 重排（可选；失败降级保留原序）
    scores: dict[str, float] = {key: float(row_map[key]["similarity"]) for key in ordered_keys if key in row_map}
    if settings.rerank_enabled and ordered_keys:
        docs = [row_map[key]["chunk_text"] or "" for key in ordered_keys]
        rr = rerank_call(query, docs)
        if rr:
            for item in rr:
                idx = item["index"]
                if 0 <= idx < len(ordered_keys):
                    scores[ordered_keys[idx]] = item["relevance_score"]
            ordered_keys.sort(key=lambda x: scores.get(x, 0.0), reverse=True)
            engine = f"hybrid-rrf[{kw_engine_used}]+rerank" if mode == "hybrid" else "vector+rerank"
            rerank_info = {"applied": True, "model": settings.rerank_model}
        else:
            rerank_info = {"applied": False, "degraded": True}

    # 准入门槛：rerank 用 relevance 分，否则 hybrid 用向量相似度兜底
    def admitted(key: str) -> bool:
        if settings.rerank_enabled and rerank_info.get("applied"):
            return scores.get(key, 0.0) >= settings.rerank_threshold
        return scores.get(key, 0.0) >= th

    hits = []
    for key in ordered_keys:
        if not admitted(key) or key not in row_map:
            continue
        r = row_map[key]
        hits.append({
            "doc_no": r["doc_no"],
            "title": r["title"],
            "source_uri": r["source_uri"],
            "source_version": r["source_version"],
            "category": r["category"],
            "chunk_index": r["chunk_index"],
            "chunk_text": r["chunk_text"],
            "similarity": round(float(r["similarity"]), 4),  # 原始 cosine，供审计
            "score": round(scores.get(key, 0.0), 4),          # 最终排序分（rrf/rerank）
        })
        if len(hits) >= k:
            break

    answerable = len(hits) > 0
    reason = (
        f"命中 {len(hits)} 条证据（引擎 {engine}），最高分 {hits[0]['score']:.4f}"
        if answerable
        else f"无证据达到准入门槛（引擎 {engine}）——禁止编造，转人工"
    )

    # 命中块更新 retrieval_count（可观测：复用率）
    for h in hits:
        db.execute(
            sqltext("""
                UPDATE knowledge_documents
                SET retrieval_count = retrieval_count + 1
                WHERE tenant_id = :tid AND doc_no = :doc
                  AND source_version = :ver AND chunk_index = :idx
            """),
            {
                "tid": tenant_id,
                "doc": h["doc_no"],
                "ver": h["source_version"],
                "idx": h["chunk_index"],
            },
        )

    audit_detail = {
        "query": query,
        "top_k": k,
        "threshold": th,
        "embedding_model": model,
        "search_engine": engine,
        "keyword_engine": kw_engine_used or None,
        "rerank": rerank_info,
        "hit_count": len(hits),
        "doc_nos": sorted({h["doc_no"] for h in hits}),
        "answerable": answerable,
    }
    write_audit(
        db,
        tenant_id=tenant_id,
        action="kb.search",
        actor_id=actor_id,
        detail=audit_detail,
        ip=ip,
        user_agent=user_agent,
    )
    db.commit()

    return {
        "query": query,
        "answerable": answerable,
        "reason": reason,
        "hits": hits,
        "threshold": th,
        "top_k": k,
        "embedding_model": model,
        "search_engine": engine,
        "rerank": rerank_info,
        "fallback_to_human": not answerable,
        "audit_detail": audit_detail,
    }
