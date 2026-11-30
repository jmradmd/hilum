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


def analyze(text, *, possible_red_flag=False):
    if flagged({"text": text, "possible_red_flag": possible_red_flag}):
        return {"possible_red_flag": True}
    text = unicodedata.normalize("NFKC", text).casefold()
    barriers = [key for key, (terms, _) in BARRIERS.items() if re.search(rf"\b(?:{terms})\b", text)]
    details = {key: BARRIERS[key][1] for key in barriers}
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
