"""B2 知识库出入参：入库（清洗→脱敏→分块→向量化）与检索（Top-K + 阈值拒答）。"""
from typing import Any

from pydantic import BaseModel, Field, field_validator


class KnowledgeIngestRequest(BaseModel):
    doc_no: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=255)
    content: str = Field(min_length=1)
    doc_type: str | None = Field(default=None, max_length=32)
    category: str | None = Field(default=None, max_length=64)
    source_uri: str | None = None
    source_version: str = Field(default="v1", max_length=32)
    similarity_threshold: float | None = Field(default=None, ge=0, le=1)
    # 敏感级别：internal / confidential / public；confidential 强制脱敏
    sensitivity: str = Field(default="internal", max_length=16)

    @field_validator("sensitivity")
    @classmethod
    def check_sensitivity(cls, v: str) -> str:
        if v not in {"internal", "confidential", "public"}:
            raise ValueError("sensitivity 必须是 internal/confidential/public 之一")
        return v


class ChunkOut(BaseModel):
    chunk_index: int
    chunk_text: str
    char_count: int
    embedded: bool


class KnowledgeIngestResponse(BaseModel):
    doc_no: str
    source_version: str
    title: str
    chunks: list[ChunkOut]
    chunk_count: int
    embedding_model: str
    masked: bool
    mask_rules_applied: list[str]
    similarity_threshold: float
    status: str


class KnowledgeUploadResponse(KnowledgeIngestResponse):
    """文件上传入库结果：在普通入库结果上补文件侧可核对信息。"""
    filename: str
    file_size: int
    extracted_chars: int
    parse_engine: str


class KnowledgeUpdateRequest(BaseModel):
    """版本更新：doc_no 走路径参数，正文与元信息走 body。"""
    title: str = Field(min_length=1, max_length=255)
    content: str = Field(min_length=1)
    doc_type: str | None = Field(default=None, max_length=32)
    category: str | None = Field(default=None, max_length=64)
    source_uri: str | None = None
    source_version: str = Field(default="v2", max_length=32)
    sensitivity: str = Field(default="internal", max_length=16)
    similarity_threshold: float | None = Field(default=None, ge=0, le=1)

    @field_validator("sensitivity")
    @classmethod
    def check_sensitivity(cls, v: str) -> str:
        if v not in {"internal", "confidential", "public"}:
            raise ValueError("sensitivity 必须是 internal/confidential/public 之一")
        return v


class KnowledgeStatusRequest(BaseModel):
    """停用/启用：可只作用于某个版本，不传则整份文档。"""
    source_version: str | None = Field(default=None, max_length=32)
    reason: str | None = Field(default=None, max_length=300)


class KnowledgeSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1000)
    top_k: int | None = Field(default=None, ge=1, le=50)
    threshold: float | None = Field(default=None, ge=0, le=1)
    category: str | None = Field(default=None, max_length=64)


class SearchHit(BaseModel):
    doc_no: str
    title: str
    source_uri: str | None = None
    source_version: str | None = None
    category: str | None = None
    chunk_index: int
    chunk_text: str
    similarity: float
    score: float | None = None  # 最终排序分（RRF/rerank），vector 模式≈similarity


class KnowledgeSearchResponse(BaseModel):
    query: str
    answerable: bool
    reason: str
    hits: list[SearchHit]
    threshold: float
    top_k: int
    embedding_model: str
    search_engine: str = "vector"
    rerank: dict[str, Any] = {}
    # 被阈值拒答时，转人工提示（报告红线：低相似度禁止编造）
    fallback_to_human: bool
    audit_detail: dict[str, Any]
