import json
from datetime import date

import httpx
import pytest

from hilum.agents.patient import companion
from hilum.agents.patient.app import create_app
from hilum.agents.patient.local import LocalEnrollment


@pytest.mark.parametrize("finding", [
    "adenoma", "adrenal", "carcinoma", "hepatocellular", "HCC", "LI-RADS", "cirrhosis", "varices",
    "nodule", "lesion", "mass", "strain", "embolism", "embolus", "thrombosis", "thrombus", "DVT", "clot",
])
def test_companion_rejects_case_findings_without_a_result_prefix(finding):
    assert not companion.is_safe_reply(f"Please ask the clinic about the {finding} before your appointment.")


@pytest.mark.parametrize(("provider", "allowed"), [(None, True), ("openai", True), ("openai", False)])
async def test_live_anthropic_selection_respects_egress_and_isolates_provider_credentials(monkeypatch, provider, allowed):
    if provider:
        monkeypatch.setenv("LIVE_LLM_PROVIDER", provider)
    else:
        monkeypatch.delenv("LIVE_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-test-only")
    monkeypatch.setenv("LIVE_LLM_MODEL", "gpt-6.2-sol")
    monkeypatch.setenv("LLM_BASE_URL", "https://openai.invalid/v1")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "anthropic" if allowed else "openai")

    def provider_reply(request):
        assert allowed
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        assert json.loads(request.content)["model"] == "claude-sonnet-4-6"
        assert request.headers["x-api-key"] == "synthetic-test-only"
        return httpx.Response(200, json={"content": [{"type": "text", "text": "transport"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider_reply)) as http:
        result = await companion.respond("How do I get there?", demo_mode="live", http_client=http)
    assert result.llm_calls == int(allowed)
    assert result.reply == companion.SAFE_FALLBACKS["transport" if allowed else "default"]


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
