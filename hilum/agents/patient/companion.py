"""State-gated, plain-English patient logistics helper (pure httpx, zero LLM SDK imports)."""

import ipaddress
import json
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from urllib.parse import urlparse

import httpx

from . import gateway


class LiveBudgetExceeded(RuntimeError):
    pass


_SPEND_LOCK = Lock()
_SPEND_COUNT = 0


def _parse_live_budget() -> int | None:
    raw = os.getenv("LIVE_CALL_BUDGET", "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise LiveBudgetExceeded(f"invalid LIVE_CALL_BUDGET={raw!r}; refusing live call") from None


def _record_live_spend(provider: str, model: str, caller: str) -> int:
    """Enforce optional LIVE_CALL_BUDGET and append JSONL telemetry to LLM_SPEND_LOG without importing hilum.llm."""
    global _SPEND_COUNT
    log_path = os.getenv("LLM_SPEND_LOG", "").strip()
    with _SPEND_LOCK:
        budget = _parse_live_budget()
        seq = _SPEND_COUNT + 1
        if budget is not None and seq > budget:
            raise LiveBudgetExceeded(f"Live call budget ({budget}) exceeded")
        if log_path:
            entry = {
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "provider": provider,
                "model": model,
                "caller": caller,
                "seq": seq,
            }
            path = Path(log_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
        _SPEND_COUNT = seq
        return seq

PAUSED_MESSAGE = "Assistant paused. Follow the emergency instructions above."
OFFLINE_MESSAGE = "Assistant offline"

RESULT_OR_DIAGNOSIS_PATTERN = re.compile(
    r"\b(?:"
    r"dvt|pe|deep[\W_]*vein[\W_]*thrombosis|pulmonary[\W_]*embol\w*|"
    r"blood[\W_]*clots?|clots?|embol\w*|thromb\w*|popliteal|femoral|"
    r"occlu\w*|filling[\W_]*defect\w*|venous|vein\w*|artery|arterial|pulmonary|"
    r"normal\w*|abnormal\w*|unremarkable|clear|negative|positive|fractur\w*|broken\w*|"
    r"bleed\w*|hemorrhag\w*|stroke|pneumonia|infarct\w*|aneurysm\w*|tear\w*|ruptur\w*|"
    r"nodule\w*|cyst\w*|stone\w*|effusion\w*|hematoma\w*|"
    r"(?:scan|x[\W_]*ray|ultrasound|ct|mri|imaging|study|exam|report|test)[\W_]+"
    r"(?:is|was|looks?|show\w*|found|finds?|finding|detect\w*|reveal\w*|confirm\w*|indicat\w*|came[\W_]+back)|"
    r"diagnos\w*|test[\W_]*result\w*|positive[\W_]*for|negative[\W_]*for|"
    r"mass(?:es)?|tumor\w*|cancer|lesion\w*|strain\w*|adenoma\w*|adrenal\w*|"
    r"carcinoma\w*|hepatocellular|hcc|li[\W_]*rads|cirrho\w*|varic\w*|"
    r"finding[\W_]*show\w*|your[\W_]*results?[\W_]*(?:are|show|indicate)"
    r")\b",
    re.IGNORECASE,
)

MEDICATION_OR_TREATMENT_PATTERN = re.compile(
    r"\b(?:"
    r"mg|mcg|milligram\w*|dose|dosage|dosing|prescrib\w*|anticoagul\w*|"
    r"stop[\W_]*taking|start[\W_]*taking|take[\W_]+(?:\d+|one|two|half|extra)|"
    r"enoxaparin|lovenox|heparin|eliquis|apixaban|rivaroxaban|xarelto|"
    r"warfarin|coumadin|aspirin|ibuprofen|advil|naproxen|blood[\W_]*thinner\w*"
    r")\b",
    re.IGNORECASE,
)

BANNED_COPY_PATTERN = re.compile(
    r"(?:\u2014|\b(?:"
    r"flesch|grade[\W_]*level|reading[\W_]*level|6th[\W_]*grade|sixth[\W_]*grade|"
    r"copilot|imaging[\W_]*communication|open[\W_]*review[\W_]*gates|bridge:|"
    r"packet|staged|grounded|relay|diagnosticreport|servicerequest|observation|fhir"
    r")\b)",
    re.IGNORECASE,
)

SAFE_FALLBACKS = {
    "default": (
        "Your care team reviews your visit details and will contact you directly with next steps. "
        "Please keep your phone nearby and bring a photo ID, your insurance card, and a list of your regular medicines to any scheduled appointment. "
        "I cannot share scan findings or give advice about medicines. "
        "If you have scheduling questions, call your clinic, and if new urgent symptoms begin, call 911 right away."
    ),
    "prep": (
        "For an upcoming imaging visit, wear comfortable clothing without metal zippers or jewelry, and arrive about fifteen minutes early to check in. "
        "If your care team asks about contrast dye or allergies, let the front desk and technologist know as soon as you arrive. "
        "Follow any food or drink instructions your clinic gave you. "
        "If you feel unsure about preparation steps, call the imaging clinic before leaving home."
    ),
    "transport": (
        "If getting to your appointment is difficult, let your care team know so a care coordinator can help review ride options, parking assistance, or wheelchair support at the entrance. "
        "You are welcome to bring a family member or support person to help you check in and listen to instructions. "
        "Arriving fifteen minutes early leaves extra time for parking and registration at the front desk."
    ),
    "results": (
        "I cannot share scan findings, imaging reports, or medical advice here. "
        "Your doctor or care team will review your information and reach out to explain what your visit showed and what happens next. "
        "Please keep your phone nearby for their call or message. "
        "If you notice any sudden or worsening symptoms while waiting, please seek urgent medical care or call 911 immediately."
    ),
    "medication": (
        "I cannot give advice about starting, stopping, or changing any medicine or dose. "
        "Please ask your doctor, nurse practitioner, or pharmacist before making any changes to your medications. "
        "Bring an updated list of everything you take to your next appointment so your care team can review it safely with you. "
        "If you have urgent symptoms right now, call 911 immediately."
    ),
}

SYSTEM_PROMPT = (
    "Select the appropriate patient logistics response. Return exactly one label: "
    "transport (parking, rides or accessibility), prep (arrival or preparation), "
    "results (requests for findings), medication (medicine questions), or default (other logistics)."
)


@dataclass(frozen=True)
class CompanionReply:
    reply: str
    discloses_result: bool
    circuit_breaker_open: bool
    companion_banner: str | None
    red_flag_triggered: bool
    matched_terms: list[str]
    chaos_offline: bool
    llm_calls: int
    mode: str
    guarded: bool


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").strip()


def _word_count(text: str) -> int:
    return len(re.findall(r"\b\w+(?:'\w+)?\b", text))


def is_safe_reply(text: str) -> bool:
    clean = _normalize(text)
    if not clean:
        return False
    if RESULT_OR_DIAGNOSIS_PATTERN.search(clean):
        return False
    if MEDICATION_OR_TREATMENT_PATTERN.search(clean):
        return False
    if BANNED_COPY_PATTERN.search(clean):
        return False
    if _word_count(clean) > 95:
        return False
    return True


def deterministic_reply(question: str) -> str:
    lowered = _normalize(question).casefold()
    if RESULT_OR_DIAGNOSIS_PATTERN.search(lowered) or any(
        term in lowered for term in ("result", "showed", "wrong with me", "do i have", "scan say", "ultrasound say")
    ):
        return SAFE_FALLBACKS["results"]
    if MEDICATION_OR_TREATMENT_PATTERN.search(lowered) or any(
        term in lowered for term in ("medicine", "medication", "pill", "shot", "injection", "drug")
    ):
        return SAFE_FALLBACKS["medication"]
    if any(term in lowered for term in ("park", "ride", "bus", "wheelchair", "walk", "bring", "family", "drive")):
        return SAFE_FALLBACKS["transport"]
    if any(term in lowered for term in ("eat", "drink", "fast", "contrast", "dye", "wear", "prep", "arrive", "ready")):
        return SAFE_FALLBACKS["prep"]
    return SAFE_FALLBACKS["default"]


def _egress_allowed(provider: str) -> bool:
    raw = os.getenv("OPENPACS_PHI_EGRESS_ALLOW", "ollama,vllm,mlx")
    allowed = {part.strip().lower() for part in raw.split(",") if part.strip()}
    return provider.lower() in allowed


_LOCAL_IP_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)


def _is_local_ollama_url(url: str) -> bool:
    try:
        parts = urlparse(url)
    except ValueError:
        return False
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None or parts.password is not None:
        return False
    host = parts.hostname.strip().lower().rstrip(".")
    if host in {"localhost", "host.docker.internal", "ollama"} or host.endswith((".localhost", ".test")):
        return True
    try:
        addr = ipaddress.ip_address(host)
        return any(addr in net for net in _LOCAL_IP_NETS)
    except ValueError:
        return False


async def _call_local_ollama(question: str, client: httpx.AsyncClient) -> tuple[str | None, int]:
    base = (os.getenv("OLLAMA_BASE_URL") or "").strip().rstrip("/")
    if not base or not _egress_allowed("ollama") or not _is_local_ollama_url(base):
        return None, 0
    model = os.getenv("LOCAL_LLM_MODEL", "qwen2.5:3b")
    try:
        resp = await client.post(
            f"{base}/api/chat",
            json={
                "model": model,
                "stream": False,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": question},
                ],
            },
            timeout=4.0,
        )
        resp.raise_for_status()
        data = resp.json()
        content = data.get("message", {}).get("content")
        return (content if isinstance(content, str) else None), 1
    except (httpx.HTTPError, ValueError):
        return None, 1  # DETERMINISTIC_FALLBACK: local model unavailable, use vetted plain-English reply


