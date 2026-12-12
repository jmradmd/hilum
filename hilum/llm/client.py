import asyncio
import inspect
import os
import time
from dataclasses import replace

import httpx

from . import spend
from .egress import (check_egress_allowed, configured_mtls_client, mtls_required, parse_allowed_providers,
                     post_checked, require_mtls_client, verified_mtls_client)
from .providers import anthropic_provider, google_provider, openai_compat
from .replay import ReplayStore, replay_response
from .types import ChaosOfflineError, LLMProviderError, LLMRequest, LLMResponse, LLMTimeoutError, ReplayMissError

DEFAULT_TIMEOUT_S = 8.0
MIN_FALLBACK_BUDGET_S = 1.5
PRIMARY_RESERVE_MIN_BUDGET_S = 6.0
PRIMARY_FALLBACK_RESERVE_S = 4.0
PRIMARY_MIN_ATTEMPT_S = 3.5
PRIMARY_COOLDOWN_S = 15.0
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


class LLMRouter:
    def __init__(self, *, mode=None, replay_dir=None, record_to_replay=False, record=False,
                 chaos_check=None, http_client: httpx.AsyncClient | None = None,
                 replay_store=None, allow_implicit_provider_switch: bool = False,
                 profile: str | None = None):
        from hilum.agents.traces import AgentTraceRecorder

        self._profile = profile

        self.mode = mode or ("replay" if os.getenv("AGENT_RUNTIME", "").strip() == "replay"
                             else os.getenv("DEMO_MODE", "live"))
        if self.mode not in {"live", "local", "replay"}:
            raise ValueError("unknown DEMO_MODE")
        self.replay_store = ReplayStore(replay_dir) if replay_store is None else replay_store
        self.record_to_replay = record_to_replay or record or os.getenv("HILUM_REPLAY_RECORD") == "1"
        self.chaos_check = chaos_check or AgentTraceRecorder().is_chaos_offline
        self._observed = {}
        self._client = http_client
        self._owned_client: httpx.AsyncClient | None = None
        self._owned_loop: asyncio.AbstractEventLoop | None = None
        self._primary_down_until = 0.0
        self._local = (os.getenv("LOCAL_LLM_PROVIDER", "ollama"), os.getenv("LOCAL_LLM_MODEL", "qwen2.5:3b"))
        env_prov = os.getenv("LIVE_LLM_PROVIDER", "").strip()
        env_model = os.getenv("LIVE_LLM_MODEL", "").strip()
        if ((allow_implicit_provider_switch or parse_allowed_providers() == {"anthropic"})
                and not env_prov and not os.getenv("OPENAI_API_KEY", "").strip()
                and os.getenv("ANTHROPIC_API_KEY", "").strip()):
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
        self._primary_down_until = 0.0
        return next(m for m in self.list_models() if m["selected"])

    async def _get_client(self) -> httpx.AsyncClient:
        needs_mtls = mtls_required()
        if self._client is not None and (not needs_mtls or verified_mtls_client(self._client)):
            return self._client
        loop = asyncio.get_running_loop()
        previous = self._owned_client
        same_loop = self._owned_loop is loop
        if (previous is None or previous.is_closed or not same_loop
                or (needs_mtls and not verified_mtls_client(previous))):
            limits = httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=60.0)
            self._owned_client = (configured_mtls_client(limits=limits) if needs_mtls
                                  else httpx.AsyncClient(trust_env=False, limits=limits))
            self._owned_loop = loop
            if same_loop and previous is not None and not previous.is_closed:
                await previous.aclose()
        return self._owned_client

    async def aclose(self) -> None:
        client, self._owned_client, self._owned_loop = self._owned_client, None, None
        if client is not None and not client.is_closed:
            await client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        await self.aclose()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        await check_chaos(self.chaos_check)
        if self.mode == "replay":
            response = self.replay_store.replay(request)
            if isinstance(response, dict):
                try:
                    response = replay_response(response)
                except ValueError as exc:
                    raise ReplayMissError("invalid injected replay response") from exc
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
        total_budget = deadline - started
        fallback_list = list(_fallback_requests(req))
        effective_profile = self._profile if self._profile is not None else os.getenv("APP_PROFILE", "prod")
        non_test_profile = effective_profile.strip().lower() != "test"
        cooldown_active = bool(fallback_list) and non_test_profile and started < self._primary_down_until
        attempts = fallback_list if cooldown_active else [req, *fallback_list]
        try:
            async with asyncio.timeout(total_budget):
                for idx, attempt in enumerate(attempts):
                    await check_chaos(self.chaos_check)
                    check_egress_allowed(attempt.provider)
                    remaining = deadline - time.monotonic()
                    if remaining <= (0 if idx == 0 else MIN_FALLBACK_BUDGET_S):
                        raise LLMTimeoutError("insufficient time for LLM call")
                    is_primary = attempt is req
                    has_more = idx + 1 < len(attempts)
                    if is_primary and has_more and total_budget >= PRIMARY_RESERVE_MIN_BUDGET_S:
                        reserve = min(
                            max(PRIMARY_FALLBACK_RESERVE_S, total_budget * 0.35),
                            max(0.0, total_budget - PRIMARY_MIN_ATTEMPT_S),
                        )
                        attempt_timeout = min(remaining, max(PRIMARY_MIN_ATTEMPT_S, remaining - reserve))
                    else:
                        attempt_timeout = remaining
                    try:
                        async with asyncio.timeout(attempt_timeout):
                            response = await self._call_provider(attempt, attempt_timeout)
                        break
                    except (LLMProviderError, LLMTimeoutError, TimeoutError) as exc:
                        timed_out = isinstance(exc, (LLMTimeoutError, TimeoutError))
                        if is_primary and timed_out and fallback_list and non_test_profile:
                            self._primary_down_until = time.monotonic() + PRIMARY_COOLDOWN_S
                        if not has_more or deadline - time.monotonic() <= MIN_FALLBACK_BUDGET_S:
                            if timed_out and not isinstance(exc, LLMTimeoutError):
                                raise LLMTimeoutError("LLM call timed out") from None
                            raise
        except TimeoutError:
            raise LLMTimeoutError("LLM call timed out") from None
        response.latency_ms = round((time.monotonic() - started) * 1000)
        if self.record_to_replay:
            self.replay_store.record(req, response)
        self._remember(req, response)
        return response

    async def _call_provider(self, req, remaining):
        # Every authorized outbound POST is charged, including an adapter's in-call 400 retry.
        # post_checked calls this only after destination authorization, so replay, chaos-offline
        # and denied egress never reach it.
        def charge_attempt():
            spend.record(req.provider, req.model or "", caller="llm_router")

        async def dispatch(client, provider, url, **kwargs):
            return await post_checked(
                client, provider, url, before_send=charge_attempt, profile=self._profile, **kwargs
            )

        try:
            adapter = _ADAPTERS[req.provider]
            client = await self._get_client()
            require_mtls_client(client)
            response = await adapter.complete(client, req, remaining, post=dispatch)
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
