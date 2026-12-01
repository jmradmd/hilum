import asyncio
import inspect
import os
import time
from dataclasses import replace

import httpx

from .egress import check_egress_allowed, parse_allowed_providers
from .providers import anthropic_provider, google_provider, openai_compat
from .replay import ReplayStore
from .types import ChaosOfflineError, LLMProviderError, LLMRequest, LLMResponse, LLMTimeoutError

DEFAULT_TIMEOUT_S = 8.0
MIN_FALLBACK_BUDGET_S = 1.5
_ADAPTERS = {"openai": openai_compat, "ollama": openai_compat, "vllm": openai_compat,
             "mlx": openai_compat, "anthropic": anthropic_provider, "gemini": google_provider}


async def check_chaos(check):
    if os.getenv("LLM_CHAOS_OFFLINE") == "1":
        raise ChaosOfflineError("LLM_CHAOS_OFFLINE")
    offline = check()
    if inspect.isawaitable(offline):
        offline = await offline
    if offline:
        raise ChaosOfflineError("LLM_CHAOS_OFFLINE")


def _fallback_requests(req):
    if (req.provider, req.model) != ("openai", "gpt-6.2-sol"):
        return
    if os.getenv("OPENAI_API_KEY", "").strip():
        yield replace(req, model="gpt-6.1-terra",
                      reasoning_effort="medium" if any(m.images for m in req.messages) else "low")
    if os.getenv("ANTHROPIC_API_KEY", "").strip() and "anthropic" in parse_allowed_providers():
        yield replace(req, provider="anthropic", model="claude-sonnet-4-6")


class LLMRouter:
    def __init__(self, *, mode=None, replay_dir=None, record_to_replay=False, record=False,
                 chaos_check=None, http_client: httpx.AsyncClient | None = None):
        from hilum.agents.traces import AgentTraceRecorder

        self.mode = mode or ("replay" if os.getenv("AGENT_RUNTIME", "").strip() == "replay"
                             else os.getenv("DEMO_MODE", "live"))
        if self.mode not in {"live", "local", "replay"}:
            raise ValueError("unknown DEMO_MODE")
        self.replay_store = ReplayStore(replay_dir)
        self.record_to_replay = record_to_replay or record or os.getenv("HILUM_REPLAY_RECORD") == "1"
        self.chaos_check = chaos_check or AgentTraceRecorder().is_chaos_offline
        self._observed = {}
        self._client = http_client
        self._local = (os.getenv("LOCAL_LLM_PROVIDER", "ollama"), os.getenv("LOCAL_LLM_MODEL", "qwen2.5:3b"))
        env_prov = os.getenv("LIVE_LLM_PROVIDER", "").strip()
        env_model = os.getenv("LIVE_LLM_MODEL", "").strip()
        if not env_prov and not os.getenv("OPENAI_API_KEY", "").strip() and os.getenv("ANTHROPIC_API_KEY", "").strip():
            default_prov, default_model = "anthropic", "claude-sonnet-4-6"
        else:
            default_prov = env_prov or "openai"
            default_model = "claude-sonnet-4-6" if default_prov == "anthropic" else "gpt-6.2-sol"
        self._live = (default_prov, env_model or default_model)
        self.provider, self.model = self._local if self.mode == "local" else self._live
        self.reasoning_effort = os.getenv("LLM_REASONING_EFFORT", "low")
        # Low Effort Fast Mode: priority tier, with a one-shot "default" retry in
        # openai_compat when the account or model rejects the tier.
        self.service_tier = os.getenv("LLM_SERVICE_TIER", "priority")

    def list_models(self):
        choices = dict.fromkeys([("openai", "gpt-6.2-sol"), ("openai", "gpt-6.1-terra"), self._live, self._local,
                                 ("openai", "gpt-6.2-astra"), ("anthropic", "claude-sonnet-4-6"),
                                 (self.provider, self.model)])
        allowed = parse_allowed_providers()
        return [{"provider": p, "model": m, "mode": self.mode,
                 "selected": (p, m) == (self.provider, self.model),
                 **self._observed.get((p, m), {}),
                 "allowed": self.mode == "replay" or p in allowed,
                 "requested_service_tier": self.service_tier if p == "openai" else None,
                 "reasoning_effort": self.reasoning_effort if p == "openai" else None}
                for p, m in choices]

    def select_model(self, provider, model):
        if provider not in _ADAPTERS or not isinstance(model, str) or not model.strip():
            raise ValueError("unsupported provider or empty model")
        if self.mode != "replay":
            check_egress_allowed(provider)
        self.provider, self.model = provider, model
        return next(m for m in self.list_models() if m["selected"])

    async def complete(self, request: LLMRequest) -> LLMResponse:
        if self.mode == "replay":
            response = self.replay_store.replay(request)
            self._remember(request, response)
            return response
        req = replace(request, provider=request.provider or self.provider, model=request.model or self.model,
                      reasoning_effort=request.reasoning_effort or self.reasoning_effort,
                      service_tier=request.service_tier or self.service_tier)
        started = time.monotonic()
        budget = req.timeout_s if req.timeout_s and req.timeout_s > 0 else DEFAULT_TIMEOUT_S
        deadline = started + budget
        if req.deadline_monotonic is not None:
            deadline = min(deadline, req.deadline_monotonic)
        if deadline <= started:
            raise LLMTimeoutError("turn deadline elapsed")
        attempt = req
        fallbacks = _fallback_requests(req)
        try:
            async with asyncio.timeout(deadline - started):
                while True:
                    await check_chaos(self.chaos_check)
                    check_egress_allowed(attempt.provider)
                    remaining = deadline - time.monotonic()
                    if remaining <= (0 if attempt is req else MIN_FALLBACK_BUDGET_S):
                        raise LLMTimeoutError("insufficient time for LLM call")
                    try:
                        response = await self._call_provider(attempt, remaining)
                        break
                    except (LLMProviderError, LLMTimeoutError):
                        if deadline - time.monotonic() <= MIN_FALLBACK_BUDGET_S:
                            raise
                        attempt = next(fallbacks, None)
                        if attempt is None:
                            raise
        except TimeoutError:
            raise LLMTimeoutError("LLM call timed out") from None
        response.latency_ms = round((time.monotonic() - started) * 1000)
        if self.record_to_replay:
            self.replay_store.record(req, response)
        self._remember(req, response)
        return response

    async def _call_provider(self, req, remaining):
        try:
            adapter = _ADAPTERS[req.provider]
            if self._client is None:
                async with httpx.AsyncClient(trust_env=False) as client:
                    response = await adapter.complete(client, req, remaining)
            else:
                response = await adapter.complete(self._client, req, remaining)
            ids = [c.id for c in response.tool_calls]
            if len(set(ids)) != len(ids) or any(
                not isinstance(c.id, str) or not c.id or not isinstance(c.arguments, dict)
                or not isinstance(c.name, str) or not c.name for c in response.tool_calls
            ):
                raise ValueError("invalid tool call")
            return response
        except (TimeoutError, httpx.TimeoutException):
            raise LLMTimeoutError("LLM call timed out") from None
        except httpx.HTTPStatusError as exc:
            raise LLMProviderError(f"{req.provider} HTTP {exc.response.status_code}") from None
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            raise LLMProviderError(f"{req.provider} call failed ({type(exc).__name__})") from None

    def _remember(self, req, response):
        choice = req.provider or self.provider, req.model or self.model
        self._observed[choice] = {"served_model": response.model, "served_provider": response.provider,
                                  "service_tier": response.usage.get("service_tier"),
                                  "from_replay": response.from_replay}
