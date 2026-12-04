"""Radiology preparation tools and an opt-in verbatim longitudinal sidecar."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import date
from hashlib import sha256

from jsonschema import Draft202012Validator

from hilum_core.grounding import V1V9Context

from .common import (
    BOOLEAN, DATE, IDENTIFIER, PRE_MODEL_CONTEXT, RESOLVED_EPISODES, SHA256, TEXT, ModelHarness,
    _has_relevance_hint, abstain, array, closed, tool, verify_model,
)

SIDECAR_MODE = "verbatim_longitudinal_sidecar"
_UID = {"type": "string", "pattern": r"^[0-9]+(?:\.[0-9]+)*$", "maxLength": 64}
_REF_FIELDS = ("study_uid", "series_uid", "sop_uid", "frame")
DICOM_REF = closed({
    "study_uid": _UID, "series_uid": _UID, "sop_uid": _UID,
    "frame": {"type": ["integer", "null"], "minimum": 1},
})
_PIN = closed({
    "unit_id": IDENTIFIER, "raw_start": {"type": "integer", "minimum": 0},
    "raw_end": {"type": "integer", "minimum": 1}, "sha256": SHA256,
})
VERBATIM_SPAN = closed({**_PIN["properties"], "text": TEXT})
_COORDINATES = {"lesion_id": IDENTIFIER, "column": IDENTIFIER, "study_date": DATE, "episode_id": IDENTIFIER}
_NULL = {"type": "null"}
_ROW = closed({
    **_COORDINATES,
    "cell_value": {"type": ["string", "null"]},
    "verbatim_span": {"anyOf": [VERBATIM_SPAN, _NULL]},
    "dicom_ref": {"anyOf": [DICOM_REF, _NULL]},
    "addendum_checked": BOOLEAN,
    "status": {"enum": ["verified", "abstained"]},
})
_ROW["allOf"] = [{
    "if": {"properties": {"status": {"const": "verified"}}},
    "then": {"properties": {"cell_value": TEXT, "verbatim_span": VERBATIM_SPAN,
                            "dicom_ref": DICOM_REF, "addendum_checked": {"const": True}}},
}]
SIDECAR_SCHEMA = closed({"rows": array(_ROW, minItems=1)})
_CLAIM_REF = closed(DICOM_REF["properties"], required=("study_uid", "series_uid", "sop_uid"))
_REFS = {"dicom_refs": array(_CLAIM_REF)}
_CITATION_SCHEMA = closed(_REFS)
_SIDECAR_CLAIM_SCHEMA = closed({**SIDECAR_SCHEMA["properties"], **_REFS})
_UNIT = closed({
    "unit_id": IDENTIFIER, "study_date": DATE, "event_date": DATE,
    "kind": {"enum": ["study", "report", "addendum", "lesion"]},
}, required=("unit_id", "study_date", "kind"))
_MODEL_REQUEST = Draft202012Validator(closed({"question": TEXT}, required=()))
_MODEL_RESPONSE = Draft202012Validator(SIDECAR_SCHEMA)
_COORDINATE_SCHEMA = Draft202012Validator(closed(_COORDINATES))
_DICOM_VALIDATOR = Draft202012Validator(DICOM_REF)
_SPAN_VALIDATOR = Draft202012Validator(VERBATIM_SPAN)
_BASE_CHECKS = frozenset({"V1", "V2", "V3", "V8", "V9"})


@dataclass(frozen=True)
class SidecarEvidence:
    """Authoritative span and DICOM coordinates associated with one sidecar cell."""

    unit_id: str
    raw_start: int
    raw_end: int
    dicom_ref: tuple[str, str, str, int | None]


@dataclass(frozen=True)
class RadiologistContext(V1V9Context):
    # Keys are (lesion_id, column, study_date, episode_id). Multiple distinct
    # bindings mean the cell is ambiguous and must abstain.
    sidecar_cells: Mapping[tuple[str, str, str, str], tuple[SidecarEvidence, ...]] = field(default_factory=dict)
    superseded_units: Mapping[str, str] = field(default_factory=dict)


def _ref_key(ref):
    return tuple(ref[field] for field in _REF_FIELDS)


def _canonical_ref(ref):
    return {field: value for field, value in ref.items() if value is not None}


def _span(source_units, unit_id, raw_start, raw_end):
    source = source_units.get(unit_id)
    if (not isinstance(source, str) or type(raw_start) is not int or type(raw_end) is not int
            or not 0 <= raw_start < raw_end <= len(source)):
        return None
    verbatim = source[raw_start:raw_end]
    try:
        digest = sha256(verbatim.encode("utf-8")).hexdigest()
    except UnicodeEncodeError:
        return None
    return {"unit_id": unit_id, "raw_start": raw_start, "raw_end": raw_end, "text": verbatim,
            "sha256": digest}


def _citation_ok(context, spans, refs):
    checks = _BASE_CHECKS | ({"V4"} if spans else set()) | ({"V5"} if refs else set())
    return verify_model(
        {"dicom_refs": [_canonical_ref(ref) for ref in refs]}, context, _CITATION_SCHEMA,
        required_checks=checks, spans=spans,
    )


def _timeline(units):
    for unit in units:
        date.fromisoformat(unit["study_date"])
        date.fromisoformat(unit.get("event_date", unit["study_date"]))
    return sorted(units, key=lambda unit: (unit["study_date"], unit.get("event_date", unit["study_date"]),
                                           unit["kind"], unit["unit_id"]))


def _timeline_build(units):
    return {"timeline": _timeline(units)}


def _since_last_board(prior_board_date, units):
    prior = date.fromisoformat(prior_board_date)
    groups = {"study": "new_studies", "addendum": "new_addenda", "lesion": "new_lesions"}
    result = {group: [] for group in groups.values()}
    for unit in _timeline(units):
        if unit["kind"] in groups and date.fromisoformat(unit.get("event_date", unit["study_date"])) > prior:
            result[groups[unit["kind"]]].append(unit)
    return result


def _latest_unit(unit_id, superseded_units):
    seen = set()
    while unit_id in superseded_units:
        if unit_id in seen:
            return None
        seen.add(unit_id)
        unit_id = superseded_units[unit_id]
    return unit_id


def _proposal(opt_in, kind, subject_hash):
    if opt_in is not True:
        return {"error": "OPT_IN_REQUIRED"}
    return {"opt_in": True, "kind": kind, "subject_hash": subject_hash, "advisory": True,
            "origin": "deterministic"}


def _binding(row):
    span = row["verbatim_span"]
    return SidecarEvidence(span["unit_id"], span["raw_start"], span["raw_end"], _ref_key(row["dicom_ref"]))


def _matches_abstained_evidence(row, bindings):
    span, ref = row["verbatim_span"], row["dicom_ref"]
    if span is None and ref is None:
        return True
    return any(
        (span is None or (binding.unit_id, binding.raw_start, binding.raw_end) ==
         (span["unit_id"], span["raw_start"], span["raw_end"]))
        and (ref is None or binding.dicom_ref == _ref_key(ref))
        for binding in bindings
    )


def _clean_row(row):
    return {**{field: row[field] for field in _COORDINATES}, "cell_value": None, "verbatim_span": None,
            "dicom_ref": None, "addendum_checked": False, "status": "abstained"}


def _model_evidence(context):
    """Give the model only the authoritative candidate slices for this case."""
    cells = []
    spans, refs = [], []
    for key, bindings in sorted(context.sidecar_cells.items()):
        coordinates = dict(zip(_COORDINATES, key, strict=True))
        if not _COORDINATE_SCHEMA.is_valid(coordinates):
            raise PermissionError("invalid authoritative sidecar coordinates")
        date.fromisoformat(coordinates["study_date"])
        candidates = []
        for binding in dict.fromkeys(bindings):
            span = _span(context.source_units, binding.unit_id, binding.raw_start, binding.raw_end)
            ref = dict(zip(_REF_FIELDS, binding.dicom_ref, strict=True))
            if not _SPAN_VALIDATOR.is_valid(span) or not _DICOM_VALIDATOR.is_valid(ref):
                raise PermissionError("invalid authoritative sidecar evidence")
            if _latest_unit(binding.unit_id, context.superseded_units) not in context.source_units:
                raise PermissionError("unverifiable superseding addendum")
            spans.append(span)
            refs.append(ref)
            candidates.append({"verbatim_span": span, "dicom_ref": ref})
        cells.append({**coordinates, "candidates": candidates})
    if not _citation_ok(context, spans, refs):
        raise PermissionError("unverified authoritative sidecar evidence")
    return cells


def _verify_rows(response, context):
    if not _MODEL_RESPONSE.is_valid(response):
        return None
    rows = response["rows"]
    spans = [row["verbatim_span"] for row in rows if row["verbatim_span"] is not None]
    refs = [_canonical_ref(row["dicom_ref"]) for row in rows if row["dicom_ref"] is not None]
    checks = _BASE_CHECKS | ({"V4"} if spans else set()) | ({"V5"} if refs else set())
    if not verify_model({**response, "dicom_refs": refs}, context, _SIDECAR_CLAIM_SCHEMA,
                        required_checks=checks, spans=spans):
        return None

    seen, covered = set(), set()
    resolved = []
    for row in rows:
        key = tuple(row[field] for field in _COORDINATES)
        if key in seen or key not in context.sidecar_cells:
            return None
        seen.add(key)
        lesion, _, study_date, episode = key
        scope = (lesion, study_date, episode)
        bindings = set(context.sidecar_cells[key])
        if row["status"] == "abstained":
            if not _matches_abstained_evidence(row, bindings):
                return None
            if len(bindings) == 1:
                covered.add((scope, next(iter(bindings)).unit_id))
            resolved.append((_clean_row(row), scope))
            continue
        binding = _binding(row)
        if binding not in bindings or row["cell_value"] != row["verbatim_span"]["text"]:
            return None
        if len(bindings) != 1:
            resolved.append((_clean_row(row), scope))
            continue
        covered.add((scope, binding.unit_id))
        resolved.append((row, scope))

    result = []
    for row, scope in resolved:
        if row["status"] == "verified":
            unit = row["verbatim_span"]["unit_id"]
            latest = _latest_unit(unit, context.superseded_units)
            if latest != unit:
                if (scope, latest) not in covered:
                    return None
                row = _clean_row(row)
        result.append(row)
    return result


class RadiologistHarness(ModelHarness):
    role_id = "tb_radiologist"

    def __init__(
        self, *, context=None, llm_enabled=False, provider=None, endpoint_url=None,
        transport=None, mtls_verified=False, audit_hook=None,
    ):
        if context is not None and not isinstance(context, RadiologistContext):
            raise TypeError("expected a RadiologistContext")
        self._case = (replace(deepcopy(context), **PRE_MODEL_CONTEXT, slot_mode=SIDECAR_MODE)
                      if context is not None else None)
        super().__init__({
            "evidence.timeline_build": tool(closed({"units": array(_UNIT)}), _timeline_build),
            "citation.resolve_to_pin": tool(closed({
                "verbatim_span": _PIN, "dicom_ref": DICOM_REF,
            }, required=()) | {"anyOf": [{"required": ["verbatim_span"]}, {"required": ["dicom_ref"]}]},
                self._resolve_to_pin),
            "kos.import_proposals": tool(closed({"dicom_refs": array(DICOM_REF, minItems=1, uniqueItems=True)}),
                                         self._kos_proposals),
            "since_last_board.diff": tool(closed({"prior_board_date": DATE, "units": array(_UNIT)}),
                                          _since_last_board),
            "preflight.run": tool(closed({
                "report_unit_ids": array(IDENTIFIER, uniqueItems=True),
                "dicom_refs": array(DICOM_REF, uniqueItems=True),
            }), self._preflight),
            "proposal.create": tool(closed({
                "opt_in": BOOLEAN, "kind": {"enum": ["key_image", "evidence_review", "review_addendum"]},
                "subject_hash": SHA256,
            }), _proposal),
        }, llm_enabled=llm_enabled, provider=provider, endpoint_url=endpoint_url,
           transport=transport, mtls_verified=mtls_verified, audit_hook=audit_hook)

    def _resolve_to_pin(self, verbatim_span=None, dicom_ref=None):
        failed = {"error": "UNVERIFIED_CITATION"}
        if self._case is None:
            return failed
        spans, refs = [], []
        if verbatim_span is not None:
            pin = _span(self._case.source_units, **{key: verbatim_span[key]
                                                  for key in ("unit_id", "raw_start", "raw_end")})
            if pin is None or pin["sha256"] != verbatim_span["sha256"]:
                return failed
            spans.append(pin)
        if dicom_ref is not None:
            refs.append(dicom_ref)
        if not _citation_ok(self._case, spans, refs):
            return failed
        result = {"status": "verified"}
        if spans:
            result["verbatim_span"] = spans[0]
        if refs:
            result["dicom_ref"] = refs[0]
        return result

    def _kos_proposals(self, dicom_refs):
        if self._case is None or not _citation_ok(self._case, (), dicom_refs):
            return {"error": "UNVERIFIED_DICOM_REFERENCE"}
        return {"proposals": [{"dicom_ref": ref, "advisory": True, "origin": "deterministic"}
                              for ref in dicom_refs]}

    def _preflight(self, report_unit_ids, dicom_refs):
        case = self._case
        if case is None:
            return {"ready": False, "blockers": ["CASE_EVIDENCE_REQUIRED"], "superseded_units": []}
        successors = {unit: _latest_unit(unit, case.superseded_units) for unit in report_unit_ids}
        superseded = sorted(unit for unit, successor in successors.items() if unit != successor)
        report_spans = [_span(case.source_units, unit, 0, len(source))
                        for unit in report_unit_ids if isinstance(source := case.source_units.get(unit), str)]
        checks = (
            (case.identity_status == "confirmed" and case.identity_revoked is False, "IDENTITY_NOT_CONFIRMED"),
            (case.episode_status in RESOLVED_EPISODES, "EPISODE_NOT_CONFIRMED"),
            (case.case_withdrawn is False, "CASE_WITHDRAWN"),
            (bool(dicom_refs) and _citation_ok(case, (), dicom_refs), "IMAGING_NOT_VERIFIED"),
            (bool(report_unit_ids) and len(report_spans) == len(report_unit_ids)
             and all(report_spans) and _citation_ok(case, report_spans, ()), "REPORTS_NOT_VERIFIED"),
            (all(successors[unit] in report_unit_ids for unit in superseded), "SUPERSEDING_ADDENDUM_MISSING"),
        )
        blockers = [code for valid, code in checks if not valid]
        return {"ready": not blockers, "blockers": blockers, "superseded_units": superseded}

    async def llm_slot(self, request, *, context=None):
        case = self._model_context(context if context is not None else self._case, mode=SIDECAR_MODE)
        if not isinstance(case, RadiologistContext):
            raise PermissionError("radiologist LLM slot requires authoritative sidecar metadata")
        if not _MODEL_REQUEST.is_valid(request) or _has_relevance_hint(request):
            raise PermissionError("invalid radiologist model input")
        cells = _model_evidence(case)
        if not cells:
            return abstain()
        response = await self._complete({**request, "cells": cells})
        rows = _verify_rows(response, case)
        if rows is None:
            return abstain()
        status = "verified" if any(row["status"] == "verified" for row in rows) else "abstained"
        return {"status": status, "rows": rows, "origin": "model"}
