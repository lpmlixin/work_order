"""B2 文本治理：清洗 → 脱敏 → 分块。

纪律（报告 4.3 / 7.3）：
- 未脱敏文档禁止进入检索索引；masked=true 是检索准入的硬门槛。
- 脱敏在本地完成，原文不落库（chunk_text 存脱敏后文本）。
- 规则可审计：每一步应用了哪些 mask_rule 都返回，写进审计 detail。
"""
from __future__ import annotations

import re


# 脱敏规则：(规则名, 正则, 替换为)。顺序敏感：先长后短，避免身份证被手机号规则切碎。
MASK_RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("mask_idcard", re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), "[身份证已脱敏]"),
    ("mask_phone", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "[手机号已脱敏]"),
    ("mask_bankcard", re.compile(r"(?<!\d)\d{16,19}(?!\d)"), "[银行卡已脱敏]"),
    ("mask_email", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[邮箱已脱敏]"),
]


def clean(text: str) -> str:
    """清洗：统一换行、去控制字符、压缩多余空白。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)  # 去控制字符，保留 \n\t
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def mask(text: str) -> tuple[str, list[str]]:
    """按规则脱敏，返回（脱敏文本，应用的规则名列表）。"""
    applied: list[str] = []
    out = text
    for name, pattern, repl in MASK_RULES:
        new, n = pattern.subn(repl, out)
        if n:
            applied.append(name)
            out = new
    return out, applied


def split_chunks(text: str, size: int, overlap: int) -> list[str]:
    """按字符数滑窗分块，优先在段落/句子边界切，带 overlap。"""
    if len(text) <= size:
        return [text] if text else []
    if overlap < 0 or overlap >= size:
        raise ValueError("overlap 必须 >=0 且 < size")
    chunks: list[str] = []
    start = 0
    step = size - overlap
    while start < len(text):
        end = min(start + size, len(text))
        window = text[start:end]
        if end < len(text):
            # 在窗口后 1/3 段找最后一个段落/句号边界，提升语义完整性
            boundary = -1
            for delim in ("\n", "。", "；", ";", "."):
                pos = window.rfind(delim, size // 3)
                if pos > boundary:
                    boundary = pos
            if boundary > 0:
                window = window[: boundary + 1]
                end = start + len(window)
        if window.strip():
            chunks.append(window.strip())
        if end >= len(text):
            break
        start = end - overlap
    return chunks
