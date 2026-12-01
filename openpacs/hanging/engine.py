"""Validate viewer commands and resolve hanging protocols against DICOM metadata."""

import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, TypedDict
from uuid import uuid4

from jsonschema import Draft202012Validator, ValidationError
from referencing import Registry, Resource

from .presets import CANONICAL_HANGING_PRESETS, CT_WINDOW_PRESETS, SERIES_DEFAULT_PRESETS

_SCHEMA_DIR = Path(__file__).resolve().parents[2] / "hilum" / "protocol" / "v1"
_WINDOW_ERROR = "CT Hounsfield window presets are not valid on US studies"
_UID_PATTERN = re.compile(r"(?<![.\w])(?:(?:2\.25|1\.2\.840)(?:\.\d+)+|[12](?:\.\d+){3,})(?!\w)")
_WORD = re.compile(r"[^\W_]+")
type Metadata = Mapping[str, Any]
type Window = tuple[float | None, float | None]


class ViewerCommandError(ValueError):
    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class ViewportMatch(TypedDict):
    slot: int
    status: Literal["matched", "missing", "ambiguous"]
    study_instance_uid: str | None
    series_instance_uid: str | None
    voi: str
    voi_mode: Literal["preset", "series_default"]
    window_width: float | None
    window_center: float | None
    fallback_applied: bool


class HangingPlan(TypedDict):
    layout: dict[str, int]
    sync: dict[str, bool]
    viewports: list[ViewportMatch]
    ready: bool


def _load_schema(filename: str) -> dict[str, Any]:
    return json.loads((_SCHEMA_DIR / filename).read_text(encoding="utf-8"))


_HANGING_SCHEMA = _load_schema("hanging-protocol.v2.schema.json")
_VIEWER_SCHEMA = _load_schema("viewer-command.schema.json")
_COMMON_SCHEMA = _load_schema("common.schema.json")
_REGISTRY = Registry().with_resources(
    (schema["$id"], Resource.from_contents(schema))
    for schema in (_COMMON_SCHEMA, _HANGING_SCHEMA, _VIEWER_SCHEMA)
)
_HANGING_VALIDATOR = Draft202012Validator(_HANGING_SCHEMA)
_VIEWER_VALIDATOR = Draft202012Validator(
    _VIEWER_SCHEMA, registry=_REGISTRY, format_checker=Draft202012Validator.FORMAT_CHECKER
)
_FAILURE_VALIDATOR = _VIEWER_VALIDATOR.evolve(
    schema={"$ref": _VIEWER_SCHEMA["$id"] + "#/$defs/failure"}
)


def _reject_uids(value: Any) -> None:
    if isinstance(value, str) and _UID_PATTERN.search(value):
        raise ValidationError("Hanging protocols cannot contain DICOM UIDs")
    if isinstance(value, dict):
        for child in value.values():
            _reject_uids(child)
    elif isinstance(value, list):
        for child in value:
            _reject_uids(child)


