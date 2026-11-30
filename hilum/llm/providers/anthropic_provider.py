import os

from ..types import LLMResponse, ToolCall


async def complete(client, request, timeout_s):
    messages = []
    system = []
    for m in request.messages:
        if m.role == "system":
            system.append(m.content)
            continue
        role = "user" if m.role == "tool" else m.role
        if m.role == "tool":
            blocks = [{"type": "tool_result", "tool_use_id": m.tool_call_id, "content": m.content}]
        else:
            blocks = [{"type": "text", "text": m.content}] if m.content else []
            blocks.extend({"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
                          for c in m.tool_calls)
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})
    payload = {"model": request.model, "messages": messages, "max_tokens": request.max_tokens,
               "temperature": request.temperature}
    if system:
        payload["system"] = "\n".join(system)
    if request.tools:
        payload["tools"] = [{"name": t.name, "description": t.description,
                             "input_schema": t.parameters} for t in request.tools]
    headers = {"anthropic-version": "2023-06-01", "x-api-key": os.getenv("ANTHROPIC_API_KEY", "")}
    res = await client.post("https://api.anthropic.com/v1/messages", headers=headers,
                            json=payload, timeout=timeout_s, follow_redirects=False)
    res.raise_for_status()
    data = res.json()
    blocks = data["content"]
    calls = [ToolCall(b["id"], b["name"], b["input"]) for b in blocks if b["type"] == "tool_use"]
    return LLMResponse("".join(b["text"] for b in blocks if b["type"] == "text"), calls,
                       "anthropic", data.get("model") or request.model, 0, data.get("usage", {}),
                       data.get("stop_reason"))
