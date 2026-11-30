"""Multi-provider LLM client (Groq / Google Gemini AI Studio & Vertex AI Express / Ollama / vLLM) — dùng httpx."""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx

from app.core.config import settings

GROQ_DEFAULT_URL = "https://api.groq.com/openai/v1"
GEMINI_AISTUDIO_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"
GEMINI_VERTEX_EXPRESS_MODELS_URL = "https://aiplatform.googleapis.com/v1/publishers/google/models"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"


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


def _is_local_url(url: str) -> bool:
    if not url:
        return False
    host = (urlparse(url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1", "0.0.0.0", "host.docker.internal"} or host.startswith(
        ("192.168.", "10.")
    )


def _async_http_client(ep: dict[str, Any], timeout: float | httpx.Timeout) -> httpx.AsyncClient:
    """Tạo AsyncClient có tự động thử lại kết nối TCP 1 lần khi mạng chập chờn hoặc fallback IPv6/IPv4."""
    return httpx.AsyncClient(timeout=timeout, transport=httpx.AsyncHTTPTransport(retries=1))
# Bộ nhớ đệm tự động ghi nhận endpoint Gemini nào hoạt động với từng khoá AQ. (AI Studio vs Vertex Express)
_GEMINI_RESOLVED_URL: dict[str, str] = {}


def _detect_gemini_kind(api_key: str, base_url: str) -> str | None:
    """Nhận diện tự động khoá Google Gemini (`AIza...` hoặc `AQ....` của AI Studio / Vertex Express)."""
    low_url = (base_url or "").lower()
    if "aiplatform.googleapis.com" in low_url and "/endpoints/openapi" not in low_url:
        return "vertex"
    if "generativelanguage.googleapis.com" in low_url and "/openai" not in low_url:
        return "aistudio"
    if api_key.startswith(("AIza", "AQ.")) and "googleapis.com/v1beta/openai" not in low_url:
        # Mặc định ưu tiên Google AI Studio (generativelanguage.googleapis.com) trước;
        # nếu khoá AQ. thuộc Vertex AI Express sẽ tự động fallback sang aiplatform.googleapis.com khi gọi thực tế.
        cached = _GEMINI_RESOLVED_URL.get(api_key[:16])
        if cached == GEMINI_VERTEX_EXPRESS_MODELS_URL:
            return "vertex"
        return "aistudio"
    return None


def _normalize_gemini_model(model: str) -> str:
    m = (model or "").strip()
    if not m or m.startswith(("openai/", "llama", "mixtral", "gemma2-9b", "qwen/")):
        return DEFAULT_GEMINI_MODEL
    for prefix in ("models/", "publishers/google/models/", "google/"):
        if m.startswith(prefix):
            m = m[len(prefix):]
    return m or DEFAULT_GEMINI_MODEL


def _provider_label(url: str, protocol: str = "openai", gemini_kind: str | None = None) -> str:
    if protocol == "gemini":
        return "Gemini (Vertex AI)" if gemini_kind == "vertex" else "Google Gemini"
    low = (url or "").lower()
    if "groq.com" in low:
        return "Groq"
    if "googleapis.com" in low:
        return "Google Gemini"
    if ":11434" in low or "ollama" in low:
        return "Ollama"
    if _is_local_url(url):
        return "Local LLM"
    return "OpenAI API"


def endpoint_info(endpoint: str = "default") -> dict[str, Any]:
    """Trả về thông tin endpoint theo vai trò ('default' cho Supervisor/Report, 'assistant' cho Chatbox)."""
    default_key = settings.gemini_api_key or settings.groq_api_key
    if endpoint == "assistant" and (settings.assistant_base_url or settings.assistant_model or settings.assistant_api_key):
        base_url = (settings.assistant_base_url or settings.groq_base_url).rstrip("/")
        model = settings.assistant_model or settings.llm_model
        raw_key = settings.assistant_api_key or (default_key if not settings.assistant_base_url else "")
    else:
        base_url = settings.groq_base_url.rstrip("/")
        model = settings.llm_model
        raw_key = default_key

    gem_kind = _detect_gemini_kind(raw_key, base_url)
    if gem_kind is not None:
        if base_url == GROQ_DEFAULT_URL or not base_url:
            base_url = GEMINI_VERTEX_EXPRESS_MODELS_URL if gem_kind == "vertex" else GEMINI_AISTUDIO_MODELS_URL
        model = _normalize_gemini_model(model)
        return {
            "protocol": "gemini",
            "provider": _provider_label(base_url, "gemini", gem_kind),
            "base_url": base_url.rstrip("/"),
            "model": model,
            "api_key": raw_key,
            "configured": bool(raw_key),
            "local": False,
        }

    local = _is_local_url(base_url)
    configured = bool(raw_key) or local
    return {
        "protocol": "openai",
        "provider": _provider_label(base_url, "openai"),
        "base_url": base_url,
        "model": model,
        "api_key": raw_key or ("local" if local else ""),
        "configured": configured,
        "local": local,
    }


def is_configured() -> bool:
    return bool(endpoint_info("default")["configured"])


def is_assistant_configured() -> bool:
    return bool(endpoint_info("assistant")["configured"])


# ------------------------------------------------------------------ Bộ chuyển đổi giao thức gốc Google Gemini REST
def _gemini_clean_schema(schema: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "type" in schema:
        out["type"] = str(schema["type"]).upper()
    if "description" in schema:
        out["description"] = schema["description"]
    if "enum" in schema:
        out["enum"] = list(schema["enum"])
    if "properties" in schema and isinstance(schema["properties"], dict):
        props = {k: _gemini_clean_schema(v) for k, v in schema["properties"].items() if isinstance(v, dict)}
        if props:
            out["properties"] = props
    if "items" in schema and isinstance(schema["items"], dict):
        out["items"] = _gemini_clean_schema(schema["items"])
    if "required" in schema and schema["required"]:
        out["required"] = list(schema["required"])
    return out


def _gemini_payload(
    messages: list[dict[str, Any]],
    *,
    tools: list[dict] | None = None,
    json_mode: bool = False,
    temperature: float = 0.2,
    max_tokens: int = 900,
) -> dict[str, Any]:
    sys_parts: list[dict[str, str]] = []
    contents: list[dict[str, Any]] = []
    call_id_to_name: dict[str, str] = {}

    for m in messages:
        role = m.get("role")
        if role == "system":
            if m.get("content"):
                sys_parts.append({"text": str(m["content"])})
            continue

        if role == "user":
            part = {"text": str(m.get("content") or "")}
            if contents and contents[-1]["role"] == "user" and "text" in contents[-1]["parts"][0]:
                contents[-1]["parts"].append(part)
            else:
                contents.append({"role": "user", "parts": [part]})
            continue

        if role == "assistant":
            parts: list[dict[str, Any]] = []
            if m.get("content"):
                parts.append({"text": str(m["content"])})
            for tc in m.get("tool_calls") or []:
                cid = tc.get("id") or ""
                fn = tc.get("function") or {}
                fn_name = fn.get("name") or "tool"
                if cid:
                    call_id_to_name[cid] = fn_name
                try:
                    fn_args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    fn_args = {}
                fc_part: dict[str, Any] = {"functionCall": {"name": fn_name, "args": fn_args}}
                if tc.get("thought_signature"):
                    fc_part["thoughtSignature"] = tc["thought_signature"]
                parts.append(fc_part)
            if parts:
                contents.append({"role": "model", "parts": parts})
            continue

        if role == "tool":
            fn_name = call_id_to_name.get(m.get("tool_call_id") or "", "tool_result")
            raw_content = m.get("content") or "{}"
            try:
                parsed = json.loads(raw_content)
            except json.JSONDecodeError:
                parsed = {"output": str(raw_content)}
            resp_struct = parsed if isinstance(parsed, dict) else {"result": parsed}
            fr_part = {"functionResponse": {"name": fn_name, "response": resp_struct}}
            if contents and contents[-1]["role"] == "user" and "functionResponse" in contents[-1]["parts"][-1]:
                contents[-1]["parts"].append(fr_part)
            else:
                contents.append({"role": "user", "parts": [fr_part]})

    gen_cfg: dict[str, Any] = {"temperature": temperature}
    if not settings.llm_unlimited:
        # Chừa thêm ngân sách token cho các dòng Gemini 2.5+ có bước thinking nội bộ
        gen_cfg["maxOutputTokens"] = max(max_tokens, 2048)
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"

    body: dict[str, Any] = {"contents": contents, "generationConfig": gen_cfg}
    if sys_parts:
        body["systemInstruction"] = {"parts": sys_parts}

    if tools:
        decls: list[dict[str, Any]] = []
        for t in tools:
            fn = t.get("function") or {}
            d: dict[str, Any] = {"name": fn.get("name", ""), "description": fn.get("description", "")}
            params = fn.get("parameters") or {}
            if params.get("properties"):
                d["parameters"] = _gemini_clean_schema(params)
            decls.append(d)
        if decls:
            body["tools"] = [{"functionDeclarations": decls}]
    return body


def _parse_gemini_parts(parts: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for p in parts:
        if p.get("thought") is True and "functionCall" not in p:
            continue
        if p.get("text"):
            texts.append(p["text"])
        if "functionCall" in p:
            fc = p["functionCall"]
            tc: dict[str, Any] = {
                "id": f"call_{uuid.uuid4().hex[:10]}",
                "type": "function",
                "function": {
                    "name": fc.get("name", ""),
                    "arguments": json.dumps(fc.get("args") or {}, ensure_ascii=False),
                },
            }
            if p.get("thoughtSignature"):
                tc["thought_signature"] = p["thoughtSignature"]
            tool_calls.append(tc)
    return "".join(texts), tool_calls


def _gemini_candidate_urls(ep: dict[str, Any]) -> list[str]:
    """Danh sách URL thử tuần tự cho khoá `AQ.` (AI Studio trước -> Vertex Express dự phòng)."""
    primary = ep["base_url"]
    key = ep.get("api_key") or ""
    cached = _GEMINI_RESOLVED_URL.get(key[:16])
    if cached:
        alt = GEMINI_AISTUDIO_MODELS_URL if cached == GEMINI_VERTEX_EXPRESS_MODELS_URL else GEMINI_VERTEX_EXPRESS_MODELS_URL
        return [cached, alt] if key.startswith("AQ.") else [cached]
    if key.startswith("AQ.") and primary in (GEMINI_AISTUDIO_MODELS_URL, GEMINI_VERTEX_EXPRESS_MODELS_URL):
        alt = GEMINI_VERTEX_EXPRESS_MODELS_URL if primary == GEMINI_AISTUDIO_MODELS_URL else GEMINI_AISTUDIO_MODELS_URL
        return [primary, alt]
    return [primary]


async def _chat_gemini(
    ep: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    tools: list[dict] | None = None,
    json_mode: bool = False,
    temperature: float = 0.2,
    max_tokens: int = 900,
    timeout_s: float | None = None,
) -> LLMReply:
    used_model = _normalize_gemini_model(model or ep["model"])
    body = _gemini_payload(messages, tools=tools, json_mode=json_mode, temperature=temperature, max_tokens=max_tokens)
    headers = {"x-goog-api-key": ep["api_key"], "Content-Type": "application/json"}
    eff_timeout = max(timeout_s or settings.llm_timeout_s, 15.0)
    cand_urls = _gemini_candidate_urls(ep)
    t0 = time.perf_counter()
    res: httpx.Response | None = None
    try:
        async with _async_http_client(ep, eff_timeout) as client:
            for idx, base_u in enumerate(cand_urls):
                res = await client.post(f"{base_u}/{used_model}:generateContent", headers=headers, json=body)
                if res.status_code == 200:
                    if ep["api_key"]:
                        _GEMINI_RESOLVED_URL[ep["api_key"][:16]] = base_u
                    break
                if idx + 1 < len(cand_urls) and res.status_code in (400, 401, 403, 404):
                    continue
                break
    except httpx.TimeoutException as exc:
        raise LLMError(f"{ep['provider']} quá thời gian chờ ({eff_timeout:.0f}s)") from exc
    except httpx.HTTPError as exc:
        raise LLMError(f"Không kết nối được {ep['provider']}: {exc}") from exc
    assert res is not None
    latency = (time.perf_counter() - t0) * 1000.0
    if res.status_code != 200:
        try:
            msg = res.json().get("error", {}).get("message", res.text)
        except ValueError:
            msg = res.text
        raise LLMError(f"{ep['provider']} HTTP {res.status_code}: {msg[:300]}")
    data = res.json()
    cands = data.get("candidates") or []
    if not cands:
        raise LLMError(f"Phản hồi {ep['provider']} không có candidates")
    parts = (cands[0].get("content") or {}).get("parts") or []
    text, tool_calls = _parse_gemini_parts(parts)
    return LLMReply(
        content=text,
        tool_calls=tool_calls,
        model=data.get("modelVersion", used_model),
        latency_ms=latency,
        usage=data.get("usageMetadata", {}),
    )


async def _chat_stream_gemini(
    ep: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    tools: list[dict] | None = None,
    temperature: float = 0.3,
    max_tokens: int = 1200,
    timeout_s: float = 60,
):
    used_model = _normalize_gemini_model(model or ep["model"])
    body = _gemini_payload(messages, tools=tools, json_mode=False, temperature=temperature, max_tokens=max_tokens)
    headers = {"x-goog-api-key": ep["api_key"], "Content-Type": "application/json"}
    cand_urls = _gemini_candidate_urls(ep)
    t0 = time.perf_counter()
    content: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    try:
        async with _async_http_client(ep, httpx.Timeout(timeout_s, connect=15)) as client:
            last_err: str | None = None
            for idx, base_u in enumerate(cand_urls):
                url = f"{base_u}/{used_model}:streamGenerateContent?alt=sse"
                async with client.stream("POST", url, headers=headers, json=body) as res:
                    if res.status_code != 200:
                        raw = (await res.aread()).decode("utf-8", "replace")
                        try:
                            msg = json.loads(raw).get("error", {}).get("message", raw)
                        except ValueError:
                            msg = raw
                        last_err = f"{ep['provider']} HTTP {res.status_code}: {msg[:300]}"
                        if idx + 1 < len(cand_urls) and res.status_code in (400, 401, 403, 404):
                            continue
                        raise LLMError(last_err)
                    if ep["api_key"]:
                        _GEMINI_RESOLVED_URL[ep["api_key"][:16]] = base_u
                    async for line in res.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw_chunk = line[5:].strip()
                        if not raw_chunk or raw_chunk == "[DONE]":
                            continue
                        try:
                            chunk = json.loads(raw_chunk)
                        except ValueError:
                            continue
                        if chunk.get("error"):
                            raise LLMError(str(chunk["error"].get("message", chunk["error"]))[:300])
                        if chunk.get("modelVersion"):
                            used_model = chunk["modelVersion"]
                        for cand in chunk.get("candidates") or []:
                            parts = (cand.get("content") or {}).get("parts") or []
                            txt, tcs = _parse_gemini_parts(parts)
                            if txt:
                                content.append(txt)
                                yield "delta", txt
                            if tcs:
                                tool_calls.extend(tcs)
                    break
    except httpx.TimeoutException as exc:
        raise LLMError(f"{ep['provider']} quá thời gian chờ ({timeout_s:.0f}s)") from exc
    except httpx.HTTPError as exc:
        raise LLMError(f"Không kết nối được {ep['provider']}: {exc}") from exc
    if tool_calls:
        yield "tool_calls", tool_calls
    yield "done", {"model": used_model, "latency_ms": (time.perf_counter() - t0) * 1000.0, "content": "".join(content)}


# ------------------------------------------------------------------ Hàm gọi chung (OpenAI / Groq / Ollama / Gemini)
async def chat(
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    tools: list[dict] | None = None,
    json_mode: bool = False,
    temperature: float = 0.2,
    max_tokens: int = 900,
    timeout_s: float | None = None,
    endpoint: str = "default",
) -> LLMReply:
    ep = endpoint_info(endpoint)
    if not ep["configured"]:
        raise LLMError("Chưa cấu hình khoá API (GROQ_API_KEY / GEMINI_API_KEY / Ollama) — LLM đang tắt")
    if ep["protocol"] == "gemini":
        return await _chat_gemini(
            ep, messages, model=model, tools=tools, json_mode=json_mode,
            temperature=temperature, max_tokens=max_tokens, timeout_s=timeout_s,
        )
    body: dict[str, Any] = {
        "model": model or ep["model"],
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
        body["reasoning_effort"] = "low"
        body["max_tokens"] = max(max_tokens, 1200)
    if settings.llm_unlimited:
        body.pop("max_tokens", None)
    t0 = time.perf_counter()
    headers = {"Authorization": f"Bearer {ep['api_key']}"} if ep["api_key"] else {}
    try:
        async with _async_http_client(ep, timeout_s or settings.llm_timeout_s) as client:
            res = await client.post(
                f"{ep['base_url']}/chat/completions",
                headers=headers,
                json=body,
            )
    except httpx.TimeoutException as exc:
        raise LLMError(f"LLM quá thời gian chờ ({timeout_s or settings.llm_timeout_s:.0f}s)") from exc
    except httpx.HTTPError as exc:
        raise LLMError(f"Không kết nối được {ep['provider']}: {exc}") from exc
    latency = (time.perf_counter() - t0) * 1000.0
    if res.status_code != 200:
        try:
            msg = res.json().get("error", {}).get("message", res.text)
        except ValueError:
            msg = res.text
        raise LLMError(f"{ep['provider']} HTTP {res.status_code}: {msg[:300]}")
    data = res.json()
    try:
        msg = data["choices"][0]["message"]
    except (KeyError, IndexError) as exc:
        raise LLMError(f"Phản hồi {ep['provider']} thiếu choices") from exc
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
    endpoint: str = "default",
):
    """Stream Chat Completions / Gemini SSE. Sinh ra các sự kiện ("delta", str), ("tool_calls", list), ("done", dict)."""
    ep = endpoint_info(endpoint)
    if not ep["configured"]:
        raise LLMError("Chưa cấu hình khoá API (GROQ_API_KEY / GEMINI_API_KEY / Ollama) — LLM đang tắt")
    if ep["protocol"] == "gemini":
        async for ev in _chat_stream_gemini(
            ep, messages, model=model, tools=tools, temperature=temperature, max_tokens=max_tokens, timeout_s=timeout_s,
        ):
            yield ev
        return
    body: dict[str, Any] = {"model": model or ep["model"], "messages": messages,
                            "temperature": temperature, "max_tokens": max_tokens, "stream": True}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if _is_reasoning(body["model"]):
        body["reasoning_effort"] = "low"
        body["max_tokens"] = max(max_tokens, 1200)
    if settings.llm_unlimited:
        body.pop("max_tokens", None)
    t0 = time.perf_counter()
    content: list[str] = []
    calls: dict[int, dict] = {}
    used_model = body["model"]
    headers = {"Authorization": f"Bearer {ep['api_key']}"} if ep["api_key"] else {}
    try:
        async with _async_http_client(ep, httpx.Timeout(timeout_s, connect=15)) as client:
            async with client.stream("POST", f"{ep['base_url']}/chat/completions",
                                     headers=headers, json=body) as res:
                if res.status_code != 200:
                    raw = (await res.aread()).decode("utf-8", "replace")
                    try:
                        msg = json.loads(raw).get("error", {}).get("message", raw)
                    except ValueError:
                        msg = raw
                    raise LLMError(f"{ep['provider']} HTTP {res.status_code}: {msg[:300]}")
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
                            slot = calls.setdefault(tc.get("index", 0),
                                                    {"id": None, "type": "function", "function": {"name": "", "arguments": ""}})
                            if tc.get("id"):
                                slot["id"] = tc["id"]
                            fn = tc.get("function") or {}
                            slot["function"]["name"] += fn.get("name") or ""
                            slot["function"]["arguments"] += fn.get("arguments") or ""
    except httpx.TimeoutException as exc:
        raise LLMError(f"LLM quá thời gian chờ ({timeout_s:.0f}s)") from exc
    except httpx.HTTPError as exc:
        raise LLMError(f"Không kết nối được {ep['provider']}: {exc}") from exc
    if calls:
        yield "tool_calls", [calls[i] for i in sorted(calls)]
    yield "done", {"model": used_model, "latency_ms": (time.perf_counter() - t0) * 1000.0, "content": "".join(content)}
