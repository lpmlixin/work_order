"""知识库文件解析：txt / md / csv / json / docx / pdf → 纯文本。

只做「取出文字」，清洗、脱敏、分块、向量化仍由 services.knowledge.ingest_document 负责，
保证文件上传与粘贴入库走的是同一条治理链路（口径一致、都要审计）。
"""
from __future__ import annotations

import io

MAX_FILE_BYTES = 5 * 1024 * 1024  # 5 MB，base64/ multipart 都不宜再大
ALLOWED_EXT = {".txt", ".md", ".markdown", ".csv", ".json", ".docx", ".pdf"}


class FileTooLarge(ValueError):
    pass


class UnsupportedFile(ValueError):
    pass


def _decode_plain(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def extract_text(filename: str, raw: bytes) -> tuple[str, str]:
    """返回 (文本, 解析引擎)。失败抛 UnsupportedFile / FileTooLarge。"""
    name = str(filename or "").strip()
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    if ext not in ALLOWED_EXT:
        raise UnsupportedFile(
            f"不支持的文件类型 {ext or '(无扩展名)'}，请上传 txt/md/csv/json/docx/pdf"
        )
    if len(raw) > MAX_FILE_BYTES:
        raise FileTooLarge(f"文件超过 {MAX_FILE_BYTES // 1024 // 1024} MB 限制")

    if ext in {".txt", ".md", ".markdown", ".csv", ".json"}:
        return _decode_plain(raw), "plain-text"

    if ext == ".docx":
        from docx import Document

        doc = Document(io.BytesIO(raw))
        parts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
        for table in doc.tables:
            for row in table.rows:
                cells = [c.text.strip() for c in row.cells]
                if any(cells):
                    parts.append("\t".join(cells))
        return "\n".join(parts), "python-docx"

    # .pdf
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(raw))
    pages = [p.extract_text() or "" for p in reader.pages]
    return "\n".join(pages), f"pypdf({len(pages)}页)"
