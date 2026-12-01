import json
import os
import time

from ..types import LLMResponse, ToolCall

# Chat models that reject `reasoning_effort` (e.g. gpt-4.1). Reasoning models such as
# gpt-6.2-sol and gpt-6.1-terra can request reasoning_effort low / medium / high.
_NON_REASONING_PREFIXES = ("gpt-4", "gpt-3.5")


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


def accepts_reasoning_effort(model):
    return not (model or "").lower().removeprefix("openai/").startswith(_NON_REASONING_PREFIXES)


async def complete(client, request, timeout_s):
    deadline = time.monotonic() + timeout_s
    provider = request.provider
    payload = {"model": request.model, "messages": [_message(m) for m in request.messages]}
    if provider == "openai":
        base = os.getenv("LLM_BASE_URL") or "https://api.openai.com/v1"
        key = os.getenv("OPENAI_API_KEY")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        payload["max_completion_tokens"] = request.max_tokens
        effort = request.reasoning_effort if accepts_reasoning_effort(request.model) else None
        if effort:
            payload["reasoning_effort"] = effort
        else:
            payload["temperature"] = request.temperature
        if request.service_tier:
            payload["service_tier"] = request.service_tier
    else:
        ports = {"ollama": 11434, "vllm": 8000, "mlx": 8080}
        base = os.getenv(f"{provider.upper()}_BASE_URL") or f"http://host.docker.internal:{ports[provider]}"
        headers = {}
        payload.update(max_tokens=request.max_tokens, temperature=request.temperature)
    if request.tools:
        payload["tools"] = [{"type": "function", "function": {
            "name": t.name, "description": t.description, "parameters": t.parameters}}
            for t in request.tools]
    url = base.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions" if url.endswith("/v1") else "/v1/chat/completions"
    res = await client.post(url, json=payload, headers=headers, timeout=timeout_s, follow_redirects=False)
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
            res = await client.post(url, json=payload, headers=headers, timeout=remaining,
                                    follow_redirects=False)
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
