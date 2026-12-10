"""B3 LLM 客户端：httpx 直连 OpenAI 兼容端点，JSON 结构化输出。

纪律：
- 不引入新依赖（httpx 已在 requirements）；密钥只从 settings 读，不硬编码。
- 超时/重试有上限；失败返回 None 由上层降级，不抛异常打断图执行。
- 每次调用返回 (内容 dict, 元信息)——元信息写审计，便于归因与成本核算。
"""
from __future__ import annotations

import time
from typing import Any

import httpx

from app.config import settings

DEFAULT_TIMEOUT = 20.0
DEFAULT_RETRY = 1


def effective_model() -> str:
    """B3 专用模型，留空回退生产 LLM_MODEL。"""
    return settings.agent_model or settings.llm_model


def llm_available() -> bool:
    return bool(settings.llm_base_url and settings.llm_api_key and effective_model())


def llm_json(
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.2,
    timeout: float | None = None,
    retry: int | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """调用 chat/completions，要求返回 JSON object。

    返回 (parsed_json, meta)。失败时 parsed_json=None，meta 带 error/degraded 标记。
    """
    meta: dict[str, Any] = {
        "model": effective_model(),
        "attempts": 0,
        "degraded": False,
    }
    if not llm_available():
        meta.update(error="LLM 未配置（LLM_BASE_URL/API_KEY/MODEL 有空值）", degraded=True)
        return None, meta

    url = settings.llm_base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.llm_api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": effective_model(),
        "messages": messages,
        "temperature": temperature,
        "response_format": {"type": "json_object"},
    }
    attempts = DEFAULT_RETRY if retry is None else retry
    last_error = ""
    t0 = time.monotonic()

    for i in range(attempts + 1):
        meta["attempts"] = i + 1
        try:
            with httpx.Client(timeout=timeout or DEFAULT_TIMEOUT) as client:
                resp = client.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                last_error = f"HTTP {resp.status_code}: {resp.text[:160]}"
                continue
            body = resp.json()
            content = body["choices"][0]["message"]["content"]
            # qwen 系列偶尔把 JSON 包在 ```json 代码块里，剥掉再解析
            text = content.strip()
            if text.startswith("```"):
                text = text.split("```", 2)[1]
                if text.lstrip().startswith("json"):
                    text = text.lstrip()[4:]
            import json
            parsed = json.loads(text)
            if not isinstance(parsed, dict):
                last_error = "LLM 返回非 JSON object"
                continue
            meta.update(
                latency_ms=int((time.monotonic() - t0) * 1000),
                usage=body.get("usage", {}),
            )
            return parsed, meta
        except Exception as e:  # noqa: BLE001 - 降级路径需吞掉所有异常
            last_error = f"{type(e).__name__}: {str(e)[:160]}"
            continue

    meta.update(
        error=last_error or "LLM 调用失败",
        latency_ms=int((time.monotonic() - t0) * 1000),
        degraded=True,
    )
    return None, meta
