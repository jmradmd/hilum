"""State-gated, plain-English patient logistics helper (pure httpx, zero LLM SDK imports)."""

import os
import re
import unicodedata
from dataclasses import dataclass

import httpx

from . import gateway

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
    r"mass(?:es)?|tumor\w*|cancer|lesion\w*|"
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

# Reply to input the English guards cannot vet. Companion text is not forwarded to the care
# team unless it is a red flag, so this reply must not promise that anyone will read it.
# The Japanese line is a draft and needs the same clinical review as locales/ja.yaml.
SAFE_FALLBACKS["unsupported_language"] = (
    "This assistant can only answer in English. For questions, call 555-0100. "
    "If this is an emergency, call 911. "
    "このアシスタントは英語のみ対応しています。ご質問は 555-0100 にお電話ください。"
    "緊急の場合は911に電話してください。"
)

SYSTEM_PROMPT = (
    "You are a calm, plain-English patient logistics helper. "
    "Answer only non-emergency scheduling, arrival, preparation, parking, or what-happens-next questions in 55 to 80 words. "
    "Never share or guess medical test results or diagnoses, never give medication or treatment advice, "
    "never use technical jargon or em-dashes, and never mention reading levels."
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


def has_non_latin_letters(text: str) -> bool:
    """True when the text has letters outside the Latin script (Japanese, Chinese, Korean, ...).

    The result, medication and jargon guards below are English patterns. They cannot vet
    other scripts, so such text never reaches a model and such replies are never shown.
    """
    return any(
        unicodedata.category(ch).startswith("L") and not unicodedata.name(ch, "").startswith("LATIN ")
        for ch in _normalize(text)
    )


def _word_count(text: str) -> int:
    return len(re.findall(r"\b\w+(?:'\w+)?\b", text))


def is_safe_reply(text: str) -> bool:
    clean = _normalize(text)
    if not clean:
        return False
    if has_non_latin_letters(clean):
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


async def _call_local_ollama(question: str, client: httpx.AsyncClient) -> tuple[str | None, int]:
    base = os.getenv("OLLAMA_BASE_URL", "").strip().rstrip("/")
    if not base or not _egress_allowed("ollama"):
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


async def _call_live_http(question: str, client: httpx.AsyncClient) -> tuple[str | None, int]:
    provider = os.getenv("LIVE_LLM_PROVIDER", "openai").strip().lower()
    if not _egress_allowed(provider):
        return None, 0
    if provider == "openai" and (key := os.getenv("OPENAI_API_KEY", "").strip()):
        base = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        model = os.getenv("LIVE_LLM_MODEL", "gpt-4o-mini")
        try:
            resp = await client.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": question},
                    ],
                },
                timeout=6.0,
            )
            resp.raise_for_status()
            choices = resp.json().get("choices") or []
            content = choices[0]["message"]["content"] if choices else None
            return (content if isinstance(content, str) else None), 1
        except (httpx.HTTPError, ValueError, KeyError, IndexError):
            return None, 1  # DETERMINISTIC_FALLBACK: live HTTP error falls back to vetted logistics copy
    if provider == "anthropic" and (key := os.getenv("ANTHROPIC_API_KEY", "").strip()):
        base = os.getenv("LLM_BASE_URL", "https://api.anthropic.com").rstrip("/")
        model = os.getenv("LIVE_LLM_MODEL", "claude-haiku-4-5-20251001")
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
    locale: str | None = None,
) -> CompanionReply:
    """Screen input first, enforce breaker/offline gates, and guard output with discloses_result=False."""
    lib = gateway.load_question_library() if library is None else library
    banners = lib["companion_banners"]
    paused_banner = banners.get("paused_emergency", PAUSED_MESSAGE)
    offline_banner = banners.get("offline", OFFLINE_MESSAGE)
    mode = (demo_mode or os.getenv("DEMO_MODE", "live")).strip().lower()
    if mode not in {"live", "replay", "local"}:
        mode = "replay"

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
    # Non-Latin input (for example Japanese) cannot be vetted by the English guards: make no model
    # call and answer with fixed copy. The red-flag screen above has already run on this text.
    # A patient who chose another language on the phone also gets no model call, even in Latin script
    # (French, Portuguese, ...): the guards are English only.
    if has_non_latin_letters(normalized) or locale not in (None, "en"):
        return CompanionReply(
            reply=SAFE_FALLBACKS["unsupported_language"],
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

    # Step 4: Post-guard strictly enforces discloses_result=False, no dosing advice, no jargon/em-dashes.
    guarded = False
    if not candidate or not is_safe_reply(candidate):
        reply_text = deterministic_reply(normalized)
        guarded = bool(candidate)
    else:
        reply_text = " ".join(_normalize(candidate).split())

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
