"""Groq client tối giản (OpenAI-compatible Chat Completions) — dùng httpx, không phụ thuộc SDK."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.core.config import settings


class LLMError(Exception):
    """Lỗi gọi LLM (chưa cấu hình, timeout, HTTP lỗi, phản hồi sai định dạng)."""


@dataclass
class LLMReply:
    content: str
    tool_calls: list[dict] = field(default_factory=list)
    model: str = ""
    latency_ms: float = 0.0
    usage: dict = field(default_factory=dict)

    def json(self) -> dict:
        text = self.content.strip()
        if text.startswith("```"):
            text = text.strip("`")
            text = text[text.find("{"):]
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end < 0:
            raise LLMError("Phản hồi LLM không chứa JSON")
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError as exc:
            raise LLMError(f"JSON không hợp lệ: {exc}") from exc
        if not isinstance(data, dict):
            raise LLMError("JSON phải là object")
        return data


def cap(text: str, n: int) -> str:
    """Cắt chuỗi đầu ra LLM — bỏ qua khi bật STCS_LLM_UNLIMITED."""
    return text if settings.llm_unlimited else text[:n]


def _is_reasoning(model: str) -> bool:
    return model.startswith(("openai/gpt-oss", "qwen/qwen3"))


def _reasoning_effort(model: str) -> str:
    # qwen3 trên Groq chỉ có "none"/"default"; tắt suy luận giảm ~8 lần token đầu ra (gói Free: 1000 token ra/phút)
    return "none" if model.startswith("qwen/qwen3") else "low"


def _error_message(data: Any, fallback: str) -> str:
    """Groq trả {"error": {...}}, Gemini trả [{"error": {...}}]."""
    if isinstance(data, list) and data:
        data = data[0]
    return data.get("error", {}).get("message", fallback) if isinstance(data, dict) else fallback


def is_configured() -> bool:
    return bool(settings.groq_api_key)


async def chat(
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    tools: list[dict] | None = None,
    json_mode: bool = False,
    temperature: float = 0.2,
    max_tokens: int = 900,
    timeout_s: float | None = None,
) -> LLMReply:
    if not is_configured():
        raise LLMError("Chưa cấu hình GEMINI_API_KEY — LLM đang tắt")
    body: dict[str, Any] = {
        "model": model or settings.llm_model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    if _is_reasoning(body["model"]):
        # Model suy luận (gpt-oss, qwen3): giảm độ suy luận để nhanh hơn và chừa đủ token cho phần trả lời
        body["reasoning_effort"] = _reasoning_effort(body["model"])
        # qwen gói Free: 1000 token ra/phút, Groq từ chối max_tokens vượt mức; gpt-oss cần chỗ cho phần suy luận
        body["max_tokens"] = min(max_tokens, 800) if body["reasoning_effort"] == "none" else max(max_tokens, 1200)
    if settings.llm_unlimited:
        body.pop("max_tokens", None)  # để model tự quyết độ dài (tới giới hạn context)
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=timeout_s or settings.llm_timeout_s) as client:
            res = await client.post(
                f"{settings.groq_base_url}/chat/completions",
                headers={"Authorization": f"Bearer {settings.groq_api_key}"},
                json=body,
            )
    except httpx.TimeoutException as exc:
        raise LLMError(f"LLM quá thời gian chờ ({timeout_s or settings.llm_timeout_s:.0f}s)") from exc
    except httpx.HTTPError as exc:
        raise LLMError(f"Không kết nối được LLM: {exc}") from exc
    latency = (time.perf_counter() - t0) * 1000.0
    if res.status_code != 200:
        try:
            msg = _error_message(res.json(), res.text)
        except ValueError:
            msg = res.text
        raise LLMError(f"LLM HTTP {res.status_code}: {msg[:300]}")
    data = res.json()
    try:
        msg = data["choices"][0]["message"]
    except (KeyError, IndexError) as exc:
        raise LLMError("Phản hồi LLM thiếu choices") from exc
    return LLMReply(
        content=msg.get("content") or "",
        tool_calls=msg.get("tool_calls") or [],
        model=data.get("model", body["model"]),
        latency_ms=latency,
        usage=data.get("usage", {}),
    )


async def chat_stream(
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    tools: list[dict] | None = None,
    temperature: float = 0.3,
    max_tokens: int = 1200,
    timeout_s: float = 60,
):
    """Stream Chat Completions (SSE). Sinh ra các sự kiện:
        ("delta", str)            — một mẩu văn bản trả lời
        ("tool_calls", list)      — tool_calls đã ghép đủ (cuối vòng, nếu model gọi tool)
        ("done", {"model", "latency_ms", "content"})
    """
    if not is_configured():
        raise LLMError("Chưa cấu hình GEMINI_API_KEY — LLM đang tắt")
    body: dict[str, Any] = {"model": model or settings.llm_model, "messages": messages,
                            "temperature": temperature, "max_tokens": max_tokens, "stream": True}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if _is_reasoning(body["model"]):
        body["reasoning_effort"] = _reasoning_effort(body["model"])
        # qwen gói Free: 1000 token ra/phút, Groq từ chối max_tokens vượt mức; gpt-oss cần chỗ cho phần suy luận
        body["max_tokens"] = min(max_tokens, 800) if body["reasoning_effort"] == "none" else max(max_tokens, 1200)
    if settings.llm_unlimited:
        body.pop("max_tokens", None)
    t0 = time.perf_counter()
    content: list[str] = []
    calls: dict[int, dict] = {}
    used_model = body["model"]
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_s, connect=10)) as client:
            async with client.stream("POST", f"{settings.groq_base_url}/chat/completions",
                                     headers={"Authorization": f"Bearer {settings.groq_api_key}"}, json=body) as res:
                if res.status_code != 200:
                    raw = (await res.aread()).decode("utf-8", "replace")
                    try:
                        msg = _error_message(json.loads(raw), raw)
                    except ValueError:
                        msg = raw
                    raise LLMError(f"LLM HTTP {res.status_code}: {msg[:300]}")
                async for line in res.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    if chunk.get("error"):
                        raise LLMError(str(chunk["error"].get("message", chunk["error"]))[:300])
                    used_model = chunk.get("model", used_model)
                    for ch in chunk.get("choices", []):
                        delta = ch.get("delta") or {}
                        if delta.get("content"):
                            content.append(delta["content"])
                            yield "delta", delta["content"]
                        for tc in delta.get("tool_calls") or []:
                            # Groq gửi từng mẩu kèm index; Gemini gửi mỗi lệnh gọi trọn vẹn và không có index
                            slot = calls.setdefault(tc["index"] if "index" in tc else len(calls),
                                                    {"id": None, "type": "function", "function": {"name": "", "arguments": ""}})
                            if tc.get("id"):
                                slot["id"] = tc["id"]
                            if tc.get("extra_content"):  # Gemini: thought_signature phải gửi lại ở lượt sau
                                slot["extra_content"] = tc["extra_content"]
                            fn = tc.get("function") or {}
                            slot["function"]["name"] += fn.get("name") or ""
                            slot["function"]["arguments"] += fn.get("arguments") or ""
    except httpx.TimeoutException as exc:
        raise LLMError(f"LLM quá thời gian chờ ({timeout_s:.0f}s)") from exc
    except httpx.HTTPError as exc:
        raise LLMError(f"Không kết nối được LLM: {exc}") from exc
    if calls:
        yield "tool_calls", [calls[i] for i in sorted(calls)]
    yield "done", {"model": used_model, "latency_ms": (time.perf_counter() - t0) * 1000.0, "content": "".join(content)}
