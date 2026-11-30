"""Translate supported voice and text phrases into viewer command envelopes."""

import re
from typing import Any

from jsonschema import ValidationError

from .engine import ViewerCommandError, make_command_failure, make_viewer_command
from .presets import CT_WINDOW_PRESETS, get_canonical_preset

_GRID_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4}


def interpret_utterance(
    text: str, current_modality: str | None = None, last_command_id: str | None = None
) -> dict[str, Any] | None:
    """Return a request, a viewer failure, or None for an unrecognized phrase."""
    save = re.fullmatch(
        r'\s*save(?: (?:this|the|hanging) protocol)?(?: as| named)?\s+(.+?)\s*',
        text, flags=re.IGNORECASE,
    )
    if save:
        name = save[1].strip().strip('"').strip()
        if name and name.casefold() not in {"as", "named", "this protocol", "the protocol", "hanging protocol"}:
            return make_viewer_command(
                "saveHangingProtocol", {"name": name, "scope": "user", "overwrite": False}
            )

    phrase = " ".join(re.findall(r"[^\W_]+|×", text.casefold()))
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
    preset_id = None
    if re.search(r"\b(?:cta pe|pe layout|chest ct pe)\b", phrase):
        preset_id = "cta-pe"
    elif re.search(r"\b(?:abdominal|abdomen) ct\b", phrase) and re.search(r"\bprior\b", phrase):
        preset_id = "abdomen-ct-prior"
    elif re.search(r"\bliver mri\b", phrase) or (
        (current_modality or "").upper() == "MR"
        and re.search(r"\b(?:prior compare|compare with prior)\b", phrase)
    ):
        preset_id = "liver-mri-multiphasic-prior"
    if preset_id:
        return make_viewer_command(
            "openpacs.applyHangingProtocol", {"protocol": get_canonical_preset(preset_id, linked)}
        )

    for preset in (*CT_WINDOW_PRESETS, "default", "series_default"):
        label = preset.replace("_", " ")
        if re.search(rf"\b(?:{label} windows?|windows? {label})\b", phrase):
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

    grid = re.search(r"\b([1-4]|one|two|three|four)\s*(?:by|x|×)\s*([1-4]|one|two|three|four)\b", phrase)
    if grid:
        rows, columns = (int(word) if word.isdigit() else _GRID_NUMBERS[word] for word in grid.groups())
        return make_viewer_command("setLayout", {"rows": rows, "columns": columns})
    return None
