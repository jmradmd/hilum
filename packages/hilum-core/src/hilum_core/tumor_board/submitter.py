"""Deterministic submission checks and quarantined proposals."""

from re import fullmatch

from .common import (
    IDENTIFIER, OFFSET, SHA256, TEXT, TIMESTAMP, TZID, Harness, array, closed, compute_deadline_at,
    parse_timestamp, tool, utc_iso,
)

REQUIRED_FIELDS = {
    "board_ref_hash": "MISSING_BOARD",
    "patient_ref_hash": "MISSING_PATIENT",
    "assigning_authority_hash": "MISSING_ASSIGNING_AUTHORITY",
    "question": "MISSING_QUESTION",
}
REQUEST_STATUSES = ("draft", "submitted", "needs_clarification", "scheduled", "withdrawn")
_PENDING = frozenset({"submitted", "needs_clarification", "scheduled"})
STATUS = {"enum": list(REQUEST_STATUSES)}
PROPOSAL_KIND = {"enum": ["submit_for_review", "update_submission", "withdraw_submission"]}


def _check_required(submission):
    missing, invalid = [], []
    for field, code in REQUIRED_FIELDS.items():
        value = submission.get(field)
        if not value or not value.strip():
            missing.append(code)
        elif field.endswith("_hash") and not fullmatch(SHA256["pattern"], value):
            invalid.append(field)
    return {"complete": not (missing or invalid), "missing": missing, "invalid": invalid}


def _cutoff_status(meeting_start, tzid, cutoff_offset, now):
    cutoff = compute_deadline_at(meeting_start, tzid, cutoff_offset)
    current = parse_timestamp(now)
    if current >= parse_timestamp(meeting_start):
        status = "meeting_started"
    else:
        status = "open" if current < cutoff else "closed"
    return {"status": status, "cutoff_at": utc_iso(cutoff)}


def _duplicates(request_key, submissions):
    pending = sorted({item["request_id"] for item in submissions
                      if item["status"] in _PENDING and item["request_key"] == request_key})
    return {"duplicate": bool(pending), "pending_request_ids": pending}


def _render_status(request_id, status):
    return {"request_id": request_id, "status": status}


def _proposal(kind, subject_hash):
    return {"kind": kind, "subject_hash": subject_hash, "quarantined": True, "advisory": True,
            "origin": "deterministic"}


class SubmitterHarness(Harness):
    role_id = "tb_submitter"
    llm_enabled = False
    llm_mode = "disabled"

    def __init__(self, *, llm_enabled=False, audit_hook=None):
        if llm_enabled:
            raise PermissionError("tb-submitter disables all LLM calls")
        super().__init__({
            "form.check_required": tool(closed({"submission": closed(
                {**dict.fromkeys(REQUIRED_FIELDS, {"type": ["string", "null"]}),
                 "episode_ref_hash": SHA256, "history": TEXT, "diagnosis": TEXT},
                required=(),
            )}), _check_required),
            "calendar.cutoff_status": tool(closed({
                "meeting_start": TIMESTAMP, "tzid": TZID, "cutoff_offset": OFFSET, "now": TIMESTAMP,
            }), _cutoff_status),
            "request.duplicate_check": tool(closed({
                "request_key": IDENTIFIER,
                "submissions": array(closed({"request_id": IDENTIFIER, "request_key": IDENTIFIER, "status": STATUS})),
            }), _duplicates),
            "request.status_render": tool(closed({"request_id": IDENTIFIER, "status": STATUS}), _render_status),
            "proposal.create": tool(closed({"kind": PROPOSAL_KIND, "subject_hash": SHA256}), _proposal),
        }, audit_hook=audit_hook)

    def llm_slot(self, *args, **kwargs):
        raise PermissionError("tb-submitter disables all LLM calls")
