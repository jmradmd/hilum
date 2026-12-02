import asyncio
import base64
import json
import time
from dataclasses import replace

import httpx
import pytest

from hilum.llm import (
    ChaosOfflineError, EgressDeniedError, ImagePart, LLMProviderError, LLMRequest, LLMResponse, LLMRouter,
    LLMTimeoutError, Message, ReplayMissError, ToolCall, ToolSpec, spend,
)
from hilum.llm.egress import check_egress_allowed, parse_allowed_providers
from hilum.llm.providers import openai_compat
from hilum.llm.replay import ReplayStore, request_sha256
from hilum.llm.untrusted import REPLAY_HMAC_DOMAIN_KEY, deterministic_replay_nonce, scrub_volatile_fields

SPEC = ToolSpec("chart", "Lookup a synthetic record", {"type": "object"})
CALL_ID = "d5af8222-b303-4d7a-a66b-6692a878cf06"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for key in ("OPENPACS_PHI_EGRESS_ALLOW", "LLM_CHAOS_OFFLINE", "HILUM_DB_URL",
                "HILUM_REPLAY_RECORD", "LLM_BASE_URL", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "LIVE_LLM_PROVIDER", "LIVE_LLM_MODEL",
                "LLM_SERVICE_TIER", "LLM_REASONING_EFFORT", "AGENT_RUNTIME", "DEMO_MODE",
                "LLM_OPENAI_API_MODE", "OLLAMA_BASE_URL", "VLLM_BASE_URL", "MLX_BASE_URL",
                "LIVE_CALL_BUDGET", "LLM_SPEND_LOG"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_PROFILE", "test")
    spend.reset_for_tests()
    openai_compat._RESPONSES_REQUIRED.clear()


def test_fail_closed(monkeypatch):
    assert parse_allowed_providers() == {"ollama", "vllm", "mlx"}
    for name in ("openai", "anthropic", "gemini", "unknown"):
        with pytest.raises(EgressDeniedError):
            check_egress_allowed(name)
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "")
    with pytest.raises(EgressDeniedError):
        check_egress_allowed("ollama")
    with pytest.raises(EgressDeniedError):
        check_egress_allowed("ollama", set())


@pytest.mark.parametrize(("provider", "google_alias", "vision"), [
    ("ollama", False, False), ("mlx", False, False), ("vllm", False, False), ("openai", False, False),
    ("anthropic", False, False), ("gemini", False, False), ("gemini", True, False),
    ("openai", False, True), ("anthropic", False, True), ("gemini", False, True),
])
async def test_provider_tool_round_trip(provider, google_alias, vision, monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", provider)
    monkeypatch.setenv("GOOGLE_API_KEY" if google_alias else "GEMINI_API_KEY", "test-only")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-only")
    captured = []
    tile = ImagePart("image/jpeg", "dGlsZQ==", {"candidate_id": "D02"}, detail="high")
    caption = "Candidate D02"

    def respond(req):
        payload = json.loads(req.content)
        captured.append(payload)
        first = len(captured) == 1
        if provider == "gemini":
            assert req.headers["x-goog-api-key"] == "test-only"
            assert req.url.path.endswith("/models/synthetic:generateContent")
            assert payload["systemInstruction"]["parts"] == [{"text": "system"}]
            part = {"functionCall": {"id": CALL_ID, "name": "chart", "args": {"n": 1}},
                    "thoughtSignature": "opaque+/="}
            if not first:
                assert payload["contents"][-2]["parts"] == [part]
                parts = [{"functionResponse": {"id": CALL_ID, "name": "chart", "response": {"value": 1}}}]
                if vision:
                    parts.extend([{"inlineData": {"mimeType": "image/jpeg", "data": tile.data_b64}},
                                  {"text": caption}])
                assert payload["contents"][-1] == {"role": "user", "parts": parts}
            data = {"modelVersion": "actual-version", "candidates": [
                {"content": {"parts": [part if first else {"text": "done"}]}, "finishReason": "STOP"}]}
        elif provider == "anthropic":
            assert req.headers["anthropic-version"] == "2023-06-01"
            assert req.headers["x-api-key"] == "test-only"
            assert payload["system"] == "system"
            part = {"type": "tool_use", "id": CALL_ID, "name": "chart", "input": {"n": 1}}
            if not first:
                assert payload["messages"][-2]["content"] == [part]
                blocks = [{"type": "tool_result", "tool_use_id": CALL_ID, "content": '{"value":1}'}]
                if vision:
                    blocks.extend([{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                                "data": tile.data_b64}},
                                   {"type": "text", "text": caption}])
                assert payload["messages"][-1] == {"role": "user", "content": blocks}
            data = {"model": "actual-version", "content": [part if first else {"type": "text", "text": "done"}]}
        else:
            if provider == "openai":
                assert payload["reasoning_effort"] == "low" and payload["service_tier"] == "priority"
            else:
                assert "service_tier" not in payload and "reasoning_effort" not in payload
            part = {"id": CALL_ID, "type": "function", "function": {"name": "chart", "arguments": '{"n": 1}'}}
            if not first:
                messages = payload["messages"]
                if vision:
                    assert messages[-1] == {"role": "user", "content": [
                        {"type": "text", "text": caption},
                        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,dGlsZQ==", "detail": "high"}},
                    ]}
                    messages = messages[:-1]
                assert messages[-2]["tool_calls"] == [part]
                assert messages[-1] == {"role": "tool", "content": '{"value":1}', "tool_call_id": CALL_ID}
                assert "tools" not in payload and "tool_choice" not in payload
            data = {"model": "actual-version", "choices": [
                {"message": {"tool_calls": [part]} if first else {"content": "done"}}]}
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        router = LLMRouter(mode="live", http_client=client)
        assert router.select_model(provider, "synthetic")["selected"]
        req = LLMRequest([Message("system", "system"), Message("user", "lookup")], [SPEC])
        first = await router.complete(req)
        assert first.tool_calls == [ToolCall(CALL_ID, "chart", {"n": 1}, "opaque+/=" if provider == "gemini" else None)]
        messages = [*req.messages, Message("assistant", "", first.tool_calls),
                    Message("tool", '{"value":1}', tool_call_id=CALL_ID)]
        if vision:
            messages.append(Message("user", caption, images=[tile]))
        second = await router.complete(replace(req, messages=messages, tools=[]))
        assert (second.text, second.provider, second.model) == ("done", provider, "actual-version")


