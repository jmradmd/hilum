"""Deterministic coordination and two disjoint, post-identity model modes."""

import re

from jsonschema import Draft202012Validator

from .common import (
    BOOLEAN, DATE, IDENTIFIED, IDENTIFIER, IDENTITY_GUARD, OFFSET, RESOLVED_EPISODES, SHA256, TEXT,
    TIMESTAMP, TZID, VERDICT_MODE, ModelHarness, abstain, array, closed, compute_deadline_at, tool,
    utc_iso, verify_model,
)

ORDINARY_TRIAGE = "ordinary_triage"
TRIAGE_FLAGS = ("NEEDS_IMAGING", "NEEDS_CLARIFICATION", "POSSIBLE_DUPLICATE", "CUTOFF_AT_RISK")
EPISODE_VERDICTS = ("single_episode", "multiple_episodes", "needs_clarification", "abstain")
TRIAGE_SCHEMA = closed({"flags": array({"enum": list(TRIAGE_FLAGS)}, uniqueItems=True)})
VERDICT_SCHEMA = closed({"episode_verdict": {"enum": list(EPISODE_VERDICTS)}})
MODEL_SCHEMAS = {ORDINARY_TRIAGE: TRIAGE_SCHEMA, VERDICT_MODE: VERDICT_SCHEMA}
MODEL_FIELDS = ("question", "history", "diagnosis", "coordinator_notes")
_MODEL_REQUEST = Draft202012Validator(closed(dict.fromkeys(MODEL_FIELDS, TEXT)))
_PRIVATE_MARKERS = re.compile(
    r"\b(?:mrn|medical record number|study_uid|series_uid|sop_uid|dicom_ref|relevance_hint|report_text)\b"
    r"|(?<![\d.])[0-9]+(?:\.[0-9]+){2,}(?![\d.])", re.IGNORECASE,
)

_MANIFEST_ENTRY = closed({
    "appearance_ref_hash": SHA256,
    "episode_ref_hash": SHA256,
    "order_index": {"type": "integer", "minimum": 0},
    "status": {"enum": ["pending", "scheduled", "presented", "withdrawn"]},
})
_EPISODE_FIELDS = {
    "episode_ref_hash": SHA256, "patient_ref_hash": SHA256, "assigning_authority_hash": SHA256,
    "diagnosis_code": IDENTIFIER, "site_code": IDENTIFIER,
}
_EPISODE = closed(_EPISODE_FIELDS, required=("episode_ref_hash", "patient_ref_hash", "assigning_authority_hash"))
_TEMPLATES = {
    "missing_identity": ("MISSING_IDENTITY", closed({"appearance_ref_hash": SHA256})),
    "unconfirmed_episode": ("UNCONFIRMED_EPISODE", closed({
        "appearance_ref_hash": SHA256, "episode_ref_hash": SHA256,
    })),
    "missing_imaging": ("NEEDS_IMAGING", closed({"appearance_ref_hash": SHA256, "study_date": DATE})),
}


def _deadlines(anchor_at, tzid, offsets):
    return {"deadlines": [{"offset": offset, "due_at": utc_iso(compute_deadline_at(anchor_at, tzid, offset))}
                          for offset in offsets]}


def _needs_you(identity_status, episode_status, imaging_available, approaching_cutoff,
               identity_revoked=False, case_withdrawn=False):
    if case_withdrawn:
        return {"items": []}
    tests = (
        (identity_revoked or identity_status not in IDENTIFIED, "MISSING_IDENTITY"),
        (episode_status not in RESOLVED_EPISODES, "UNCONFIRMED_EPISODE"),
        (not imaging_available, "NEEDS_IMAGING"),
        (approaching_cutoff, "CUTOFF_AT_RISK"),
    )
    return {"items": [code for is_open, code in tests if is_open]}


def _preview_diff(incoming_manifest, current_manifest):
    incoming = {item["appearance_ref_hash"]: item for item in incoming_manifest}
    current = {item["appearance_ref_hash"]: item for item in current_manifest}
    if len(incoming) != len(incoming_manifest) or len(current) != len(current_manifest):
        return {"error": "DUPLICATE_APPEARANCE"}
    return {
        "added": sorted(incoming.keys() - current.keys()),
        "removed": sorted(current.keys() - incoming.keys()),
        "changed": [
            {"appearance_ref_hash": key,
             "fields": sorted(field for field in incoming[key] if incoming[key][field] != current[key][field])}
            for key in sorted(incoming.keys() & current.keys()) if incoming[key] != current[key]
        ],
    }


def _fill_template(template_id, slots):
    code, schema = _TEMPLATES[template_id]
    return {"template_id": template_id, "clarification_code": code,
            "parameters": {name: slots[name] for name in schema["required"]}}


