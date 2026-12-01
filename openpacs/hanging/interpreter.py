"""Translate supported voice and text phrases into viewer command envelopes."""

import re
from typing import Any

from jsonschema import ValidationError

from .engine import ViewerCommandError, make_command_failure, make_viewer_command
from .presets import CANONICAL_HANGING_PRESETS, CT_WINDOW_PRESETS, get_canonical_preset

_GRID_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4}
_LAYOUT_ALIASES = (
    (re.compile(r"\bside by side\b"), "1x2"),
    (re.compile(r"\b(?:single view|reset layout)\b"), "1x1"),
)
_WINDOW_ALIASES = (
    (re.compile(r"\bmediastinal\b"), "mediastinum"),
    (re.compile(r"\breset windows?\b"), "default window"),
)
_SAVE_PROTOCOL = re.compile(
    r'\s*save\s+(?:(?:(?:this|the|hanging)\s+)?(?:protocol|layout)(?:\s+(?:as|named))?|(?:as|named))\s+(.+?)\s*',
    flags=re.IGNORECASE,
)
_CHART_TERMS = re.compile(
    r"\b(?:clinical history|anticoagulation|allerg(?:y|ies)|creatinine|egfr|dimer|what is|why was)\b"
)
_PRIOR_COMPARISON = re.compile(r"\b(?:prior compare|compare with prior|show prior comparison)\b")
_SERIES_ALIASES = {
    "r": "right", "rt": "right", "l": "left", "lt": "left", "bil": "bilateral", "bilat": "bilateral",
    "gsv": "great saphenous", "ssv": "small saphenous", "cfv": "common femoral vein",
    "fv": "femoral vein", "sfv": "femoral vein", "pop": "popliteal", "ctpa": "pulmonary angiogram",
}
_SIDES = {"right", "left", "bilateral"}


