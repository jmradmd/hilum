import os

from ..egress import post_checked
from ..types import LLMResponse, ToolCall


def _image_blocks(m):
    return [{"type": "image", "source": {"type": "base64", "media_type": img.media_type,
                                          "data": img.data_b64}} for img in m.images]


async def complete(client, request, timeout_s, *, post=post_checked):
    messages = []
    system = []
    for m in request.messages:
        if m.role == "system":
            system.append(m.content)
            continue
        role = "user" if m.role == "tool" else m.role
        if m.role == "tool":
            content = m.content
            if m.images:
                content = _image_blocks(m) + ([{"type": "text", "text": m.content}] if m.content else [])
            blocks = [{"type": "tool_result", "tool_use_id": m.tool_call_id, "content": content}]
        else:
            blocks = _image_blocks(m)
            if m.content:
                blocks.append({"type": "text", "text": m.content})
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
    res = await post(client, "anthropic", "https://api.anthropic.com/v1/messages",
                             headers=headers, json=payload, timeout=timeout_s)
    res.raise_for_status()
    data = res.json()
    blocks = data["content"]
    calls = [ToolCall(b["id"], b["name"], b["input"]) for b in blocks if b["type"] == "tool_use"]
    return LLMResponse("".join(b["text"] for b in blocks if b["type"] == "text"), calls,
                       "anthropic", data.get("model") or request.model, 0, data.get("usage", {}),
                       data.get("stop_reason"))