@pytest.mark.parametrize(("timeout_s", "deadline_s", "budget"), [(None, None, 8), (15, None, 15), (15, 3, 3)])
async def test_request_budget_reaches_transport(timeout_s, deadline_s, budget, monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    reads = []

    def respond(req):
        reads.append(req.extensions["timeout"]["read"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        router = LLMRouter(mode="live", http_client=client)
        req = LLMRequest([Message("user", "lookup")])
        if timeout_s is not None:
            req = replace(req, timeout_s=timeout_s)
        start = time.monotonic()
        if deadline_s is not None:
            req = replace(req, deadline_monotonic=start + deadline_s)
        await router.complete(req)
        (read_timeout,) = reads
        assert budget - (time.monotonic() - start) <= read_timeout <= budget


@pytest.mark.parametrize("second_status", [200, 400])
async def test_priority_rejected_retries_once_on_default(second_status, monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    payloads = []

    def respond(req):
        payloads.append(json.loads(req.content))
        if len(payloads) == 1 or second_status == 400:
            return httpx.Response(400, json={"error": {"param": "service_tier", "message": "tier unavailable"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "service_tier": "default"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        router = LLMRouter(mode="live", http_client=client)
        req = LLMRequest([Message("user", "lookup")], [SPEC])
        if second_status == 400:
            with pytest.raises(LLMProviderError, match="HTTP 400"):
                await router.complete(req)
        else:
            response = await router.complete(req)
            assert response.text == "ok" and response.usage["service_tier"] == "default"
    first, retry = payloads
    assert first["service_tier"] == "priority"
    assert retry == first | {"service_tier": "default"}


@pytest.mark.parametrize("tier", ["priority", "default"])
async def test_terra_retries_without_rejected_effort(tier, monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    payloads = []

    def respond(req):
        payloads.append(json.loads(req.content))
        if len(payloads) == 1:
            return httpx.Response(400, json={"error": {"param": "reasoning_effort"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        router = LLMRouter(mode="live", http_client=client)
        await router.complete(LLMRequest([Message("user", "lookup")], model="gpt-6.1-terra",
                                         reasoning_effort="medium", service_tier=tier))
    first, retry = payloads
    assert first["service_tier"] == tier and first["reasoning_effort"] == "medium"
    assert retry == {k: v for k, v in first.items() if k != "reasoning_effort"} | {"service_tier": "default"}


def test_agent_runtime_replay_alias(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "local")
    monkeypatch.setenv("AGENT_RUNTIME", " replay ")
    assert LLMRouter().mode == "replay"
    assert LLMRouter(mode="live").mode == "live"


@pytest.mark.parametrize("vision", [False, True])
@pytest.mark.parametrize("terra_succeeds", [False, True])
async def test_sol_fallback_chain(vision, terra_succeeds, monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai,anthropic")
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-only")
    models, timeouts = [], []

    def respond(req):
        payload = json.loads(req.content)
        models.append(payload["model"])
        timeouts.append(req.extensions["timeout"]["read"])
        if payload["model"] == "gpt-6.2-sol":
            raise httpx.ReadTimeout("primary timed out")
        if payload["model"] == "gpt-6.1-terra":
            assert payload["reasoning_effort"] == ("medium" if vision else "low")
            assert payload["service_tier"] == "priority"
            if not terra_succeeds:
                return httpx.Response(503)
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        assert req.url.host == "api.anthropic.com"
        return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        router = LLMRouter(mode="live", http_client=client)
        choices = [(m["provider"], m["model"]) for m in router.list_models()]
        assert choices[choices.index(("openai", "gpt-6.2-sol")) + 1] == ("openai", "gpt-6.1-terra")
        images = [ImagePart("image/png", "dGlsZQ==")] if vision else []
        messages = [Message("user", "lookup", images=images), Message("assistant", "", [ToolCall(CALL_ID, "chart", {})]),
                    Message("tool", "{}", tool_call_id=CALL_ID)]
        result = await router.complete(LLMRequest(messages, [SPEC], reasoning_effort="high", timeout_s=4))
        expected = ["gpt-6.2-sol", "gpt-6.1-terra"] + ([] if terra_succeeds else ["claude-sonnet-4-6"])
        assert models == expected and 4 >= timeouts[0] > timeouts[-1] > 1.5
        assert (result.text, result.provider, result.model) == ("ok", "openai" if terra_succeeds else "anthropic",
                                                               expected[-1])
        selected = next(m for m in router.list_models() if m["selected"])
        assert (selected["served_provider"], selected["served_model"]) == (result.provider, result.model)


@pytest.mark.parametrize(("openai_key", "allow", "timeout", "offline", "expected"), [
    (False, "openai,anthropic", 8, False, ["gpt-6.2-sol", "claude-sonnet-4-6"]),
    (True, "openai", 8, False, ["gpt-6.2-sol", "gpt-6.1-terra"]),
    (True, "openai,anthropic", 1.5, False, ["gpt-6.2-sol"]),
    (True, "openai,anthropic", 8, True, ["gpt-6.2-sol"]),
])
async def test_sol_fallback_guards(openai_key, allow, timeout, offline, expected, monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", allow)
    if openai_key:
        monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-only")
    models = []

    def respond(req):
        models.append(json.loads(req.content)["model"])
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        router = LLMRouter(mode="live", http_client=client, chaos_check=lambda: offline and bool(models))
        with pytest.raises(ChaosOfflineError if offline else LLMProviderError):
            await router.complete(LLMRequest([Message("user", "lookup")], provider="openai", model="gpt-6.2-sol",
                                             timeout_s=timeout))
    assert models == expected


async def test_deadline_chaos_egress_prevent_transport(monkeypatch):
    count = 0

    async def slow(req):
        nonlocal count
        count += 1
        assert 0 < req.extensions["timeout"]["read"] <= .1
        await asyncio.sleep(1)

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
        req = LLMRequest([Message("user", "x")], provider="openai")
        router = LLMRouter(mode="live", http_client=client)
        with pytest.raises(EgressDeniedError):
            await router.complete(req)
        monkeypatch.setenv("LLM_CHAOS_OFFLINE", "1")
        with pytest.raises(ChaosOfflineError):
            await router.complete(req)
        monkeypatch.delenv("LLM_CHAOS_OFFLINE")
        with pytest.raises(ChaosOfflineError):
            await LLMRouter(mode="live", chaos_check=lambda: True, http_client=client).complete(req)
        with pytest.raises(LLMTimeoutError):
            await router.complete(replace(req, deadline_monotonic=time.monotonic() - 1))
        assert count == 0
        monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
        with pytest.raises(LLMTimeoutError):
            await router.complete(replace(req, deadline_monotonic=time.monotonic() + .08))
        assert count == 1


async def test_provider_errors_do_not_expose_response(monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    transport = httpx.MockTransport(lambda r: httpx.Response(403, text="private response"))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(LLMProviderError, match="HTTP 403") as err:
            await LLMRouter(mode="live", http_client=client).complete(LLMRequest([]))
    assert "private response" not in str(err.value)


def test_nonce_and_scrub():
    assert REPLAY_HMAC_DOMAIN_KEY == b"hilum-v2-public-synthetic-replay-hmac-domain-v1"
    token = deterministic_replay_nonce("chart")
    assert len(base64.urlsafe_b64decode(token + "=")) >= 16 and "=" not in token
    assert token == deterministic_replay_nonce("chart") != deterministic_replay_nonce("peer")
    assert scrub_volatile_fields({"data": [CALL_ID.upper(), "at 2026-10-05T12:23:00.345Z"]}) == {
        "data": ["<UUID>", "at <ISO_TS>"]}


async def test_record_replay_multiturn_and_tamper(tmp_path, monkeypatch):
    monkeypatch.setenv("HILUM_REPLAY_RECORD", "1")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "ollama")
    req = LLMRequest([Message("user", "lookup")], [SPEC], cassette_name="hero.dvt-pe")
    call = {"id": CALL_ID, "function": {"name": "chart", "arguments": "{}"}}

    def exchange(r):
        m = json.loads(r.content)["messages"][-1]
        message = {"content": "done"} if m["role"] == "tool" else {"tool_calls": [call]}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
        rec = LLMRouter(mode="local", replay_dir=tmp_path, http_client=client)
        first = await rec.complete(req)
        msg = Message("tool", f"{CALL_ID} at 2026-11-30T12:00:00Z", tool_call_id=CALL_ID)
        follow = replace(req, messages=[*req.messages, Message("assistant", "", first.tool_calls), msg])
        await rec.complete(follow)
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "")
    replay = LLMRouter(mode="replay", replay_dir=tmp_path)
    hit = await replay.complete(replace(req, provider="anthropic", model="another"))
    assert hit.from_replay and hit.tool_calls[0].id == CALL_ID
    volatile = replace(msg, content="e3defe5c-6daa-46e1-9fb0-0068c5aab978 at 2026-01-01T01:55:10.12Z")
    other = replace(follow, messages=[*follow.messages[:-1], volatile], provider="gemini")
    assert request_sha256(other) == request_sha256(follow)
    assert (await replay.complete(other)).text == "done"
    with pytest.raises(ReplayMissError):
        await replay.complete(replace(req, messages=[Message("user", "unseen")]))
    with pytest.raises(ReplayMissError):
        await replay.complete(replace(other, messages=[*other.messages[:-1], replace(msg, tool_call_id="changed")]))
    path = tmp_path / "cassettes/hero.dvt-pe.json"
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ReplayMissError, match="hash mismatch"):
        await replay.complete(req)


def test_replay_keys_and_cassettes_are_pixel_free(tmp_path):
    msg = Message("user", "Inspect candidates")
    req = LLMRequest([msg], cassette_name="tiles")
    # Frozen pre-ImagePart digest, including the absence of an empty images array.
    assert request_sha256(req) == "692a7e58c3a6a1f5c32cd543a87f4765254f87e502cbeb9a763e0c3a5f54bc14"
    tile = ImagePart("image/png", "Y29hcnNl", {"candidate_id": "C01", "frame1": 8})

    def with_tile(image):
        return replace(req, messages=[replace(msg, images=[image])])

    original = with_tile(tile)
    new_pixels = with_tile(replace(tile, data_b64="ZGVuc2U="))
    new_frame = with_tile(replace(tile, descriptor=tile.descriptor | {"frame1": 9}))
    digest = request_sha256(original)
    assert digest == request_sha256(new_pixels)
    assert digest == request_sha256(with_tile(replace(tile, detail="high", media_type="image/jpeg")))
    assert digest != request_sha256(new_frame) and digest != request_sha256(req)
    store = ReplayStore(tmp_path)
    response = LLMResponse("C01", [], "synthetic", "fixture", 0, {"parts": [{"data_b64": tile.data_b64}]})
    store.record(original, response)
    raw = (tmp_path / "cassettes/tiles.json").read_text()
    assert tile.data_b64 not in raw and "data_b64" not in raw
    assert store.replay(new_pixels).text == "C01"
    with pytest.raises(ReplayMissError):
        store.replay(new_frame)


async def test_recorder_updates_allocated_slot_and_preserves_manifest_assets(tmp_path, monkeypatch):
    slot = {"status": "pending", "scenario": "hero.dvt-pe", "preset": "Medication",
            "expected_hops": 0, "path": "cassettes/hero.dvt-pe.medication.json", "sha256": None}
    manifest = {"version": "1.0.0", "wav": [{"path": "wav/example.wav"}], "cassettes": [slot]}
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    req = LLMRequest([Message("user", "synthetic")], cassette_name="hero.dvt-pe.medication")
    response = LLMResponse("synthetic", [], "ollama", "fixture", 0, {})
    store = ReplayStore(tmp_path)
    store.record(req, response)
    updated = json.loads(path.read_text())
    assert updated["wav"] == manifest["wav"] and len(updated["cassettes"]) == 1
    assert updated["cassettes"][0]["preset"] == "Medication" and updated["cassettes"][0]["sha256"]
    assert store.replay(req).from_replay
    monkeypatch.setenv("APP_PROFILE", "prod")
    with pytest.raises(ValueError, match="synthetic recording"):
        store.record(req, response)


async def test_served_tier_and_model_are_provider_metadata(monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    data = {"model": "served-version", "service_tier": "default", "choices": [{"message": {"content": "ok"}}]}
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data))) as c:
        router = LLMRouter(mode="live", http_client=c)
        await router.complete(LLMRequest([Message("user", "synthetic")]))
        selected = next(m for m in router.list_models() if m["selected"])
        assert selected["served_model"] == "served-version" and selected["service_tier"] == "default"
        assert selected["requested_service_tier"] == "priority"


def test_default_live_model_is_gpt_6_2_sol_low_priority_and_auto_selects_sonnet_when_only_anthropic_key(monkeypatch):
    router = LLMRouter(mode="live")
    assert (router.provider, router.model) == ("openai", "gpt-6.2-sol")
    assert router.reasoning_effort == "low"
    assert router.service_tier == "priority"

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-synthetic")
    auto_ant = LLMRouter(mode="live")
    assert (auto_ant.provider, auto_ant.model) == ("anthropic", "claude-sonnet-4-6")

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-synthetic")
    auto_oai = LLMRouter(mode="live")
    assert (auto_oai.provider, auto_oai.model) == ("openai", "gpt-6.2-sol")


async def test_openai_responses_upgrade_for_function_tools_and_vision(monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-responses-test")
    calls = []
    tile = ImagePart("image/png", "dGlsZQ==", {"candidate_id": "C01"}, detail="low")

    def respond(req):
        body = json.loads(req.content)
        calls.append((req.url.path, body))
        if req.url.path.endswith("/chat/completions"):
            return httpx.Response(400, json={"error": {
                "message": "Function tools with reasoning_effort are not supported for gpt-6.2-sol in "
                           "/v1/chat/completions. To use function tools, use /v1/responses.",
                "param": "reasoning_effort",
            }})
        assert req.url.path.endswith("/v1/responses")
        assert body["reasoning"] == {"effort": "low"}
        if len(calls) == 2:
            assert body["service_tier"] == "priority"
            assert body["tools"] == [{"type": "function", "name": "chart",
                                      "description": "Lookup a synthetic record", "parameters": {"type": "object"}}]
            return httpx.Response(200, json={
                "model": "gpt-6.2-sol",
                "service_tier": "fast",
                "output": [{"type": "function_call", "call_id": CALL_ID, "name": "chart", "arguments": '{"n":1}'}],
                "usage": {"total_tokens": 42},
            })
        # Second turn hits /v1/responses directly via cache and exercises vision + tool output items.
        assert body["input"][-2] == {"type": "function_call_output", "call_id": CALL_ID, "output": '{"ok":true}'}
        assert body["input"][-1] == {"role": "user", "content": [
            {"type": "input_text", "text": "Candidate C01"},
            {"type": "input_image", "image_url": "data:image/png;base64,dGlsZQ==", "detail": "low"},
        ]}
        return httpx.Response(200, json={
            "model": "gpt-6.2-sol",
            "service_tier": "fast",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "Slice ready."}]}],
            "usage": {"total_tokens": 55},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        router = LLMRouter(mode="live", http_client=client)
        req1 = LLMRequest([Message("system", "sys"), Message("user", "find")], [SPEC])
        res1 = await router.complete(req1)
        assert res1.tool_calls == [ToolCall(CALL_ID, "chart", {"n": 1})]
        assert res1.usage["service_tier"] == "fast" and res1.raw_finish_reason == "tool_calls"

        msgs2 = [*req1.messages, Message("assistant", "", res1.tool_calls),
                 Message("tool", '{"ok":true}', tool_call_id=CALL_ID),
                 Message("user", "Candidate C01", images=[tile])]
        res2 = await router.complete(replace(req1, messages=msgs2))
        assert res2.text == "Slice ready." and res2.usage["service_tier"] == "fast"
    assert [path for path, _ in calls] == ["/v1/chat/completions", "/v1/responses", "/v1/responses"]


@pytest.mark.parametrize(("profile", "api_mode", "base_url", "expected_paths"), [
    ("demo", None, None, ["/v1/responses"]),
    ("prod", None, None, ["/v1/responses"]),
    ("test", "responses", None, ["/v1/responses"]),
    ("demo", "chat", None, ["/v1/chat/completions", "/v1/responses"]),
    ("demo", None, "https://proxy.example/v1", ["/v1/chat/completions", "/v1/responses"]),
])
async def test_gpt_6_2_sol_tools_direct_responses_and_store_false(
    profile, api_mode, base_url, expected_paths, monkeypatch
):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-direct-responses")
    monkeypatch.setenv("APP_PROFILE", profile)
    if api_mode is not None:
        monkeypatch.setenv("LLM_OPENAI_API_MODE", api_mode)
    if base_url is not None:
        monkeypatch.setenv("LLM_BASE_URL", base_url)
    seen = []

    def respond(req):
        body = json.loads(req.content)
        seen.append((req.url.path, body))
        if req.url.path.endswith("/chat/completions"):
            return httpx.Response(400, json={"error": {"message": "Use /v1/responses"}})
        return httpx.Response(200, json={
            "model": "gpt-6.2-sol",
            "service_tier": "fast",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "Ready."}]}],
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        router = LLMRouter(mode="live", http_client=client)
        res = await router.complete(LLMRequest([Message("user", "open R GSV")], [SPEC], max_tokens=100))
    assert res.text == "Ready."
    assert [path for path, _ in seen] == expected_paths
    responses_body = seen[-1][1]
    assert responses_body["store"] is False
    assert responses_body["max_output_tokens"] == 256


async def test_responses_400_reasoning_retry_and_incomplete_empty_fallback(monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-resp-edge")
    monkeypatch.setenv("LLM_OPENAI_API_MODE", "responses")
    payloads = []

    def retry_reasoning(req):
        body = json.loads(req.content)
        payloads.append(body)
        if len(payloads) == 1:
            return httpx.Response(400, json={"error": {"param": "reasoning", "message": "Unsupported reasoning"}})
        return httpx.Response(200, json={
            "model": "gpt-6.2-sol",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "Recovered."}]}],
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(retry_reasoning)) as client:
        router = LLMRouter(mode="live", http_client=client)
        res = await router.complete(
            LLMRequest([Message("user", "hi")], [SPEC], service_tier="default", temperature=0.3)
        )
    assert res.text == "Recovered."
    assert len(payloads) == 2
    assert "reasoning" in payloads[0] and "reasoning" not in payloads[1]
    assert payloads[1]["temperature"] == 0.3 and payloads[1]["store"] is False

    monkeypatch.delenv("LLM_OPENAI_API_MODE", raising=False)
    monkeypatch.setenv("APP_PROFILE", "demo")
    models = []

    def empty_incomplete(req):
        body = json.loads(req.content)
        models.append((body["model"], req.url.path))
        if body["model"] == "gpt-6.2-sol":
            return httpx.Response(200, json={
                "model": "gpt-6.2-sol",
                "output": [],
                "incomplete_details": {"reason": "max_output_tokens"},
            })
        return httpx.Response(200, json={"model": "gpt-6.1-terra", "choices": [{"message": {"content": "Terra ok"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(empty_incomplete)) as client:
        router = LLMRouter(mode="live", http_client=client)
        res2 = await router.complete(LLMRequest([Message("user", "hi")], [SPEC]))
    assert models == [("gpt-6.2-sol", "/v1/responses"), ("gpt-6.1-terra", "/v1/chat/completions")]
    assert res2.text == "Terra ok" and res2.model == "gpt-6.1-terra"


async def test_stalled_sol_reserves_fallback_budget_and_enters_cooldown(monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai,anthropic")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stall-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-stall-test")
    monkeypatch.setenv("APP_PROFILE", "demo")
    seen = []

    async def stall_sol(req):
        body = json.loads(req.content)
        seen.append((body["model"], req.extensions["timeout"]["read"]))
        if body["model"] == "gpt-6.2-sol":
            await asyncio.sleep(6.5)
        return httpx.Response(200, json={"model": body["model"], "choices": [{"message": {"content": "terra-saved"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(stall_sol)) as client:
        router = LLMRouter(mode="live", http_client=client)
        t0 = time.monotonic()
        res1 = await router.complete(LLMRequest([Message("user", "hop1")], timeout_s=6.0))
        elapsed1 = time.monotonic() - t0
        assert res1.text == "terra-saved" and res1.model == "gpt-6.1-terra"
        assert [m for m, _ in seen] == ["gpt-6.2-sol", "gpt-6.1-terra"]
        assert 3.4 <= seen[0][1] <= 3.6 and seen[1][1] >= 2.0
        assert elapsed1 < 5.5

        seen.clear()
        t1 = time.monotonic()
        res2 = await router.complete(LLMRequest([Message("user", "hop2")], timeout_s=8.0))
        assert res2.text == "terra-saved" and res2.model == "gpt-6.1-terra"
        assert [m for m, _ in seen] == ["gpt-6.1-terra"]
        assert time.monotonic() - t1 < 1.0

    # Fast 5xx error must NOT activate primary timeout cooldown.
    fast_models = []

    def fast_503(req):
        body = json.loads(req.content)
        fast_models.append(body["model"])
        if body["model"] == "gpt-6.2-sol":
            return httpx.Response(503)
        return httpx.Response(200, json={"model": "gpt-6.1-terra", "choices": [{"message": {"content": "ok"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(fast_503)) as client:
        router = LLMRouter(mode="live", http_client=client)
        await router.complete(LLMRequest([Message("user", "a")], timeout_s=8.0))
        await router.complete(LLMRequest([Message("user", "b")], timeout_s=8.0))
    assert fast_models == ["gpt-6.2-sol", "gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.1-terra"]


async def test_budget_reserves_guarantee_4s_on_8s_and_secondary_on_15s(monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai,anthropic")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-budget-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-budget-test")
    timeouts_8, timeouts_15 = [], []

    def fail_to_sonnet(bucket):
        def handler(req):
            body = json.loads(req.content)
            bucket.append((body["model"], req.extensions["timeout"]["read"]))
            if body["model"] != "claude-sonnet-4-6":
                return httpx.Response(503)
            return httpx.Response(200, json={"model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "ok"}]})
        return handler

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_to_sonnet(timeouts_8))) as client:
        res = await LLMRouter(mode="live", http_client=client).complete(LLMRequest([Message("user", "a")], timeout_s=8.0))
        assert res.model == "claude-sonnet-4-6"
    assert [m for m, _ in timeouts_8] == ["gpt-6.2-sol", "gpt-6.1-terra", "claude-sonnet-4-6"]
    assert timeouts_8[0][1] <= 4.05 and timeouts_8[1][1] <= 6.05 and timeouts_8[2][1] >= 7.0

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_to_sonnet(timeouts_15))) as client:
        res = await LLMRouter(mode="live", http_client=client).complete(LLMRequest([Message("user", "b")], timeout_s=15.0))
        assert res.model == "claude-sonnet-4-6"
    assert [m for m, _ in timeouts_15] == ["gpt-6.2-sol", "gpt-6.1-terra", "claude-sonnet-4-6"]
    assert timeouts_15[0][1] <= 9.8 and timeouts_15[1][1] <= 13.05


async def test_llm_router_pools_owned_async_client_and_closes(monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    created = []
    orig = httpx.AsyncClient

    class CountingClient(orig):
        def __init__(self, *args, **kwargs):
            created.append(kwargs.get("trust_env"))
            kwargs["transport"] = httpx.MockTransport(
                lambda req: httpx.Response(200, json={"choices": [{"message": {"content": "pooled"}}]})
            )
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", CountingClient)
    async with LLMRouter(mode="live", chaos_check=lambda: False) as router:
        for i in range(3):
            res = await router.complete(LLMRequest([Message("user", str(i))]))
            assert res.text == "pooled"
        owned = router._owned_client
        assert owned is not None and not owned.is_closed
    assert owned.is_closed
    assert created == [False]


@pytest.mark.parametrize(("provider", "url", "allow", "permitted"), [
    ("ollama", "http://host.docker.internal:11434", "ollama", True),
    ("ollama", "http://localhost:11434", "ollama", True),
    ("ollama", "http://127.0.0.1:11434", "ollama", True),
    ("ollama", "http://[::1]:11434", "ollama", True),
    ("vllm", "http://10.0.1.5:8000", "vllm", True),
    ("vllm", "http://172.16.0.5:8000", "vllm", True),
    ("mlx", "http://192.168.1.50:8080", "mlx", True),
    ("ollama", "https://phi-sink.example/v1", "ollama", False),
    ("ollama", "http://169.254.169.254/latest", "ollama", False),
    ("vllm", "http://8.8.8.8:8000", "vllm", False),
    ("mlx", "http://[::ffff:8.8.8.8]:8080", "mlx", False),
    ("ollama", "https://gpu.hospital.example/v1", "ollama:remote", True),
])
async def test_local_provider_host_guard(provider, url, allow, permitted, monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", allow)
    monkeypatch.setenv(f"{provider.upper()}_BASE_URL", url)
    hit = 0

    def respond(req):
        nonlocal hit
        hit += 1
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        router = LLMRouter(mode="live", http_client=client)
        req = LLMRequest([Message("user", "hi")], provider=provider, model="qwen")
        if permitted:
            res = await router.complete(req)
            assert res.text == "ok" and hit == 1
        else:
            with pytest.raises(EgressDeniedError):
                await router.complete(req)
            assert hit == 0 and spend.current_count() == 0


async def test_o1b_openai_chat_completions_sets_store_false_and_local_omits(monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai,ollama")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-store-test")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:11434")
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_STYLE", raising=False)
    seen = []

    def handler(req):
        seen.append((str(req.url), json.loads(req.content)))
        return httpx.Response(200, json={"model": "gpt-6.2-sol", "choices": [{"message": {"content": "ok"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        router = LLMRouter(mode="live", http_client=client, chaos_check=lambda: False)
        r_openai = await router.complete(LLMRequest([Message("user", "hello")], provider="openai", model="gpt-6.2-sol"))
        assert r_openai.text == "ok"
        r_local = await router.complete(LLMRequest([Message("user", "hello")], provider="ollama", model="qwen"))
        assert r_local.text == "ok"

    assert len(seen) == 2
    assert seen[0][0].endswith("/v1/chat/completions") and seen[0][1]["store"] is False
    assert seen[1][0].endswith("/v1/chat/completions") and "store" not in seen[1][1]


async def test_o1b_replay_mode_checks_chaos_before_cassette_lookup(tmp_path, monkeypatch):
    req = LLMRequest([Message("user", "cached chaos test")], cassette_name="o1b.replay.chaos")
    ReplayStore(tmp_path).record(req, LLMResponse("cached-reply", [], "openai", "gpt-6.2-sol", 0, {}))

    # Callable chaos_check blocks replay BEFORE reading the cassette.
    chaos_router = LLMRouter(mode="replay", replay_dir=tmp_path, chaos_check=lambda: True)
    with pytest.raises(ChaosOfflineError):
        await chaos_router.complete(req)
    assert chaos_router._observed == {}

    # Environment variable LLM_CHAOS_OFFLINE=1 also blocks replay.
    monkeypatch.setenv("LLM_CHAOS_OFFLINE", "1")
    env_router = LLMRouter(mode="replay", replay_dir=tmp_path, chaos_check=lambda: False)
    with pytest.raises(ChaosOfflineError):
        await env_router.complete(req)
    monkeypatch.delenv("LLM_CHAOS_OFFLINE", raising=False)

    # When chaos is off, replay returns the recorded cassette normally.
    ok_router = LLMRouter(mode="replay", replay_dir=tmp_path, chaos_check=lambda: False)
    res = await ok_router.complete(req)
    assert res.from_replay is True and res.text == "cached-reply"