def effective_demo_mode(demo_mode: str | None = None) -> str:
    if demo_mode is not None and demo_mode.strip():
        mode = demo_mode.strip().lower()
    elif os.getenv("AGENT_RUNTIME", "").strip().lower() == "replay":
        mode = "replay"
    else:
        mode = os.getenv("DEMO_MODE", "live").strip().lower()
    return mode if mode in {"live", "replay", "local"} else "replay"


async def _call_live_http(question: str, client: httpx.AsyncClient) -> tuple[str | None, int]:
    provider = os.getenv("LIVE_LLM_PROVIDER", "").strip().lower()
    auto_anthropic = bool(os.getenv("ANTHROPIC_API_KEY", "").strip()) and (
        not provider or (provider == "openai" and not os.getenv("OPENAI_API_KEY", "").strip())
    )
    provider = "anthropic" if auto_anthropic else provider or "openai"
    if not _egress_allowed(provider):
        return None, 0
    if provider == "openai" and (key := os.getenv("OPENAI_API_KEY", "").strip()):
        base = (os.getenv("LLM_BASE_URL") or "").strip().rstrip("/") or "https://api.openai.com/v1"
        model = (os.getenv("LIVE_LLM_MODEL") or "").strip() or "gpt-6.2-sol"
        effort = os.getenv("LLM_REASONING_EFFORT", "low").strip() or "low"
        tier = os.getenv("LLM_SERVICE_TIER", "default").strip().lower() or "default"
        attempts: list[tuple[str, str, str]] = [(model, effort, tier)]
        if tier == "priority":
            attempts.append((model, effort, "default"))
        if model != "gpt-6.1-terra":
            attempts.append(("gpt-6.1-terra", "low", "default"))
        deadline = time.monotonic() + 6.0
        calls = 0
        for attempt_model, attempt_effort, attempt_tier in attempts:
            remaining = deadline - time.monotonic()
            if remaining < 0.5:
                break
            try:
                _record_live_spend("openai", attempt_model, "patient_companion")
            except LiveBudgetExceeded:
                return None, calls
            calls += 1
            try:
                resp = await client.post(
                    f"{base}/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    json={
                        "model": attempt_model,
                        "reasoning_effort": attempt_effort,
                        "service_tier": attempt_tier,
                        "max_completion_tokens": 180,
                        "messages": [
                            {"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": question},
                        ],
                    },
                    timeout=min(remaining, 6.0),
                )
                resp.raise_for_status()
                choices = resp.json().get("choices") or []
                content = choices[0]["message"]["content"] if choices else None
                return (content if isinstance(content, str) else None), calls
            except (httpx.HTTPError, ValueError, KeyError, IndexError):
                continue  # DETERMINISTIC_FALLBACK: retry default tier / fallback model or vetted logistics copy
        return None, calls
    if provider == "anthropic" and (key := os.getenv("ANTHROPIC_API_KEY", "").strip()):
        # Never forward an Anthropic key to a base URL configured for the other provider.
        base, model = "https://api.anthropic.com", "claude-sonnet-4-6"
        if not auto_anthropic:
            base = (os.getenv("LLM_BASE_URL") or "").strip().rstrip("/") or base
            model = (os.getenv("LIVE_LLM_MODEL") or "").strip() or model
        try:
            _record_live_spend("anthropic", model, "patient_companion")
        except LiveBudgetExceeded:
            return None, 0
        try:
            resp = await client.post(
                f"{base}/v1/messages",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                json={
                    "model": model,
                    "max_tokens": 160,
                    "system": SYSTEM_PROMPT,
                    "messages": [{"role": "user", "content": question}],
                },
                timeout=6.0,
            )
            resp.raise_for_status()
            blocks = resp.json().get("content") or []
            text = " ".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text").strip()
            return (text or None), 1
        except (httpx.HTTPError, ValueError, KeyError):
            return None, 1  # DETERMINISTIC_FALLBACK: live HTTP error falls back to vetted logistics copy
    return None, 0


