import json
from dataclasses import replace

import httpx
import pytest

from hilum.llm import EgressDeniedError, LLMRequest, LLMResponse, LLMRouter, Message, spend
from hilum.llm.replay import ReplayStore
from hilum.llm.spend import LiveBudgetExceeded


@pytest.fixture(autouse=True)
def reset_spend(monkeypatch):
    for key in (
        "LIVE_CALL_BUDGET",
        "LLM_SPEND_LOG",
        "OPENPACS_PHI_EGRESS_ALLOW",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OLLAMA_BASE_URL",
        "LLM_CHAOS_OFFLINE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_PROFILE", "test")
    spend.reset_for_tests()


def test_spend_counter_budget_and_jsonl_ledger(tmp_path, monkeypatch):
    ledger = tmp_path / "nested" / "spend.jsonl"
    monkeypatch.setenv("LIVE_CALL_BUDGET", "2")
    monkeypatch.setenv("LLM_SPEND_LOG", str(ledger))

    assert spend.record("openai", "gpt-6.2-sol", caller="llm_router") == 1
    assert spend.record("openai", "gpt-6.1-terra", caller="llm_router") == 2
    assert spend.current_count() == 2

    with pytest.raises(LiveBudgetExceeded, match="budget 2 exhausted"):
        spend.record("anthropic", "claude-sonnet-4-6", caller="llm_router")
    assert spend.current_count() == 2

    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert [(r["seq"], r["provider"], r["model"], r["caller"]) for r in rows] == [
        (1, "openai", "gpt-6.2-sol", "llm_router"),
        (2, "openai", "gpt-6.1-terra", "llm_router"),
    ]


@pytest.mark.parametrize("bad_budget", ["0", "-5", "not-a-number"])
def test_spend_invalid_or_non_positive_budget_fails_closed(bad_budget, monkeypatch):
    monkeypatch.setenv("LIVE_CALL_BUDGET", bad_budget)
    with pytest.raises(LiveBudgetExceeded):
        spend.record("openai", "gpt-6.2-sol")
    assert spend.current_count() == 0


async def test_router_records_each_live_attempt_and_propagates_budget_exceeded_without_fallback(
    tmp_path, monkeypatch
):
    ledger = tmp_path / "router-spend.jsonl"
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai,anthropic")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-spend")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-spend")
    monkeypatch.setenv("LIVE_CALL_BUDGET", "2")
    monkeypatch.setenv("LLM_SPEND_LOG", str(ledger))
    models = []

    def respond(req):
        body = json.loads(req.content)
        models.append(body["model"])
        if body["model"] == "gpt-6.2-sol":
            return httpx.Response(503)
        return httpx.Response(200, json={"model": body["model"], "choices": [{"message": {"content": "ok"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        router = LLMRouter(mode="live", http_client=client)
        res = await router.complete(LLMRequest([Message("user", "1")], timeout_s=8.0))
        assert res.model == "gpt-6.1-terra"
        assert spend.current_count() == 2
        assert models == ["gpt-6.2-sol", "gpt-6.1-terra"]

        # Third call exceeds budget 2; must raise LiveBudgetExceeded without hitting transport or fallbacks.
        models.clear()
        with pytest.raises(LiveBudgetExceeded):
            await router.complete(LLMRequest([Message("user", "2")], timeout_s=8.0))
        assert models == [] and spend.current_count() == 2

    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2 and all(r["caller"] == "llm_router" for r in rows)


async def test_replay_chaos_and_egress_denied_do_not_consume_budget(tmp_path, monkeypatch):
    req = LLMRequest([Message("user", "cached")], cassette_name="spend.replay")
    ReplayStore(tmp_path).record(req, LLMResponse("from-cassette", [], "openai", "gpt-6.2-sol", 0, {}))
    monkeypatch.setenv("LIVE_CALL_BUDGET", "1")

    replay_router = LLMRouter(mode="replay", replay_dir=tmp_path)
    assert (await replay_router.complete(req)).from_replay is True
    assert spend.current_count() == 0

    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "ollama")
    monkeypatch.setenv("OLLAMA_BASE_URL", "https://phi-sink.example/v1")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: pytest.fail("egress denied call hit transport"))
    ) as client:
        live_router = LLMRouter(mode="live", http_client=client)
        with pytest.raises(EgressDeniedError):
            await live_router.complete(replace(req, provider="ollama", model="qwen"))
        assert spend.current_count() == 0


async def test_intra_adapter_400_retry_counts_every_physical_post(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-synthetic-retry-budget")
    monkeypatch.setenv("LIVE_LLM_PROVIDER", "openai")
    monkeypatch.setenv("LIVE_LLM_MODEL", "gpt-6.2-sol")
    monkeypatch.setenv("LLM_SERVICE_TIER", "priority")
    monkeypatch.setenv("LIVE_CALL_BUDGET", "2")
    monkeypatch.setenv("LLM_SPEND_LOG", str(tmp_path / "retry-spend.jsonl"))

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content)
        if calls == 1:
            assert body["service_tier"] == "priority"
            return httpx.Response(400, json={"error": {"message": "service_tier priority unsupported"}})
        assert body["service_tier"] == "default"
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"message": {"content": "retried"}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 5},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        router = LLMRouter(mode="live", http_client=client)
        reply = await router.complete(LLMRequest([Message("user", "ping")], timeout_s=8.0))
        assert reply.text == "retried"
        assert calls == 2
        assert spend.current_count() == 2

    # With budget=1, the second physical POST after 400 fails closed without hitting transport again.
    spend.reset_for_tests()
    calls = 0
    monkeypatch.setenv("LIVE_CALL_BUDGET", "1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        router = LLMRouter(mode="live", http_client=client)
        with pytest.raises(LiveBudgetExceeded):
            await router.complete(LLMRequest([Message("user", "ping")], timeout_s=8.0))
        assert calls == 1
        assert spend.current_count() == 1
