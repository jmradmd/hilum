import json
import os

from ..types import LLMResponse, ToolCall


def _message(m):
    row = {"role": m.role, "content": m.content}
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


async def complete(client, request, timeout_s):
    provider = request.provider
    payload = {"model": request.model, "messages": [_message(m) for m in request.messages]}
    if provider == "openai":
        base = os.getenv("LLM_BASE_URL") or "https://api.openai.com/v1"
        key = os.getenv("OPENAI_API_KEY")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        payload["max_completion_tokens"] = request.max_tokens
        for field in ("reasoning_effort", "service_tier"):
            if value := getattr(request, field):
                payload[field] = value
        if not request.reasoning_effort:
            payload["temperature"] = request.temperature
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
    res.raise_for_status()
    data = res.json()
    choice = data["choices"][0]
    message = choice["message"]
    calls = [ToolCall(c["id"], c["function"]["name"], json.loads(c["function"]["arguments"]))
             for c in message.get("tool_calls") or []]
    usage = dict(data.get("usage") or {})
    if data.get("service_tier"):
        usage["service_tier"] = data["service_tier"]
    return LLMResponse(message.get("content") or "", calls, provider, data.get("model") or request.model,
                       0, usage, choice.get("finish_reason"))
