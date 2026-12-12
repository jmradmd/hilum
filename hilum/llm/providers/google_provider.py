import json
import os
from urllib.parse import quote

from ..egress import post_checked
from ..types import LLMResponse, ToolCall


def _image_parts(m):
    return [{"inlineData": {"mimeType": img.media_type, "data": img.data_b64}} for img in m.images]


async def complete(client, request, timeout_s, *, post=post_checked):
    contents, system, names = [], [], {}
    for m in request.messages:
        if m.role == "system":
            system.append({"text": m.content})
            continue
        role = "model" if m.role == "assistant" else "user"
        if m.role == "tool":
            name = names[m.tool_call_id]
            if m.name and m.name != name:
                raise ValueError("mismatched function response name")
            try:
                result = json.loads(m.content)
            except ValueError:
                result = m.content
            parts = [{"functionResponse": {"id": m.tool_call_id, "name": name,
                      "response": result if isinstance(result, dict) else {"result": result}}}]
            parts.extend(_image_parts(m))
        else:
            parts = _image_parts(m)
            if m.content:
                parts.append({"text": m.content})
            for c in m.tool_calls:
                names[c.id] = c.name
                part = {"functionCall": {"id": c.id, "name": c.name, "args": c.arguments}}
                if c.thought_signature is not None:
                    part["thoughtSignature"] = c.thought_signature
                parts.append(part)
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})
    payload = {"contents": contents, "generationConfig": {"temperature": request.temperature,
                                                           "maxOutputTokens": request.max_tokens}}
    if system:
        payload["systemInstruction"] = {"parts": system}
    if request.tools:
        payload["tools"] = [{"functionDeclarations": [
            {"name": t.name, "description": t.description, "parametersJsonSchema": t.parameters}
            for t in request.tools]}]
    model = quote(request.model.removeprefix("models/"), safe="")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY", "")
    res = await post(client, "gemini", url, headers={"x-goog-api-key": key}, json=payload, timeout=timeout_s)
    res.raise_for_status()
    data = res.json()
    candidate = data["candidates"][0]
    calls, texts = [], []
    for index, part in enumerate(candidate["content"]["parts"]):
        if "functionCall" in part:
            c = part["functionCall"]
            call_id = c.get("id") or f"gemini-{len(request.messages)}-{index}"
            calls.append(ToolCall(call_id, c["name"], c.get("args", {}), part.get("thoughtSignature")))
        elif "text" in part and not part.get("thought"):
            texts.append(part["text"])
    finish = candidate.get("finishReason")
    # Gemini reports truncation as MAX_TOKENS; use the shared lowercase spelling. Other values pass through.
    if isinstance(finish, str) and finish.strip().upper() == "MAX_TOKENS":
        finish = "max_tokens"
    return LLMResponse("".join(texts), calls, "gemini", data.get("modelVersion") or request.model,
                       0, data.get("usageMetadata", {}), finish)
