import hashlib
import json
import os
import time
from urllib.parse import urlsplit

from ..egress import post_checked
from ..types import LLMResponse, ToolCall

# Chat models that reject `reasoning_effort` (e.g. gpt-4.1). Reasoning models such as
# gpt-6.2-sol and gpt-6.1-terra can request reasoning_effort low / medium / high.
_NON_REASONING_PREFIXES = ("gpt-4", "gpt-3.5")
_RESPONSES_TOOL_PREFIXES = ("gpt-6.2-",)
_LOCAL_PORTS = {"ollama": 11434, "vllm": 8000, "mlx": 8080}
_RESPONSES_REQUIRED: set[tuple[str, str, str]] = set()


def local_base_url(provider: str) -> str:
    return os.getenv(f"{provider.upper()}_BASE_URL") or f"http://host.docker.internal:{_LOCAL_PORTS[provider]}"


def _prefers_responses_api(base: str, model: str | None, has_tools: bool) -> bool:
    if not has_tools:
        return False
    mode = os.getenv("LLM_OPENAI_API_MODE", "").strip().lower()
    if mode == "responses":
        return True
    if mode == "chat":
        return False
    if os.getenv("APP_PROFILE", "prod").strip().lower() == "test":
        return False
    normalized = (model or "").lower().removeprefix("openai/")
    return (
        urlsplit(base).hostname == "api.openai.com"
        and normalized.startswith(_RESPONSES_TOOL_PREFIXES)
        and accepts_reasoning_effort(model)
    )


def _content(m):
    if not m.images:
        # Plain string keeps non-vision payloads byte-identical.
        return m.content
    parts = [{"type": "text", "text": m.content}] if m.content else []
    parts.extend({"type": "image_url", "image_url": {
        "url": f"data:{img.media_type};base64,{img.data_b64}", "detail": img.detail}}
        for img in m.images)
    return parts