def _duplicate_candidates(episode, candidates):
    matches = set()
    for candidate in candidates:
        if any(episode[key] != candidate[key] for key in ("patient_ref_hash", "assigning_authority_hash")):
            continue
        same_hash = episode["episode_ref_hash"] == candidate["episode_ref_hash"]
        same_codes = all(key in episode and episode[key] == candidate.get(key)
                         for key in ("diagnosis_code", "site_code"))
        if same_hash or same_codes:
            matches.add(candidate["episode_ref_hash"])
    return {"candidate_episode_ref_hashes": sorted(matches)}


def _export_preflight(identity_status, episode_status, imaging_verified, review_attested,
                      identity_revoked=False, case_withdrawn=False):
    checks = (
        (identity_status == "confirmed" and not identity_revoked, "IDENTITY_NOT_CONFIRMED"),
        (episode_status in RESOLVED_EPISODES, "EPISODE_NOT_CONFIRMED"),
        (imaging_verified, "IMAGING_NOT_VERIFIED"),
        (review_attested, "REVIEW_NOT_ATTESTED"),
        (not case_withdrawn, "CASE_WITHDRAWN"),
    )
    blockers = [code for valid, code in checks if not valid]
    return {"ready": not blockers, "blockers": blockers, "advisory": True}


def _proposal(kind, subject_hash):
    return {"kind": kind, "subject_hash": subject_hash, "advisory": True, "origin": "deterministic"}


def _minimized_request(request, context):
    payload = {field: request.get(field, "") for field in MODEL_FIELDS}
    if not _MODEL_REQUEST.is_valid(payload):
        raise PermissionError("tumor board model input requires plain-text fields")
    # Block identifiable evidence even if a caller copies it into an allowed text field.
    private = [unit for unit in context.source_units.values() if isinstance(unit, str) and unit.strip()]
    private.extend(uid for ref in context.case_dicom_index for uid in ref[:3] if isinstance(uid, str) and uid)
    private.extend(request[key] for key in ("mrn", "report_text", "study_uid", "series_uid", "sop_uid")
                   if isinstance(request.get(key), str) and request[key].strip())
    if any(_PRIVATE_MARKERS.search(value) or any(item in value for item in private) for value in payload.values()):
        raise PermissionError("tumor board model input contains restricted evidence")
    return payload


class CoordinatorHarness(ModelHarness):
    role_id = "tb_coordinator"

    def __init__(
        self, *, llm_enabled=False, provider=None, endpoint_url=None,
        transport=None, mtls_verified=False, audit_hook=None,
    ):
        super().__init__({
            "deadlines.compute": tool(closed({
                "anchor_at": TIMESTAMP, "tzid": TZID,
                "offsets": array(OFFSET, minItems=1, maxItems=16, uniqueItems=True),
            }), _deadlines),
            "needs_you.build": tool(closed({
                **IDENTITY_GUARD, "episode_status": IDENTIFIER,
                "imaging_available": BOOLEAN, "approaching_cutoff": BOOLEAN,
            }, required=("identity_status", "episode_status", "imaging_available", "approaching_cutoff")), _needs_you),
            "import.preview_diff": tool(closed({
                "incoming_manifest": array(_MANIFEST_ENTRY), "current_manifest": array(_MANIFEST_ENTRY),
            }), _preview_diff),
            "clarification.template_fill": tool({
                "oneOf": [closed({"template_id": {"const": name}, "slots": slots})
                          for name, (_, slots) in _TEMPLATES.items()],
            }, _fill_template),
            "episode.duplicate_candidates": tool(closed({
                "episode": _EPISODE, "candidates": array(_EPISODE),
            }), _duplicate_candidates),
            "export.preflight_check": tool(closed({
                **IDENTITY_GUARD, "episode_status": IDENTIFIER,
                "imaging_verified": BOOLEAN, "review_attested": BOOLEAN,
            }, required=("identity_status", "episode_status", "imaging_verified", "review_attested")), _export_preflight),
            "proposal.create": tool(closed({
                "kind": {"enum": ["request_clarification", "review_duplicate", "review_import"]},
                "subject_hash": SHA256,
            }), _proposal),
        }, llm_enabled=llm_enabled, provider=provider, endpoint_url=endpoint_url,
           transport=transport, mtls_verified=mtls_verified, audit_hook=audit_hook)

    async def llm_slot(self, request, *, context, mode=ORDINARY_TRIAGE):
        """Send a tagged triage request or the four-field episode verdict request."""
        if mode not in MODEL_SCHEMAS:
            raise PermissionError("unknown tumor board coordinator model mode")
        context = self._model_context(context, mode=mode)
        if not isinstance(request, dict):
            raise PermissionError("tumor board model input requires an object")
        payload = _minimized_request(request, context)
        checks = {"V1", "V3", "V8", "V9"}
        if mode == ORDINARY_TRIAGE:
            payload["mode"] = ORDINARY_TRIAGE
            checks.add("V2")
        response = await self._complete(payload)
        if not verify_model(response, context, MODEL_SCHEMAS[mode], required_checks=checks):
            return abstain()
        return {**response, "origin": "model"}
