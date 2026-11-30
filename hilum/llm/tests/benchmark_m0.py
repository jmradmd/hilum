"""Run with python -m hilum.llm.tests.benchmark_m0 [--live --provider openai --model MODEL].

Each timed sample includes two inference turns and one independently checked
synthetic lookup. Offline mode records an HTTP mock once, then times only replay.
"""
import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid5

import httpx

from hilum.agents.runner import AgentRunner, ToolRegistry
from hilum.agents.traces import AgentTraceRecorder, compute_tool_result_sha256
from hilum.llm import AgentTurnContext, LLMRouter, ToolSpec
from hilum.llm.egress import check_egress_allowed

COUNT = 20
KEYS = {"openai": ("OPENAI_API_KEY",), "anthropic": ("ANTHROPIC_API_KEY",),
        "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY")}
SPEC = ToolSpec("lookup", "Return the synthetic receipt for a record.",
                {"type": "object", "properties": {"record": {"type": "string"}},
                 "required": ["record"], "additionalProperties": False})


def live_target(args):
    if not os.getenv("ANTHROPIC_API_KEY") and args.provider in (None, "anthropic"):
        path = Path("~/.config/openpacs/claude-api.env").expanduser()
        if path.is_file():
            for line in path.read_text().splitlines():
                match = re.fullmatch(r"(?:export\s+)?ANTHROPIC_API_KEY\s*=\s*(.*)", line.strip())
                if match:
                    os.environ["ANTHROPIC_API_KEY"] = match[1].strip().strip("\"'")
                    break
    provider = args.provider or os.getenv("LIVE_LLM_PROVIDER")
    if not provider:
        provider = next((p for p, keys in KEYS.items() if any(os.getenv(k) for k in keys)), None)
    if provider not in KEYS or not any(os.getenv(k) for k in KEYS[provider]):
        raise ValueError("selected live provider has no configured API key")
    check_egress_allowed(provider)
    model = args.model or os.getenv("LIVE_LLM_MODEL")
    if not model and provider == "openai":
        model = "gpt-6.2-sol"
    elif not model and provider == "anthropic":
        model = "claude-sonnet-4-6"
    if not model:
        raise ValueError("supply --model for the selected provider")
    return provider, model


def receipt(record):
    return hashlib.sha256(("synthetic-m0/lookup/" + record).encode()).hexdigest()[:24]


def mock_provider(request):
    messages = json.loads(request.content)["messages"]
    last = messages[-1]
    if last["role"] == "tool":
        msg = {"content": json.loads(last["content"])["receipt"]}
    else:
        record = last["content"].split()[-1]
        msg = {"tool_calls": [{"id": "lookup-" + record, "type": "function",
               "function": {"name": "lookup", "arguments": json.dumps({"record": record})}}]}
    return httpx.Response(200, json={"model": "synthetic-m0", "choices": [{"message": msg}]})


async def samples(router):
    registry, traces = ToolRegistry(), AgentTraceRecorder(db_url=None)
    observed = []

    async def lookup(args):
        observed.append(args["record"])
        return {"receipt": receipt(args["record"])}

    registry.register(SPEC, lookup)
    runner = AgentRunner(router, registry, traces)
    times, sound, errors = [], 0, {}
    for i in range(COUNT):
        record = f"SYN-{i:02d}"
        ctx = AgentTurnContext(str(uuid5(NAMESPACE_URL, "m0-case/" + record)),
            str(uuid5(NAMESPACE_URL, "m0-trigger/" + record)), "ordering_provider", "synthetic-agent",
            "Call lookup exactly once for the requested record. Reply with only its receipt string.",
            f"Look up record {record}", "benchmark-m0")
        observed.clear()
        start = time.perf_counter()
        try:
            draft = await runner.run_turn(ctx)
            expected = {"receipt": receipt(record)}
            ok = (not draft.fallback and observed == [record] and draft.body["text"].strip() == expected["receipt"]
                  and draft.trace_hashes == [compute_tool_result_sha256(expected)])
            sound += int(ok)
            if not ok:
                reason = draft.fallback_reason or "INCORRECT_TOOL_LOOP"
                errors[reason] = errors.get(reason, 0) + 1
        except Exception as exc:
            reason = type(exc).__name__
            errors[reason] = errors.get(reason, 0) + 1
        finally:
            times.append((time.perf_counter() - start) * 1000)
    times.sort()
    quantiles = {f"p{p}_ms": round(times[math.ceil(COUNT * p / 100) - 1], 3) for p in (50, 95, 99)}
    return {"mode": router.mode, "provider": router.provider, "model": router.model,
            "soundness": f"{sound}/{COUNT}", **quantiles,
            "pass_p95_le_6s": times[math.ceil(COUNT * .95) - 1] <= 6000, "errors": errors}


async def benchmark(args):
    if args.live:
        provider, model = live_target(args)
        async with httpx.AsyncClient(trust_env=False) as client:
            router = LLMRouter(mode="live", http_client=client)
            router.select_model(provider, model)
            return await samples(router)
    with TemporaryDirectory(prefix="hilum-m0-") as directory:
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock_provider)) as client:
            # The local adapter targets an in-process HTTP mock, with no sockets or secrets.
            router = LLMRouter(mode="local", replay_dir=directory, record=True, http_client=client,
                               chaos_check=lambda: False)
            router.select_model("ollama", "synthetic-m0")
            setup = await samples(router)
            if setup["soundness"] != "20/20":
                raise ValueError("synthetic cassette setup failed: " + json.dumps(setup["errors"]))
        replay = LLMRouter(mode="replay", replay_dir=directory)
        replay.select_model("ollama", "synthetic-m0")
        return await samples(replay)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--provider", choices=KEYS)
    parser.add_argument("--model")
    args = parser.parse_args()
    try:
        result = asyncio.run(benchmark(args))
    except Exception as exc:
        parser.exit(2, f"Benchmark unavailable ({type(exc).__name__}): "
                       + (str(exc) if isinstance(exc, ValueError) else "check provider and egress configuration") + "\n")
    print(json.dumps(result, sort_keys=True))
    fields = ("mode", "soundness", "p50_ms", "p95_ms", "p99_ms", "pass_p95_le_6s")
    print(" | ".join(fields))
    print(" | ".join(str(result[k]) for k in fields))
    return 0 if result["soundness"] == "20/20" and result["pass_p95_le_6s"] else 1


if __name__ == "__main__":
    sys.exit(main())
