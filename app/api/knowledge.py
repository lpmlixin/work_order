"""B2 知识库接口：文档入库（清洗→脱敏→分块→向量化）+ 检索 + 文档治理。

文档治理包含：文件上传、清单、详情、版本更新（旧版软停用）、停用/启用（不物理删除）。
所有写操作都走 services 层写审计，前端列表与悬浮助手复用同一批接口。
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path as FilePath

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy import text as sqltext

from app.deps import CurrentUser, require_permission
from app.db import get_db
from app.schemas.knowledge import (
    KnowledgeIngestRequest,
    KnowledgeIngestResponse,
    KnowledgeSearchRequest,
    KnowledgeSearchResponse,
    KnowledgeStatusRequest,
    KnowledgeUpdateRequest,
    KnowledgeUploadResponse,
)
from app.services.audit import write_audit
from app.services.docparse import FileTooLarge, UnsupportedFile, extract_text
from app.services.knowledge import ingest_document, search_documents

router = APIRouter(prefix="/kb", tags=["知识库"])


def _ctx(request: Request):
    return (
        request.client.host if request.client else None,
        request.headers.get("user-agent"),
    )


@router.post("/documents", response_model=KnowledgeIngestResponse, status_code=201)
def ingest(
    payload: KnowledgeIngestRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("knowledge:edit")),
    db=Depends(get_db),
):
    ip, ua = _ctx(request)
    return ingest_document(
        db,
        tenant_id=user.tenant_id,
        actor_id=user.id,
        doc_no=payload.doc_no,
        title=payload.title,
        content=payload.content,
        doc_type=payload.doc_type,
        category=payload.category,
        source_uri=payload.source_uri,
        source_version=payload.source_version,
        sensitivity=payload.sensitivity,
        similarity_threshold=payload.similarity_threshold,
        ip=ip,
        user_agent=ua,
    )


@router.post("/documents/upload", response_model=KnowledgeUploadResponse, status_code=201)
def upload_document(
    request: Request,
    file: UploadFile = File(...),
    doc_no: str | None = Form(default=None),
    title: str | None = Form(default=None),
    doc_type: str | None = Form(default=None),
    category: str | None = Form(default=None),
    source_version: str | None = Form(default=None),
    sensitivity: str = Form(default="internal"),
    similarity_threshold: float | None = Form(default=None),
    user: CurrentUser = Depends(require_permission("knowledge:edit")),
    db=Depends(get_db),
):
    """上传文件入库：txt / md / csv / json / docx / pdf，最大 5 MB。

    解析后复用 ingest_document 的清洗→脱敏→分块→向量化链路，
    所以上传与粘贴入库的治理口径完全一致；doc_no 不填则由文件名+内容摘要生成。
    """
    ip, ua = _ctx(request)
    raw = file.file.read()
    name = file.filename or "document"
    stem = FilePath(name).stem
    try:
        text, engine = extract_text(name, raw)
    except UnsupportedFile as e:
        raise HTTPException(422, str(e))
    except FileTooLarge as e:
        raise HTTPException(413, str(e))
    if not text.strip():
        raise HTTPException(422, "文件解析后没有可入库的文字（扫描版 PDF 需先做 OCR）")

    final_doc_no = (doc_no or "").strip()
    if not final_doc_no:
        slug = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_-]+", "-", stem).strip("-")[:24] or "document"
        digest = hashlib.md5(raw).hexdigest()[:8]
        final_doc_no = f"KB-FILE-{slug}-{digest}"

    result = ingest_document(
        db,
        tenant_id=user.tenant_id,
        actor_id=user.id,
        doc_no=final_doc_no,
        title=(title or stem).strip(),
        content=text,
        doc_type=doc_type,
        category=category,
        source_uri=f"upload://{name}",
        source_version=source_version or "v1",
        sensitivity=sensitivity,
        similarity_threshold=similarity_threshold,
        ip=ip,
        user_agent=ua,
    )
    return {
        **result,
        "filename": name,
        "file_size": len(raw),
        "extracted_chars": len(text),
        "parse_engine": engine,
    }


@router.get("/documents")
def list_documents(
    keyword: str | None = None,
    category: str | None = None,
    user: CurrentUser = Depends(require_permission("knowledge:view")),
    db=Depends(get_db),
):
    """已入库文档清单（按 doc_no 聚合，含版本、分块数与最新更新时间）。

    没有这个视图，运营只能盲入不能核对，等于无法治理知识库。
    """
    sql = """
        SELECT doc_no, max(title) AS title, max(category) AS category,
               max(doc_type) AS doc_type, max(source_version) AS source_version,
               max(sensitivity) AS sensitivity, max(source_uri) AS source_uri,
               count(*) AS chunks,
               count(*) FILTER (WHERE status = 'active') AS active_chunks,
               count(DISTINCT source_version) AS versions,
               bool_or(status = 'active') AS has_active,
               sum(retrieval_count) AS retrievals, max(updated_at) AS updated_at,
               bool_or(masked) AS masked
        FROM knowledge_documents
        WHERE tenant_id = :tid {extra}
        GROUP BY doc_no
        ORDER BY max(updated_at) DESC
        LIMIT 200
    """
    extra, params = "", {"tid": user.tenant_id}
    if keyword:
        extra += " AND (doc_no ILIKE :kw OR title ILIKE :kw)"
        params["kw"] = f"%{keyword}%"
    if category:
        extra += " AND category = :cat"
        params["cat"] = category
    rows = db.execute(sqltext(sql.format(extra=extra)), params).mappings().all()
    return {
        "total": len(rows),
        "items": [
            {
                **dict(r),
                "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
                "retrievals": int(r["retrievals"] or 0),
                "active_chunks": int(r["active_chunks"] or 0),
                "versions": int(r["versions"] or 0),
                "has_active": bool(r["has_active"]),
                "masked": bool(r["masked"]),
            }
            for r in rows
        ],
    }


@router.get("/documents/{doc_no}")
def document_detail(
    doc_no: str,
    user: CurrentUser = Depends(require_permission("knowledge:view")),
    db=Depends(get_db),
):
    """文档详情：版本清单 + 分块预览，供更新前核对原文片段。"""
    rows = db.execute(
        sqltext("""
            SELECT source_version, chunk_index, chunk_text, status, sensitivity,
                   masked, retrieval_count, updated_at, source_uri, doc_type,
                   category, title
            FROM knowledge_documents
            WHERE tenant_id = :tid AND doc_no = :doc
            ORDER BY source_version DESC, chunk_index ASC
        """),
        {"tid": user.tenant_id, "doc": doc_no},
    ).mappings().all()
    if not rows:
        raise HTTPException(404, f"文档 {doc_no} 不存在")

    versions: dict[str, dict] = {}
    for r in rows:
        v = r["source_version"] or "-"
        item = versions.setdefault(v, {
            "source_version": v,
            "status": r["status"],
            "sensitivity": r["sensitivity"],
            "masked": bool(r["masked"]),
            "source_uri": r["source_uri"],
            "chunks": 0,
            "retrievals": 0,
            "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
        })
        item["chunks"] += 1
        item["retrievals"] += int(r["retrieval_count"] or 0)

    return {
        "doc_no": doc_no,
        "title": rows[0]["title"],
        "category": rows[0]["category"],
        "doc_type": rows[0]["doc_type"],
        "version_count": len(versions),
        "chunk_total": len(rows),
        "versions": list(versions.values()),
        "chunks": [
            {
                "source_version": r["source_version"],
                "chunk_index": r["chunk_index"],
                "chunk_text": r["chunk_text"],
                "status": r["status"],
            }
            for r in rows[:40]
        ],
    }


@router.post("/documents/{doc_no}/update", response_model=KnowledgeIngestResponse)
def update_document(
    doc_no: str,
    payload: KnowledgeUpdateRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("knowledge:edit")),
    db=Depends(get_db),
):
    """版本更新：新版本入库后把同 doc_no 的旧版本软停用（不物理删除）。

    检索只认 status='active'，所以旧版立刻退出召回；更新历史仍可查、可回滚。
    """
    ip, ua = _ctx(request)
    exists = db.execute(
        sqltext("SELECT 1 FROM knowledge_documents WHERE tenant_id=:tid AND doc_no=:doc LIMIT 1"),
        {"tid": user.tenant_id, "doc": doc_no},
    ).first()
    if not exists:
        raise HTTPException(404, f"文档 {doc_no} 不存在，请先用「文档入库/上传」创建")

    result = ingest_document(
        db,
        tenant_id=user.tenant_id,
        actor_id=user.id,
        doc_no=doc_no,
        title=payload.title,
        content=payload.content,
        doc_type=payload.doc_type,
        category=payload.category,
        source_uri=payload.source_uri,
        source_version=payload.source_version,
        sensitivity=payload.sensitivity,
        similarity_threshold=payload.similarity_threshold,
        ip=ip,
        user_agent=ua,
    )
    old = db.execute(
        sqltext("""
            UPDATE knowledge_documents
            SET status = 'inactive', updated_at = now()
            WHERE tenant_id = :tid AND doc_no = :doc
              AND source_version != :ver AND status = 'active'
        """),
        {"tid": user.tenant_id, "doc": doc_no, "ver": payload.source_version},
    ).rowcount
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action="kb.document.update",
        actor_id=user.id,
        thread_id=doc_no,
        detail={
            "doc_no": doc_no,
            "source_version": payload.source_version,
            "title": payload.title,
            "chunk_count": result["chunk_count"],
            "deactivated_old_chunks": int(old or 0),
        },
        ip=ip,
        user_agent=ua,
    )
    db.commit()
    return result


def _set_status(
    db,
    *,
    doc_no: str,
    status: str,
    version: str | None,
    reason: str | None,
    user: CurrentUser,
    ip: str | None,
    ua: str | None,
) -> dict:
    where = "tenant_id = :tid AND doc_no = :doc"
    params: dict = {"tid": user.tenant_id, "doc": doc_no}
    if version:
        where += " AND source_version = :ver"
        params["ver"] = version
    affected = db.execute(
        sqltext(f"SELECT count(*) FROM knowledge_documents WHERE {where}"), params
    ).scalar() or 0
    if not affected:
        raise HTTPException(404, f"文档 {doc_no} 没有可{'启用' if status == 'active' else '停用'}的版本")
    db.execute(
        sqltext(f"UPDATE knowledge_documents SET status = :st, updated_at = now() WHERE {where}"),
        {**params, "st": status},
    )
    write_audit(
        db,
        tenant_id=user.tenant_id,
        action=f"kb.document.{status}",
        actor_id=user.id,
        thread_id=doc_no,
        detail={"doc_no": doc_no, "source_version": version, "status": status,
                "reason": reason, "affected_chunks": int(affected)},
        ip=ip,
        user_agent=ua,
    )
    db.commit()
    return {"doc_no": doc_no, "status": status, "source_version": version,
            "affected_chunks": int(affected)}


@router.post("/documents/{doc_no}/deactivate")
def deactivate_document(
    doc_no: str,
    payload: KnowledgeStatusRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("knowledge:edit")),
    db=Depends(get_db),
):
    """停用文档/版本：只改 status，不删数据，随时可恢复。"""
    ip, ua = _ctx(request)
    return _set_status(db, doc_no=doc_no, status="inactive",
                       version=payload.source_version, reason=payload.reason,
                       user=user, ip=ip, ua=ua)


@router.post("/documents/{doc_no}/activate")
def activate_document(
    doc_no: str,
    payload: KnowledgeStatusRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("knowledge:edit")),
    db=Depends(get_db),
):
    ip, ua = _ctx(request)
    return _set_status(db, doc_no=doc_no, status="active",
                       version=payload.source_version, reason=payload.reason,
                       user=user, ip=ip, ua=ua)


@router.post("/search", response_model=KnowledgeSearchResponse)
def search(
    payload: KnowledgeSearchRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("knowledge:view")),
    db=Depends(get_db),
):
    ip, ua = _ctx(request)
    return search_documents(
        db,
        tenant_id=user.tenant_id,
        actor_id=user.id,
        query=payload.query,
        top_k=payload.top_k,
        threshold=payload.threshold,
        category=payload.category,
        ip=ip,
        user_agent=ua,
    )
