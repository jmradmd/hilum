import json
from datetime import date

import httpx
import pytest

from hilum.agents.patient import companion
from hilum.agents.patient.app import create_app
from hilum.agents.patient.local import LocalEnrollment


@pytest.mark.parametrize("reply", companion.SAFE_FALLBACKS.values())
def test_companion_copy_is_brief_and_safe(reply):
    assert 1 <= reply.count(".") <= 2
    assert companion.is_safe_reply(reply)


@pytest.mark.parametrize("finding", [
    "adenoma", "adrenal", "carcinoma", "hepatocellular", "HCC", "LI-RADS", "cirrhosis", "varices",
    "nodule", "lesion", "mass", "strain", "embolism", "embolus", "thrombosis", "thrombus", "DVT", "clot",
])
def test_companion_rejects_case_findings_without_a_result_prefix(finding):
    assert not companion.is_safe_reply(f"Please ask the clinic about the {finding} before your appointment.")


@pytest.mark.parametrize(("provider", "allowed"), [
    (None, True), ("openai", True), ("anthropic", False), ("anthropic", True),
])
async def test_live_anthropic_selection_respects_egress_and_isolates_provider_credentials(monkeypatch, provider, allowed):
    if provider:
        monkeypatch.setenv("LIVE_LLM_PROVIDER", provider)
    else:
        monkeypatch.delenv("LIVE_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-test-only")
    explicit = provider == "anthropic"
    monkeypatch.setenv("LIVE_LLM_MODEL", "" if explicit else "gpt-6.2-sol")
    monkeypatch.setenv("LLM_BASE_URL", "" if explicit else "https://openai.invalid/v1")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "anthropic" if allowed else "openai")
    expected_call = explicit and allowed

    def provider_reply(request):
        assert expected_call
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        assert json.loads(request.content)["model"] == "claude-sonnet-4-6"
        assert request.headers["x-api-key"] == "synthetic-test-only"
        return httpx.Response(200, json={"content": [{"type": "text", "text": "transport"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider_reply)) as http:
        result = await companion.respond("How do I get there?", demo_mode="live", http_client=http)
    assert result.llm_calls == int(expected_call)
    assert result.reply == companion.SAFE_FALLBACKS["transport" if expected_call else "default"]


async def test_companion_never_releases_model_prose_even_without_a_denylisted_word():
    async def model(_question):
        return "There is a small spot on your liver."

    result = await companion.respond("Where can I park?", demo_mode="live", model_caller=model)
    assert result.guarded and result.reply == companion.SAFE_FALLBACKS["transport"]


async def test_concurrent_red_flag_suppresses_an_inflight_answer_across_workers(monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "demo")
    monkeypatch.setenv("DEMO_MODE", "live")
    monkeypatch.delenv("LLM_CHAOS_OFFLINE", raising=False)
    records = {"link": LocalEnrollment(date(1965, 3, 24), patient_ref="Patient/syn-patient-caseb",
                                       accession="SYN-ACC-B001")}
    url = "/p/v1/link/link"
    reporter = create_app(local_enrollments=records)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=reporter), base_url="http://test") as second:
        async def model(_question):
            report = await second.post(url + "/answer", json={"item_id": "pe.symptom_check",
                                                              "selected_option_id": "chest_pain"})
            assert report.status_code == 202
            return "transport"

        answering = create_app(local_enrollments=records, companion_model_caller=model)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=answering), base_url="http://test") as first:
            for worker in (first, second):
                assert (await worker.post(url + "/verify-dob", json={"dob": "1965-03-24"})).status_code == 200
            response = await first.post(url + "/companion", json={"text": "How do I get there?"})
    assert response.status_code == 200
    result = response.json()
    assert result["llm_calls"] == 1
    assert result["guarded"] and result["circuit_breaker_open"] and result["emergency_now"]
    assert result["reply"] == result["companion_banner"] == companion.PAUSED_MESSAGE


