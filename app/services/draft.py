"""B3 RAG 起草：复用 B2.3 检索，无依据不生成。

纪律（报告 5.2「无依据不生成」）：
- search_documents 返回 answerable=false → 不调用 LLM，draft 为空，转人工；
- 证据片段带 doc_no/version/similarity/score 一起进 prompt 与回写；
- LLM 失败/输出非法 → draft 为空 + degraded，不编造。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.services.llm import llm_json
from app.services.knowledge import search_documents

SYSTEM_PROMPT = """你是制造业工单方案起草助手。只能使用给定证据片段里的内容，禁止推断或编造。
只输出 JSON object：{
  "summary": "一句话处理结论",
  "steps": ["步骤1", "步骤2"],
  "evidence_refs": ["doc_no|version|chunk_index"],
  "need_human": true/false,
  "open_questions": ["证据不足待人工确认的问题"]
}
若证据不足以给出完整方案，need_human 设 true 并在 open_questions 写明缺什么。"""


def build_prompt(query: str, hits: list[dict[str, Any]]) -> str:
    parts = [f"工单问题：{query}", "", "可用证据片段（仅可引用这些）："]
    for i, h in enumerate(hits, 1):
        ref = f"{h.get('doc_no')}|{h.get('source_version')}|{h.get('chunk_index')}"
        parts.append(
            f"[{i}] ref={ref} score={h.get('score')} similarity={h.get('similarity')}\n"
            f"{h.get('chunk_text', '')[:600]}"
        )
    parts.append("\n请基于以上证据起草方案。证据之外的信息一律写进 open_questions。")
    return "\n".join(parts)


def draft(
    db: Session,
    *,
    tenant_id: int,
    actor_id: int,
    query: str,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """检索 + 起草全流程，返回 draft/evidence/meta。"""
    search = search_documents(
        db, tenant_id=tenant_id, actor_id=actor_id, query=query,
        ip=ip, user_agent=user_agent,
    )
    base = {
        "search_engine": search.get("search_engine"),
        "answerable": search.get("answerable"),
        "reason": search.get("reason"),
        "hit_count": len(search.get("hits", [])),
    }

    # 红线：无证据 → 不调用 LLM，明确拒答
    if not search.get("answerable") or not search.get("hits"):
        return {
            "draft": "", "steps": [], "evidence": [],
            "need_human": True,
            "open_questions": ["知识库无达标证据，禁止生成方案，转人工"],
            "degraded": False, "source": "no_evidence",
            "llm_meta": {}, **base,
        }

    hits = search["hits"]
    # 起草 prompt 带多段证据，比分类重：单独放宽超时（分类仍用默认 20s）
    parsed, meta = llm_json(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_prompt(query, hits)[:6000]},
        ],
        timeout=60.0,
    )
    if parsed is None:
        return {
            "draft": "", "steps": [], "evidence": [],
            "need_human": True,
            "open_questions": [f"LLM 起草失败（{meta.get('error')}），转人工"],
            "degraded": True, "source": "llm_failed",
            "llm_meta": meta, **base,
        }

    evidence = [
        {
            "doc_no": h.get("doc_no"),
            "source_version": h.get("source_version"),
            "chunk_index": h.get("chunk_index"),
            "similarity": h.get("similarity"),
            "score": h.get("score"),
            "search_engine": search.get("search_engine"),
        }
        for h in hits
    ]
    refs = [f"{e['doc_no']}|{e['source_version']}|{e['chunk_index']}" for e in evidence]
    return {
        "draft": str(parsed.get("summary", "")),
        "steps": [str(s) for s in (parsed.get("steps") or [])][:20],
        "evidence": evidence,
        "need_human": bool(parsed.get("need_human", False)),
        "open_questions": [str(q) for q in (parsed.get("open_questions") or [])][:20],
        "evidence_refs": [r for r in (parsed.get("evidence_refs") or []) if r in refs],
        "degraded": False, "source": "llm",
        "llm_meta": meta, **base,
    }