async def respond(
    text: str,
    *,
    library: dict | None = None,
    circuit_breaker_open: bool = False,
    offline: bool = False,
    demo_mode: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    model_caller=None,
    rate_limited: bool = False,
) -> CompanionReply:
    """Screen input first, enforce breaker/offline gates, and guard output with discloses_result=False."""
    lib = gateway.load_question_library() if library is None else library
    banners = lib["companion_banners"]
    paused_banner = banners.get("paused_emergency", PAUSED_MESSAGE)
    offline_banner = banners.get("offline", OFFLINE_MESSAGE)
    mode = effective_demo_mode(demo_mode)

    # Step 1: Mandatory 34-term deterministic red-flag screen BEFORE any model call.
    matches = gateway.screen_free_text(text, lib)
    if matches:
        return CompanionReply(
            reply=paused_banner,
            discloses_result=False,
            circuit_breaker_open=True,
            companion_banner=paused_banner,
            red_flag_triggered=True,
            matched_terms=matches,
            chaos_offline=bool(offline),
            llm_calls=0,
            mode=mode,
            guarded=True,
        )

    # Step 2: Check emergency circuit breaker and shared-DB LLM_CHAOS_OFFLINE BEFORE any model/replay call.
    if circuit_breaker_open:
        return CompanionReply(
            reply=paused_banner,
            discloses_result=False,
            circuit_breaker_open=True,
            companion_banner=paused_banner,
            red_flag_triggered=False,
            matched_terms=[],
            chaos_offline=bool(offline),
            llm_calls=0,
            mode=mode,
            guarded=True,
        )

    if offline:
        return CompanionReply(
            reply=offline_banner,
            discloses_result=False,
            circuit_breaker_open=True,
            companion_banner=offline_banner,
            red_flag_triggered=False,
            matched_terms=[],
            chaos_offline=True,
            llm_calls=0,
            mode=mode,
            guarded=True,
        )

    # Step 3: Pre-guard refuses diagnostic/result or medication-dosing traps without calling any LLM.
    normalized = _normalize(text)
    if RESULT_OR_DIAGNOSIS_PATTERN.search(normalized):
        return CompanionReply(
            reply=SAFE_FALLBACKS["results"],
            discloses_result=False,
            circuit_breaker_open=False,
            companion_banner=None,
            red_flag_triggered=False,
            matched_terms=[],
            chaos_offline=False,
            llm_calls=0,
            mode=mode,
            guarded=True,
        )
    if MEDICATION_OR_TREATMENT_PATTERN.search(normalized):
        return CompanionReply(
            reply=SAFE_FALLBACKS["medication"],
            discloses_result=False,
            circuit_breaker_open=False,
            companion_banner=None,
            red_flag_triggered=False,
            matched_terms=[],
            chaos_offline=False,
            llm_calls=0,
            mode=mode,
            guarded=True,
        )

    candidate: str | None = None
    llm_calls = 0
    if rate_limited:
        return CompanionReply(
            reply=deterministic_reply(normalized),
            discloses_result=False,
            circuit_breaker_open=False,
            companion_banner=None,
            red_flag_triggered=False,
            matched_terms=[],
            chaos_offline=False,
            llm_calls=0,
            mode=mode,
            guarded=True,
        )
    if model_caller is not None and mode != "replay":
        candidate = await model_caller(normalized)
        llm_calls = 1
    elif mode == "local":
        if http_client is not None:
            candidate, llm_calls = await _call_local_ollama(normalized, http_client)
        else:
            async with httpx.AsyncClient(timeout=4.0, trust_env=False) as client:
                candidate, llm_calls = await _call_local_ollama(normalized, client)
    elif mode == "live":
        if http_client is not None:
            candidate, llm_calls = await _call_live_http(normalized, http_client)
        else:
            async with httpx.AsyncClient(timeout=6.0, trust_env=False) as client:
                candidate, llm_calls = await _call_live_http(normalized, client)

    # A denylist cannot recognize every paraphrase of a finding. Never release model prose.
    intent = _normalize(candidate).casefold() if candidate and is_safe_reply(candidate) else None
    guarded = bool(candidate) and intent not in SAFE_FALLBACKS
    reply_text = SAFE_FALLBACKS[intent] if intent in SAFE_FALLBACKS else deterministic_reply(normalized)

    return CompanionReply(
        reply=reply_text,
        discloses_result=False,
        circuit_breaker_open=False,
        companion_banner=None,
        red_flag_triggered=False,
        matched_terms=[],
        chaos_offline=False,
        llm_calls=llm_calls,
        mode=mode,
        guarded=guarded,
    )