def _normalize(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+|×", text.casefold()))


def _series_terms(phrase: str) -> set[str]:
    expanded = " ".join(_SERIES_ALIASES.get(word, word) for word in phrase.split())
    expanded = re.sub(r"\bgreater saphenous\b", "great saphenous", expanded)
    expanded = re.sub(r"\b(great|small) saphenous vein\b", r"\1 saphenous", expanded)
    expanded = re.sub(r"\bpre\s+contrast\b", "precontrast", expanded)
    expanded = re.sub(r"\bout\s+of\s+phase\b", "opposed phase", expanded)
    expanded = re.sub(r"\bportal venous\b", "portal", expanded)
    expanded = re.sub(r"\b(precontrast|arterial|portal|delayed) phase\b", r"\1", expanded)
    return set(expanded.split())


def _select_series(text: str, catalog: list[dict[str, Any]], modality: str) -> dict[str, Any] | None:
    number = re.search(r"\bseries\s+#?([+-]?\d+)\b", text, flags=re.IGNORECASE)
    if number:
        text = text[:number.start()] + text[number.end():]
    selector = re.sub(
        r"^(?:(?:please|can you|could you)\s+)?(?:open|show(?: me)?|pull up|switch to|go to|display|select)\b\s*",
        "",
        _normalize(text),
    )
    selector = re.sub(r"\b(?:the|images?|series)\b", "", selector)
    terms = _series_terms(selector)
    if not terms and not number:
        return None

    sides = terms & _SIDES
    abbreviations = {"fv", "sfv", "cfv"}.intersection(selector.split())
    vessel_doppler = "doppler" in terms and not terms.isdisjoint({"popliteal", "saphenous", "femoral"})
    matches = set()
    for row in catalog:
        if number and str(row.get("series_number", row.get("number"))) != number[1]:
            continue
        description = _series_terms(_normalize(row.get("description") or ""))
        if sides and sides != (description & _SIDES):
            continue
        if abbreviations & {"fv", "sfv"} and "common" in description:
            continue
        required = terms
        # "Doppler" in a vessel request may name the US exam, not a series label.
        if vessel_doppler and (row.get("modality") or modality).upper() in {"", "US"}:
            required = terms - {"doppler"}
        # Some labels give only the vessel name ("R common femoral").
        if abbreviations and description - _SIDES in ({"femoral"}, {"common", "femoral"}):
            required = required - {"vein"}
        if required <= description:
            matches.add(row.get("series_instance_uid") or row.get("uid"))
    if len(matches) == 1:
        uid = matches.pop()
        if uid:
            return make_viewer_command("selectSeries", {"series_instance_uid": uid})
    return None


def interpret_utterance(
    text: str, current_modality: str | None = None, last_command_id: str | None = None, *,
    series_catalog: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Return a request, a viewer failure, or None for an unrecognized phrase."""
    if "?" in text:
        return None
    save = _SAVE_PROTOCOL.fullmatch(text)
    if save:
        name = save[1].strip().strip('"').strip()
        if name and name.casefold() not in {
            "as", "named", "protocol", "layout", "this protocol", "the protocol", "hanging protocol",
        }:
            return make_viewer_command(
                "saveHangingProtocol", {"name": name, "scope": "user", "overwrite": False}
            )

    phrase = _normalize(text)
    if _CHART_TERMS.search(phrase):
        return None
    if phrase in {"undo", "undo that", "undo last command"}:
        try:
            return make_viewer_command("openpacs.undo", {"command_id": last_command_id})
        except ValidationError:
            return make_command_failure(
                "openpacs.undo", code="INVALID_PARAMS", message="No valid command ID to undo"
            )

    linked = bool(re.search(r"\b(?:linked|voi sync)\b", phrase)) and not re.search(
        r"\b(?:not linked|unlinked|no voi sync|voi sync off)\b", phrase
    )
    modality = (current_modality or "").upper()
    catalog = [
        row for row in series_catalog or ()
        if not modality or not row.get("modality") or row["modality"].upper() == modality
    ]
    preset_id = None
    if re.search(r"\b(?:cta pe|pe layout|chest ct pe)\b", phrase):
        preset_id = "cta-pe"
    elif re.search(r"\b(?:abdominal|abdomen) ct\b", phrase) and re.search(r"\bprior\b", phrase):
        preset_id = "abdomen-ct-prior"
    elif re.search(r"\bliver mri\b", phrase) or (
        modality == "MR" and _PRIOR_COMPARISON.search(phrase)
    ):
        preset_id = "liver-mri-multiphasic-prior"
    elif modality == "CT" and _PRIOR_COMPARISON.search(phrase):
        abdomen_terms = set(CANONICAL_HANGING_PRESETS["abdomen-ct-prior"]["study_match"]["description_any_of"])
        if abdomen_terms.intersection(phrase.split()) or any(
            abdomen_terms.intersection(_normalize(row.get("description") or "").split()) for row in catalog
        ):
            preset_id = "abdomen-ct-prior"
    if preset_id:
        return make_viewer_command(
            "openpacs.applyHangingProtocol", {"protocol": get_canonical_preset(preset_id, linked)}
        )

    window = "soft tissue window" if phrase == "soft tissue" else phrase
    for pattern, replacement in _WINDOW_ALIASES:
        window = pattern.sub(replacement, window)
    for preset in (*CT_WINDOW_PRESETS, "default", "series_default"):
        label = preset.replace("_", " ")
        if window == f"switch to {label}" or re.search(rf"\b(?:{label} windows?|windows? {label})\b", window):
            try:
                return make_viewer_command(
                    "setWindowPreset",
                    {"preset": "default" if preset == "series_default" else preset},
                    modality=current_modality,
                )
            except ViewerCommandError as exc:
                return make_command_failure(
                    "setWindowPreset", code=exc.code, message=exc.message, retryable=exc.retryable
                )

    layout = phrase
    for pattern, replacement in _LAYOUT_ALIASES:
        layout = pattern.sub(replacement, layout)
    grid = re.search(r"\b([1-4]|one|two|three|four)\s*(?:by|x|×)\s*([1-4]|one|two|three|four)\b", layout)
    if grid:
        rows, columns = (int(word) if word.isdigit() else _GRID_NUMBERS[word] for word in grid.groups())
        return make_viewer_command("setLayout", {"rows": rows, "columns": columns})
    return _select_series(text, catalog, modality) if catalog else None
