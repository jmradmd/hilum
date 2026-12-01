"""Clinician-only operational suggestions, never an accountable receipt or a patient instruction."""

import json
import re
import unicodedata

from hilum.agents.patient import gateway
from .arsenal import ROOT

_generated = (
    (ROOT / "apps/shared/clinical-strings.ts").read_text().split("export const CLINICAL_STRINGS = ", 1)[1]
)
LIBRARY, _ = json.JSONDecoder().raw_decode(_generated)
SCAN_COMPLETE = LIBRARY["items"]["status.scan_complete"]

BARRIERS = {
    "transport": (
        r"rides?|bus(?:es)?|cars?|parking|transport(?:ation)?",
        "Arrange a ride, pickup or transport voucher.",
    ),
    "mobility": (
        r"wheelchairs?|walkers?|stairs?|crutch(?:es)?|knees?",
        "Arrange mobility assistance at arrival.",
    ),
    "caregiving": (
        r"child\s?care|kids?|elder\s?care|spouse|work",
        "Coordinate appointment timing with care or work commitments.",
    ),
    "contrast_worry": (
        r"contrast|dye|allerg(?:y|ies|ic)|kidneys?|iv|anxious|claustrophobi[ac]|afraid",
        "Coordinate contrast allergy and premedication review with the imaging team before scheduling.",
    ),
}


# Japanese has no spaces between words, so these match as substrings (no \b). Draft terms for
# review with locales/ja.yaml. Proposals stay English because the care team reads them.
BARRIERS_JA = {
    "transport": r"送迎|迎え|車(?!いす|椅子)|運転|バス|タクシー|駐車|交通手段|足がない",
    "mobility": r"車いす|車椅子|歩けな|歩くのが|杖|つえ|階段|膝|ひざ|足が不自由",
    "caregiving": r"子ども|子供|育児|保育|介護|世話|仕事|休めな",
    "contrast_worry": r"造影剤|アレルギー|腎臓|点滴|不安|怖い|こわい|閉所",
}


# Design decision B (2026-12-01): patient free text in a language other than English is NOT
# machine-translated. The care team cannot read it, so it is raised as a "language" barrier
# and a qualified medical interpreter is arranged (US language-access rules such as Section 1557).
LANGUAGE_BARRIER = (
    "Patient wrote in a language other than English. Arrange a qualified medical interpreter "
    "to review the message with the patient. No machine translation is provided."
)


def has_non_latin_letters(text):
    """True when the text has letters outside the Latin script (Japanese, Chinese, Korean, ...)."""
    return any(unicodedata.category(ch).startswith("L") and not unicodedata.name(ch, "").startswith("LATIN ")
               for ch in text)


def patient_input(message):
    return (
        message.get("type") in {"answer", "symptom_report"}
        and message.get("visibility", {}).get("scope") == "all_participants"
        and message.get("sender", {}).get("role") in {"patient", "patient_proxy"}
        and message["sender"].get("actor_type") == "human"
        and bool(message.get("body", {}).get("text"))
    )


def flagged(body):
    selected = {*body.get("selected_option_ids", []), body.get("selected_option_id")}
    options = LIBRARY["items"].get(body.get("item_id"), {}).get("options", [])
    return bool(
        gateway.screen_free_text(body.get("text", ""), LIBRARY)
        or body.get("possible_red_flag")
        or body.get("red_flag")
        or body.get("matched_terms")
        or any(o.get("red_flag") and o["id"] in selected for o in options)
    )


def analyze(text, *, possible_red_flag=False, locale=None):
    if flagged({"text": text, "possible_red_flag": possible_red_flag}):
        return {"possible_red_flag": True}
    text = unicodedata.normalize("NFKC", text).casefold()
    barriers = [key for key, (terms, _) in BARRIERS.items()
                if re.search(rf"\b(?:{terms})\b", text) or re.search(BARRIERS_JA[key], text)]
    details = {key: BARRIERS[key][1] for key in barriers}
    # Design decision B: interpreter, not machine translation. The phone's language catches
    # Latin-script languages (French, Portuguese, ...); the script check catches the rest.
    if has_non_latin_letters(text) or locale not in (None, "en"):
        barriers.append("language")
        details["language"] = LANGUAGE_BARRIER
    details["arrival"] = "Confirm appointment, arrival time and preparation with the imaging team."
    return {
        "barriers": barriers,
        "proposal": {
            "proposal_type": "scheduling_checklist",
            "summary": "Review scheduling and preparation.",
            "details": details,
            "barriers": barriers,
        },
        "status": {"code": "reminder", "note": "Review the scheduling checklist."},
        "discloses_result": False,
    }