async def test_companion_honors_agent_runtime_replay_over_demo_mode_live(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "live")
    monkeypatch.setenv("AGENT_RUNTIME", "replay")
    called = 0

    async def model(_question):
        nonlocal called
        called += 1
        return "transport"

    result = await companion.respond("Where should I park?", model_caller=model)
    assert result.mode == "replay"
    assert result.llm_calls == 0
    assert called == 0
    assert result.reply == companion.SAFE_FALLBACKS["transport"]


@pytest.mark.parametrize("flag", [None, "0", "false", "unknown"])
async def test_live_classifier_requires_opt_in(monkeypatch, flag):
    if flag is None:
        monkeypatch.delenv("PATIENT_COMPANION_LIVE_CLASSIFIER", raising=False)
    else:
        monkeypatch.setenv("PATIENT_COMPANION_LIVE_CLASSIFIER", flag)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test-only")
    monkeypatch.setenv("LIVE_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    monkeypatch.setattr(companion, "_record_live_spend", lambda *_: pytest.fail("unexpected spend"))
    monkeypatch.setattr(companion, "_call_live_http", lambda *_: pytest.fail("unexpected classification"))
    result = await companion.respond("Where should I park?", demo_mode="live")
    assert result.llm_calls == 0 and result.reply == companion.SAFE_FALLBACKS["transport"]
    if flag is not None:
        result = await companion.respond("Where should I park?", demo_mode="live",
                                         model_caller=lambda _: pytest.fail("classifier disabled"))
        assert result.llm_calls == 0


async def test_companion_openai_retries_default_tier_and_falls_back_to_terra(monkeypatch, tmp_path):
    spend_log = tmp_path / "retries.jsonl"
    monkeypatch.setenv("LLM_SPEND_LOG", str(spend_log))
    monkeypatch.setenv("LIVE_CALL_BUDGET", "3")
    monkeypatch.setattr(companion, "_SPEND_COUNT", 0)
    monkeypatch.setenv("PATIENT_COMPANION_LIVE_CLASSIFIER", "1")
    monkeypatch.setenv("LIVE_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test-only")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    monkeypatch.setenv("LIVE_LLM_MODEL", "gpt-6.2-sol")
    monkeypatch.setenv("LLM_SERVICE_TIER", "priority")
    monkeypatch.setenv("LLM_REASONING_EFFORT", "low")
    monkeypatch.delenv("AGENT_RUNTIME", raising=False)
    monkeypatch.setenv("DEMO_MODE", "live")

    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append((body["model"], body["service_tier"]))
        if body["service_tier"] == "priority":
            return httpx.Response(400, json={"error": {"message": "priority unavailable"}})
        if body["model"] == "gpt-6.2-sol":
            return httpx.Response(503, json={"error": {"message": "sol overloaded"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "prep"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await companion.respond("How should I get ready?", http_client=http)
    assert seen == [
        ("gpt-6.2-sol", "priority"),
        ("gpt-6.2-sol", "default"),
        ("gpt-6.1-terra", "default"),
    ]
    assert result.llm_calls == 3
    charges = [json.loads(line) for line in spend_log.read_text().splitlines()]
    assert [charge["model"] for charge in charges] == [model for model, _ in seen]
    assert result.reply == companion.SAFE_FALLBACKS["prep"]


async def test_companion_live_budget_exceeded_degrades_cleanly_to_deterministic(monkeypatch, tmp_path):
    monkeypatch.setenv("PATIENT_COMPANION_LIVE_CLASSIFIER", "1")
    monkeypatch.setenv("LIVE_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test-only")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    monkeypatch.setenv("LIVE_LLM_MODEL", "gpt-6.2-sol")
    monkeypatch.setenv("LLM_SERVICE_TIER", "default")
    monkeypatch.delenv("AGENT_RUNTIME", raising=False)
    monkeypatch.setenv("DEMO_MODE", "live")
    spend_log = tmp_path / "spend.jsonl"
    monkeypatch.setenv("LLM_SPEND_LOG", str(spend_log))
    monkeypatch.setenv("LIVE_CALL_BUDGET", "1")
    monkeypatch.setattr(companion, "_SPEND_COUNT", 0)

    http_called = 0

    def handler(_request):
        nonlocal http_called
        http_called += 1
        return httpx.Response(200, json={"choices": [{"message": {"content": "transport"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        first = await companion.respond("Where should I park?", http_client=http)
        second = await companion.respond("Where should I park?", http_client=http)
    assert http_called == 1
    assert first.llm_calls == 1
    assert second.llm_calls == 0
    assert second.reply == companion.SAFE_FALLBACKS["transport"]
    lines = [json.loads(line) for line in spend_log.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1
    assert lines[0]["provider"] == "openai" and lines[0]["caller"] == "patient_companion"
    assert lines[0]["seq"] == 1


@pytest.mark.parametrize("bad_budget", ["0", "-1", "abc"])
async def test_companion_live_budget_fails_closed_on_invalid_or_non_positive(monkeypatch, bad_budget):
    monkeypatch.setenv("PATIENT_COMPANION_LIVE_CLASSIFIER", "1")
    monkeypatch.setenv("LIVE_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test-only")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    monkeypatch.delenv("AGENT_RUNTIME", raising=False)
    monkeypatch.setenv("DEMO_MODE", "live")
    monkeypatch.setenv("LIVE_CALL_BUDGET", bad_budget)
    monkeypatch.setattr(companion, "_SPEND_COUNT", 0)

    called = 0

    def handler(_request):
        nonlocal called
        called += 1
        return httpx.Response(200, json={"choices": [{"message": {"content": "transport"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        res = await companion.respond("Where should I park?", http_client=http)
    assert called == 0
    assert res.llm_calls == 0
    assert res.reply == companion.SAFE_FALLBACKS["transport"]


@pytest.mark.parametrize(("provider", "expected_url"), [
    ("openai", "https://api.openai.com/v1/chat/completions"),
    ("anthropic", "https://api.anthropic.com/v1/messages"),
])
async def test_companion_empty_llm_base_url_uses_provider_default(monkeypatch, provider, expected_url):
    monkeypatch.setenv("PATIENT_COMPANION_LIVE_CLASSIFIER", "true")
    monkeypatch.setenv("LIVE_LLM_PROVIDER", provider)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test-only" if provider == "openai" else "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-test-only" if provider == "anthropic" else "")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", provider)
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("LIVE_LLM_MODEL", "")
    monkeypatch.setenv("LLM_SERVICE_TIER", "default")
    monkeypatch.delenv("AGENT_RUNTIME", raising=False)
    monkeypatch.delenv("LIVE_CALL_BUDGET", raising=False)
    monkeypatch.setenv("DEMO_MODE", "live")

    seen_urls = []

    def handler(request):
        seen_urls.append(str(request.url))
        if provider == "openai":
            return httpx.Response(200, json={"choices": [{"message": {"content": "prep"}}]})
        return httpx.Response(200, json={"content": [{"type": "text", "text": "prep"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        res = await companion.respond("How should I prepare?", http_client=http)
    assert seen_urls == [expected_url]
    assert res.llm_calls == 1
    assert res.reply == companion.SAFE_FALLBACKS["prep"]


@pytest.mark.parametrize(("url", "allowed"), [
    ("https://phi-sink.example", False),
    ("http://198.51.100.10:11434", False),
    ("http://localhost:11434", True),
    ("http://host.docker.internal:11434", True),
    ("http://127.0.0.1:11434", True),
])
async def test_companion_ollama_validates_local_host(monkeypatch, url, allowed):
    monkeypatch.setenv("APP_PROFILE", "test")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "ollama")
    monkeypatch.setenv("OLLAMA_BASE_URL", url)
    monkeypatch.delenv("AGENT_RUNTIME", raising=False)
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"message": {"content": "transport"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        res = await companion.respond("Where should I park?", demo_mode="local", http_client=http)
    assert len(seen) == int(allowed)
    assert res.llm_calls == int(allowed)