def validate_hanging_protocol(protocol: dict) -> None:
    _HANGING_VALIDATOR.validate(protocol)
    _reject_uids(protocol)
    try:
        json.dumps(protocol, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValidationError("Hanging protocols must contain only JSON data") from exc


def validate_viewer_command(envelope: dict, *, modality: str | None = None) -> None:
    _VIEWER_VALIDATOR.validate(envelope)
    params = envelope.get("params")
    if params is None:
        return
    match envelope["command"]:
        case "openpacs.applyHangingProtocol" | "previewHangingProtocol":
            validate_hanging_protocol(params["protocol"])
            if modality:
                for viewport in params["protocol"]["viewports"]:
                    resolve_window_preset(viewport["voi"], modality=modality)
        case "setWindowPreset":
            resolve_window_preset(params.get("preset", params), modality=modality)


def make_command_failure(
    command: str, *, code: str, message: str, retryable: bool = False
) -> dict[str, Any]:
    envelope = {
        "ok": False, "command": command,
        "error": {"code": code, "message": message, "retryable": retryable},
    }
    _FAILURE_VALIDATOR.validate(envelope)
    return envelope


def make_viewer_command(
    command: str, params: dict[str, Any], *, modality: str | None = None
) -> dict[str, Any]:
    envelope = {
        "contract_version": "1.1.0", "protocol": "openpacs.viewer/1",
        "id": str(uuid4()), "command": command, "params": params,
    }
    validate_viewer_command(envelope, modality=modality)
    return envelope


def _number(value: Any) -> float | None:
    if isinstance(value, Sequence) and not isinstance(value, str):
        value = value[0] if value else None
    if isinstance(value, str):
        value = value.split("\\", 1)[0]
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def resolve_window_preset(
    preset: str | Mapping[str, Any],
    modality: str | None = None,
    *,
    window_width: Any = None,
    window_center: Any = None,
) -> Window:
    """Resolve named or numeric VOI, preserving series VOI for either default."""
    if isinstance(preset, str) and preset in SERIES_DEFAULT_PRESETS:
        return _number(window_width), _number(window_center)
    if isinstance(preset, Mapping) or preset in CT_WINDOW_PRESETS:
        if modality and modality.upper() == "US":
            raise ViewerCommandError("INVALID_PARAMS", _WINDOW_ERROR)
        if isinstance(preset, str):
            if modality and modality.upper() == "MR":
                raise ViewerCommandError("INVALID_PARAMS", "CT windows are unavailable on MRI", retryable=False)
            return CT_WINDOW_PRESETS[preset]
        width = _number(preset.get("window_width"))
        center = _number(preset.get("window_center"))
        if width is not None and width > 0 and center is not None:
            return width, center
    raise ViewerCommandError("INVALID_PARAMS", "Invalid window preset")


def _words(text: str) -> str:
    return " ".join(_WORD.findall(text.casefold()))


def _contains_any(description: str, tokens: Sequence[str]) -> bool:
    normalized = f" {_words(description)} "
    return any(f" {_words(token)} " in normalized for token in tokens if _words(token))


def _matches_study(study: Metadata, rules: Metadata) -> bool:
    if str(study.get("modality", "")).upper() != rules["modality"].upper():
        return False
    tokens = rules.get("description_any_of")
    return tokens is None or _contains_any(study.get("description") or "", tokens)


def _study_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            return date.fromisoformat(raw)
        except ValueError:
            try:
                return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
            except ValueError:
                return None
    return None


def select_prior_study(
    current_study: Metadata,
    candidate_priors: Iterable[Metadata],
    selector: str | Mapping[str, str],
    protocol_study_match: Metadata,
) -> Metadata | None:
    if isinstance(selector, Mapping):
        selector = selector["selector"]
    if selector == "none":
        return None
    if selector != "most_recent_matching":
        raise ViewerCommandError("INVALID_PARAMS", "Unknown prior study selector")

    patient_id = current_study.get("patient_id")
    current_date = _study_date(current_study.get("study_date"))
    best_prior = None
    best_date = None
    for prior in candidate_priors:
        if not patient_id or prior.get("patient_id") != patient_id:
            raise ViewerCommandError("PATIENT_MISMATCH", "Prior and current DICOM PatientID must match")
        prior_date = _study_date(prior.get("study_date"))
        if (
            current_date is not None and prior_date is not None and prior_date < current_date
            and (best_date is None or prior_date > best_date)
            and _matches_study(prior, protocol_study_match)
        ):
            best_prior, best_date = prior, prior_date
    return best_prior


def _orientation_plane(orientation: Any) -> str | None:
    if isinstance(orientation, str):
        orientation = orientation.split("\\")
    try:
        a, b, c, d, e, f = map(float, orientation)
    except (TypeError, ValueError, OverflowError):
        return None
    normal = (b * f - c * e, c * d - a * f, a * e - b * d)
    magnitude = math.hypot(*normal)
    if not math.isfinite(magnitude) or not magnitude:
        return None
    axis = max(range(3), key=lambda index: abs(normal[index]))
    return ("sagittal", "coronal", "axial")[axis] if abs(normal[axis]) / magnitude >= 0.95 else "oblique"


def _series_plane(series: Metadata) -> str | None:
    plane = str(series.get("plane") or "").lower()
    if plane in ("axial", "sagittal", "coronal", "oblique"):
        return plane
    plane = _orientation_plane(series.get("image_orientation_patient")) or _orientation_plane(
        series.get("orientation")
    )
    if plane:
        return plane
    description = series.get("description") or ""
    for plane, aliases in (
        ("axial", ("axial", "ax", "transverse")),
        ("sagittal", ("sagittal", "sag")),
        ("coronal", ("coronal", "cor")),
        ("oblique", ("oblique",)),
    ):
        if _contains_any(description, aliases):
            return plane
    return None


def _series_matches(study: Metadata, rule: Metadata) -> list[Metadata]:
    matches: dict[str, Metadata] = {}
    for series in study.get("series", ()):
        uid = series.get("series_instance_uid")
        modality = series.get("modality") or study.get("modality", "")
        if (
            uid and modality.upper() == rule["modality"].upper()
            and _series_plane(series) == rule["plane"]
            and (
                not rule.get("description_tokens")
                or _contains_any(series.get("description") or "", rule["description_tokens"])
            )
        ):
            matches.setdefault(uid, series)
    return list(matches.values())


def _fallback_series(
    preset_id: str | None, slot: int, study: Metadata, rule: Metadata
) -> tuple[list[Metadata], str | None]:
    if preset_id == "cta-pe" and slot == 1:
        axial = {**rule, "plane": "axial", "description_tokens": []}
        lung = _series_matches(study, {**axial, "description_tokens": ["lung"]})
        return lung or _series_matches(study, axial), "lung"
    if preset_id == "liver-mri-multiphasic-prior":
        phase = {**rule, "description_tokens": ["arterial", "portal", "venous"]}
        if not _series_matches(study, phase):
            token = "t1" if slot % 2 == 0 else "t2"
            return _series_matches(study, {**rule, "description_tokens": [token]}), "series_default"
    return [], None


def _match_slot(
    preset_id: str | None, slot: int, viewport: Metadata, study: Metadata | None
) -> ViewportMatch:
    rule = viewport["match"]
    voi = viewport["voi"]
    matches = _series_matches(study, rule) if study is not None else []
    fallback_applied = False
    if not matches and study is not None:
        matches, fallback_voi = _fallback_series(preset_id, slot, study, rule)
        if matches and fallback_voi is not None:
            voi = fallback_voi
            fallback_applied = True

    series = matches[0] if len(matches) == 1 else None
    study_uid = study.get("study_instance_uid") if study is not None else None
    width, center = (None, None)
    if series is not None and study_uid:
        width, center = resolve_window_preset(
            voi,
            modality=study.get("modality") or series.get("modality"),
            window_width=series.get("window_width"),
            window_center=series.get("window_center"),
        )
    return {
        "slot": slot,
        "status": "matched" if series is not None and study_uid else "ambiguous" if len(matches) > 1 else "missing",
        "study_instance_uid": study_uid,
        "series_instance_uid": series["series_instance_uid"] if series is not None and study_uid else None,
        "voi": voi,
        "voi_mode": "series_default" if voi in SERIES_DEFAULT_PRESETS else "preset",
        "window_width": width,
        "window_center": center,
        "fallback_applied": fallback_applied,
    }


def preview_hanging_protocol(
    protocol: dict, current_study: Metadata, candidate_priors: Iterable[Metadata] = ()
) -> HangingPlan:
    validate_hanging_protocol(protocol)
    rules = protocol["study_match"]
    current = current_study if _matches_study(current_study, rules) else None
    prior = None
    if current is not None:
        prior = select_prior_study(
            current, candidate_priors, protocol.get("prior", {}).get("selector", "none"), rules
        )
    # A saved or renamed copy retains fallback behavior if its slot rules are unchanged.
    preset_id = next(
        (key for key, preset in CANONICAL_HANGING_PRESETS.items()
         if protocol["viewports"] == preset["viewports"]),
        None,
    )
    studies = {"current": current, "prior": prior}
    viewports = [
        _match_slot(preset_id, slot, viewport, studies[viewport["study"]])
        for slot, viewport in enumerate(protocol["viewports"])
    ]
    resolved = [(match["study_instance_uid"], match["series_instance_uid"]) for match in viewports]
    # The CTA fallback can intentionally show the angio series with a second window.
    repeats_allowed = preset_id == "cta-pe" and viewports[1]["fallback_applied"]
    ready = all(match["status"] == "matched" for match in viewports) and (
        repeats_allowed or len(set(resolved)) == len(resolved)
    )
    return {"layout": dict(protocol["layout"]), "sync": dict(protocol["sync"]), "viewports": viewports, "ready": ready}


def compile_hanging_protocol(
    protocol: dict, current_study: Metadata, candidate_priors: Iterable[Metadata] = ()
) -> HangingPlan:
    """Return a resolved data-only plan. Apply it only when ready is true."""
    return preview_hanging_protocol(protocol, current_study, candidate_priors)