def _message(m):
    row = {"role": m.role, "content": _content(m)}
    if m.name:
        row["name"] = m.name
    if m.tool_call_id is not None:
        row["tool_call_id"] = m.tool_call_id
    if m.tool_calls:
        row["tool_calls"] = [
            {"id": c.id, "type": "function",
             "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
            for c in m.tool_calls
        ]
    return row


def _responses_input(messages):
    items = []
    for m in messages:
        if m.role == "tool":
            items.append({
                "type": "function_call_output",
                "call_id": m.tool_call_id or "",
                "output": m.content or "",
            })
            continue
        if m.role == "assistant":
            if m.content:
                items.append({"role": "assistant", "content": [{"type": "output_text", "text": m.content}]})
            for c in m.tool_calls:
                items.append({
                    "type": "function_call",
                    "call_id": c.id,
                    "name": c.name,
                    "arguments": json.dumps(c.arguments),
                })
            continue
        if m.images:
            parts = [{"type": "input_text", "text": m.content}] if m.content else []
            parts.extend({
                "type": "input_image",
                "image_url": f"data:{img.media_type};base64,{img.data_b64}",
                "detail": img.detail,
            } for img in m.images)
            items.append({"role": m.role, "content": parts})
        else:
            items.append({"role": m.role, "content": m.content})
    return items


def accepts_reasoning_effort(model):
    return not (model or "").lower().removeprefix("openai/").startswith(_NON_REASONING_PREFIXES)


async def _complete_responses(client, base, headers, request, deadline, post):
    timeout_s = max(deadline - time.monotonic(), 0.05)
    effort = request.reasoning_effort if accepts_reasoning_effort(request.model) else None
    payload = {
        "model": request.model,
        "input": _responses_input(request.messages),
        "max_output_tokens": max(request.max_tokens, 256 if effort else 64),
        "store": False,
    }
    if effort:
        payload["reasoning"] = {"effort": effort}
    else:
        payload["temperature"] = request.temperature
    if request.service_tier:
        payload["service_tier"] = request.service_tier
    if request.tools:
        payload["tools"] = [
            {"type": "function", "name": t.name, "description": t.description, "parameters": t.parameters}
            for t in request.tools
        ]
    url = base.rstrip("/")
    if url.endswith("/chat/completions"):
        url = url.removesuffix("/chat/completions") + "/responses"
    elif not url.endswith("/responses"):
        url += "/responses" if url.endswith("/v1") else "/v1/responses"
    res = await post(client, request.provider, url, json=payload, headers=headers, timeout=timeout_s)
    tier_fallback = False
    if res.status_code == 400:
        retry_tier = payload.get("service_tier") not in (None, "default")
        drop_reasoning = "reasoning" in payload and "reasoning" in res.text.lower()
        remaining = deadline - time.monotonic()
        if remaining > 0 and (retry_tier or drop_reasoning):
            if retry_tier:
                payload["service_tier"] = "default"
                tier_fallback = True
            if drop_reasoning:
                del payload["reasoning"]
                payload["temperature"] = request.temperature
            res = await post(client, request.provider, url, json=payload, headers=headers, timeout=remaining)
    res.raise_for_status()
    data = res.json()
    texts, calls = [], []
    for item in data.get("output") or []:
        if item.get("type") == "function_call":
            calls.append(ToolCall(item["call_id"], item["name"], json.loads(item.get("arguments") or "{}")))
        elif item.get("type") == "message":
            for part in item.get("content") or []:
                if part.get("type") in {"output_text", "text"} and part.get("text"):
                    texts.append(part["text"])
    text = "".join(texts) or (data.get("output_text") or "")
    usage = dict(data.get("usage") or {})
    if data.get("service_tier"):
        usage["service_tier"] = data["service_tier"]
    if tier_fallback:
        usage["service_tier_fallback"] = True
    incomplete = (data.get("incomplete_details") or {}).get("reason")
    if incomplete == "max_output_tokens" and not text and not calls:
        raise ValueError("incomplete empty response")
    # A token-capped reply is truncated even when it carries tool calls; never report it as complete.
    finish = "length" if incomplete == "max_output_tokens" else ("tool_calls" if calls else "stop")
    return LLMResponse(text, calls, "openai", data.get("model") or request.model, 0, usage, finish)


async def complete(client, request, timeout_s, *, post=post_checked):
    deadline = time.monotonic() + timeout_s
    provider = request.provider
    payload = {"model": request.model, "messages": [_message(m) for m in request.messages]}
    cache_key = None
    if provider == "openai":
        base = os.getenv("LLM_BASE_URL") or "https://api.openai.com/v1"
        key = os.getenv("OPENAI_API_KEY")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        key_fp = hashlib.sha256((key or "").encode("utf-8")).hexdigest()[:16]
        has_tools = bool(request.tools) or any(m.tool_calls or m.role == "tool" for m in request.messages)
        cache_key = (base, key_fp, request.model or "")
        if has_tools and (cache_key in _RESPONSES_REQUIRED or _prefers_responses_api(base, request.model, has_tools)):
            return await _complete_responses(client, base, headers, request, deadline, post)
        payload["max_completion_tokens"] = request.max_tokens
        payload["store"] = False
        effort = request.reasoning_effort if accepts_reasoning_effort(request.model) else None
        if effort:
            payload["reasoning_effort"] = effort
        else:
            payload["temperature"] = request.temperature
        if request.service_tier:
            payload["service_tier"] = request.service_tier
    else:
        base = local_base_url(provider)
        headers = {}
        payload.update(max_tokens=request.max_tokens, temperature=request.temperature)
    if request.tools:
        payload["tools"] = [{"type": "function", "function": {
            "name": t.name, "description": t.description, "parameters": t.parameters}}
            for t in request.tools]
    url = base.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions" if url.endswith("/v1") else "/v1/chat/completions"
    res = await post(client, request.provider, url, json=payload, headers=headers, timeout=timeout_s)
    if res.status_code == 400 and provider == "openai" and "/v1/responses" in res.text:
        if cache_key is not None:
            _RESPONSES_REQUIRED.add(cache_key)
        return await _complete_responses(client, base, headers, request, deadline, post)
    tier_fallback = False
    if res.status_code == 400 and provider == "openai":
        retry_tier = payload.get("service_tier") not in (None, "default")
        drop_effort = "reasoning_effort" in payload and "reasoning_effort" in res.text.lower()
        remaining = deadline - time.monotonic()
        if remaining > 0 and (retry_tier or drop_effort):
            if retry_tier:
                payload["service_tier"] = "default"
                tier_fallback = True
            if drop_effort:
                del payload["reasoning_effort"]
            res = await post(client, provider, url, json=payload, headers=headers, timeout=remaining)
    res.raise_for_status()
    data = res.json()
    choice = data["choices"][0]
    message = choice["message"]
    calls = [ToolCall(c["id"], c["function"]["name"], json.loads(c["function"]["arguments"]))
             for c in message.get("tool_calls") or []]
    usage = dict(data.get("usage") or {})
    if data.get("service_tier"):
        usage["service_tier"] = data["service_tier"]
    if tier_fallback:
        usage["service_tier_fallback"] = True
    return LLMResponse(message.get("content") or "", calls, provider, data.get("model") or request.model,
                       0, usage, choice.get("finish_reason"))
