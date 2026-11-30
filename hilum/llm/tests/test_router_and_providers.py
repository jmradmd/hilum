import asyncio
import base64
import json
import time
from dataclasses import replace

import httpx
import pytest

from hilum.llm import (
    ChaosOfflineError, EgressDeniedError, LLMProviderError, LLMRequest, LLMRouter,
    LLMTimeoutError, Message, ReplayMissError, ToolCall, ToolSpec,
)
from hilum.llm.egress import check_egress_allowed, parse_allowed_providers
from hilum.llm.replay import request_sha256
from hilum.llm.untrusted import REPLAY_HMAC_DOMAIN_KEY, deterministic_replay_nonce, scrub_volatile_fields

SPEC = ToolSpec("chart", "Lookup a synthetic record", {"type": "object"})
CALL_ID = "d5af8222-b303-4d7a-a66b-6692a878cf06"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for key in ("OPENPACS_PHI_EGRESS_ALLOW", "LLM_CHAOS_OFFLINE", "HILUM_DB_URL",
                "HILUM_REPLAY_RECORD", "LLM_BASE_URL", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_PROFILE", "test")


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


@pytest.mark.parametrize(("provider", "google_alias"), [
    ("ollama", False), ("mlx", False), ("vllm", False), ("openai", False),
    ("anthropic", False), ("gemini", False), ("gemini", True),
])
async def test_provider_tool_round_trip(provider, google_alias, monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", provider)
    monkeypatch.setenv("GOOGLE_API_KEY" if google_alias else "GEMINI_API_KEY", "test-only")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-only")
    captured = []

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
                assert payload["contents"][-1]["parts"] == [
                    {"functionResponse": {"id": CALL_ID, "name": "chart", "response": {"value": 1}}}]
            data = {"modelVersion": "actual-version", "candidates": [
                {"content": {"parts": [part if first else {"text": "done"}]}, "finishReason": "STOP"}]}
        elif provider == "anthropic":
            assert req.headers["anthropic-version"] == "2023-06-01"
            assert req.headers["x-api-key"] == "test-only"
            assert payload["system"] == "system"
            part = {"type": "tool_use", "id": CALL_ID, "name": "chart", "input": {"n": 1}}
            if not first:
                assert payload["messages"][-2]["content"] == [part]
                assert payload["messages"][-1] == {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": CALL_ID, "content": '{"value":1}'}]}
            data = {"model": "actual-version", "content": [part if first else {"type": "text", "text": "done"}]}
        else:
            if provider == "openai":
                assert payload["reasoning_effort"] == "low" and payload["service_tier"] == "default"
            else:
                assert "service_tier" not in payload and "reasoning_effort" not in payload
            part = {"id": CALL_ID, "type": "function", "function": {"name": "chart", "arguments": '{"n": 1}'}}
            if not first:
                assert payload["messages"][-2]["tool_calls"] == [part]
                assert payload["messages"][-1]["tool_call_id"] == CALL_ID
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
        second = await router.complete(replace(req, messages=[*req.messages, Message("assistant", "", first.tool_calls),
                                                 Message("tool", '{"value":1}', tool_call_id=CALL_ID)], tools=[]))
        assert (second.text, second.provider, second.model) == ("done", provider, "actual-version")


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


async def test_recorder_updates_allocated_slot_and_preserves_manifest_assets(tmp_path, monkeypatch):
    from hilum.llm.replay import ReplayStore
    from hilum.llm.types import LLMResponse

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
        assert selected["requested_service_tier"] == "default"


def test_default_live_model_is_gpt_6_2_sol_low_standard_and_auto_selects_sonnet_when_only_anthropic_key(monkeypatch):
    for key in ("LIVE_LLM_PROVIDER", "LIVE_LLM_MODEL", "LLM_REASONING_EFFORT", "LLM_SERVICE_TIER",
                "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    router = LLMRouter(mode="live")
    assert (router.provider, router.model) == ("openai", "gpt-6.2-sol")
    assert router.reasoning_effort == "low"
    assert router.service_tier == "default"

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-synthetic")
    auto_ant = LLMRouter(mode="live")
    assert (auto_ant.provider, auto_ant.model) == ("anthropic", "claude-sonnet-4-6")

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-synthetic")
    auto_oai = LLMRouter(mode="live")
    assert (auto_oai.provider, auto_oai.model) == ("openai", "gpt-6.2-sol")
