"""Durable, opaque v1.2 tumor-board delivery over an injected async transport."""
import asyncio
import json
import os
import re
import secrets
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from referencing import Registry, Resource

from .crypto import keyed_subject_hash, private_handle, sign_envelope, verify_envelope
from .jcs import canonicalize, loads_strict, subject_hash


class OutboundDisclosureError(ValueError):
    """The outbound data or its stored envelope violates the opaque wire contract."""


class InboundAuthorityError(ValueError):
    """The event lacks an authentic signature or independent local authority."""


class RelayTransportError(Exception):
    """A transport failure or HTTP rejection, with a machine-readable relay code."""

    def __init__(self, status: int | None = None, code: str | None = None):
        super().__init__("Relay request failed")
        self.status = status
        self.code = code


class OutboxTransport(Protocol):
    async def request(
        self, method: str, path: str, *, payload: dict[str, Any] | None = None
    ) -> Any:
        """Return decoded JSON on success, or raise RelayTransportError."""


_VERSION = "1.2.0"
_CARD = "/.well-known/agent-card.json"
_THREADS = "/v1/threads"
_REQUEST_TIMEOUT = 10
_CLAIM_SECONDS = 90
_RESIGN_SECONDS = 240
_HASH = r"[0-9a-f]{64}"
_OPAQUE_ID = r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}"
_STAMP = (
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt](?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
    r"(?:\.[0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
_OFFSET = r"-P(?:([0-9]{1,9})D)?(?:T(?=[0-9])(?:([0-9]{1,9})H)?(?:([0-9]{1,9})M)?(?:([0-9]{1,9})S)?)?"
_PIXEL_PREFIXES = ("iVBORw0KGgo", "/9j/", "UklGR")
_SUBJECT_DOMAINS = {
    "board_ref_hash": "board",
    "appearance_ref_hash": "appearance",
    "episode_ref_hash": "episode",
    "assigning_authority_hash": "assigning_authority",
    "patient_ref_hash": "patient",
}
_HUMAN_ONLY = re.compile(
    r"\b(?:review_attestation|identity_confirmation|agenda_publication|identity_confirmed|"
    r"episode_confirmed|agenda_published|review_attested)\b", re.IGNORECASE
)
_ROLE_ALIASES = {
    "provider": "ordering_provider",
    "care_team": "care_navigator",
    "scheduler": "care_navigator",
}
_ACK_ROLES = frozenset({"ordering_provider", "covering_provider"})
_LIP_CREDENTIALS = frozenset({"MD", "DO", "PA", "NP"})
_SCHEMAS_V12 = Path(__file__).with_name("schemas") / "v1_2"
_AUTHZ_V12 = json.loads((_SCHEMAS_V12 / "authz-matrix.json").read_text(encoding="utf-8"))
_ROLES_V12 = {
    entry["role"]: entry
    for entry in json.loads((_SCHEMAS_V12 / "roles.json").read_text(encoding="utf-8"))["roles"]
}
_WIRE_SCHEMAS_V12 = {
    name: json.loads((_SCHEMAS_V12 / f"{name}.schema.json").read_text(encoding="utf-8"))
    for name in ("common", "thread-message")
}
_WIRE_REGISTRY_V12 = Registry().with_resources(
    (schema["$id"], Resource.from_contents(schema)) for schema in _WIRE_SCHEMAS_V12.values()
)
_WIRE_FORMATS = FormatChecker()


@_WIRE_FORMATS.checks("date-time", raises=ValueError)
def _check_wire_datetime(value):
    if not isinstance(value, str):
        return True
    if not re.fullmatch(_STAMP, value):
        return False
    datetime.fromisoformat(value.upper())
    return True


_MESSAGE_VALIDATOR_V12 = Draft202012Validator(
    _WIRE_SCHEMAS_V12["thread-message"],
    registry=_WIRE_REGISTRY_V12,
    format_checker=_WIRE_FORMATS,
)


def _require(condition):
    if not condition:
        raise OutboundDisclosureError("Data violates the opaque outbox contract")


def _object(value, required, optional=()):
    _require(type(value) is dict)
    _require(set(required) <= value.keys() <= (set(required) | set(optional)))


def _text(value, pattern):
    _require(type(value) is str)
    _require(
        not re.fullmatch(r"[012](\.[0-9]+){2,}", value)
        and not value.startswith(_PIXEL_PREFIXES)
        and not value.lower().startswith(("data:image/", "data:application/dicom"))
        and re.fullmatch(pattern, value)
    )


def _choice(value, *options):
    _require(type(value) is str and value in options)


def _identifier(value, pattern=_OPAQUE_ID):
    _text(value, pattern)
    # Application-provisioned identifiers and slugs must not be MRN/accession labels.
    _require(
        not value.isdecimal()
        and not re.match(r"(?:syn[-_.:]?)?(?:mrn|accession|acc)(?:[-_.:]|[0-9])", value, re.I)
    )


def _uuid(value):
    _text(value, r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
    return str(UUID(value))


def _uuid_v47(value):
    _text(value, r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[47][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}")
    return str(UUID(value))


def _integer(value, minimum, maximum=2**53 - 1):
    _require(type(value) is int and minimum <= value <= maximum)


def _timestamp(value):
    _text(value, _STAMP)
    try:
        return datetime.fromisoformat(value.upper())
    except ValueError as exc:
        raise OutboundDisclosureError("Invalid outbox timestamp") from exc


def _subject(subject):
    _object(subject, (*_SUBJECT_DOMAINS, "study_uid_hashes"))
    for field in _SUBJECT_DOMAINS:
        _text(subject[field], _HASH)
    studies = subject["study_uid_hashes"]
    _require(type(studies) is list and len(studies) <= 256)
    for study in studies:
        _text(study, _HASH)
    _require(len(set(studies)) == len(studies))


def _deadline(policy):
    _object(policy, ("anchor", "anchor_at", "tzid", "offsets", "on_reanchor"))
    _choice(policy["anchor"], "meeting_start")
    _choice(policy["on_reanchor"], "reschedule_active_timers")
    anchor = _timestamp(policy["anchor_at"])
    _text(policy["tzid"], r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z][A-Za-z0-9_+-]*)*")
    _require(len(policy["tzid"]) <= 128)
    try:
        zone = ZoneInfo(policy["tzid"])
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise OutboundDisclosureError("Invalid deadline time zone") from exc
    local = anchor.astimezone(zone)
    if not policy["anchor_at"].upper().endswith("Z"):
        _require(anchor.utcoffset() == local.utcoffset())
    offsets = policy["offsets"]
    _require(type(offsets) is list and 1 <= len(offsets) <= 16)
    for offset in offsets:
        _text(offset, _OFFSET)
        match = re.fullmatch(_OFFSET, offset)
        days, hours, minutes, seconds = (int(group or 0) for group in match.groups())
        _require(any((days, hours, minutes, seconds)))
        try:
            base = local.replace(tzinfo=None) - timedelta(days=days) if days else anchor.astimezone(UTC)
            _ = base - timedelta(hours=hours, minutes=minutes, seconds=seconds)
        except (ValueError, OverflowError) as exc:
            raise OutboundDisclosureError("Deadline offset is out of range") from exc
    _require(len(set(offsets)) == len(offsets))


def _thread_create(payload):
    _object(
        payload,
        ("contract_version", "thread_kind", "scenario_id", "subject", "participants", "discloses_result"),
        ("thread_id", "accession_hash", "deadline_policy", "manifest_revision"),
    )
    _choice(payload["contract_version"], _VERSION)
    _choice(payload["thread_kind"], "tb_case_appearance")
    _require(payload["discloses_result"] is False)
    _identifier(payload["scenario_id"], r"[a-z0-9][a-z0-9._-]{1,63}")
    _subject(payload["subject"])
    if "thread_id" in payload:
        _uuid(payload["thread_id"])
    if "accession_hash" in payload:
        _text(payload["accession_hash"], _HASH)
    if "manifest_revision" in payload:
        _integer(payload["manifest_revision"], 0, 2**31 - 1)
    participants = payload["participants"]
    _require(type(participants) is list and participants)
    for participant in participants:
        _object(participant, ("participant_id", "actor_type", "role"))
        _identifier(participant["participant_id"])
        _text(participant["role"], r"[a-z][a-z0-9_]{1,47}")
        _choice(participant["actor_type"], "human", "agent", "system")
    _require(len({p["participant_id"] for p in participants}) == len(participants))


def _manifest_update(payload):
    _object(
        payload,
        ("thread_id", "action", "board_ref_hash", "appearance_ref_hash", "manifest_revision"),
        ("order_index", "deadline_policy", "reason_code"),
    )
    _uuid(payload["thread_id"])
    _choice(payload["action"], "withdraw", "add_late", "reorder_unpresented")
    _text(payload["board_ref_hash"], _HASH)
    _text(payload["appearance_ref_hash"], _HASH)
    _integer(payload["manifest_revision"], 1, 2**31 - 1)
    if "order_index" in payload:
        _integer(payload["order_index"], 0)
    if "reason_code" in payload:
        _choice(
            payload["reason_code"],
            "case_withdrawn", "late_addition", "agenda_reordered",
            "meeting_reanchored", "patient_deferred", "duplicate_appearance",
        )


def validate_outbound_payload(event_kind: str, payload: Any) -> None:
    """Validate the complete payload. Use provisioned slugs and participant IDs."""
    _require(type(event_kind) is str)
    if event_kind == "thread_create":
        _thread_create(payload)
    elif event_kind == "manifest_update":
        _manifest_update(payload)
    else:
        raise OutboundDisclosureError("Unsupported outbox event kind")
    if "deadline_policy" in payload:
        _deadline(payload["deadline_policy"])


def build_opaque_subject(
    *, hmac_key: bytes, board_id: str, appearance_id: str, episode_id: str,
    assigning_authority: str, patient_id: str, study_uids: list[str], key_version: str = "v1",
) -> dict[str, Any]:
    """Hash local identifiers in distinct domains before they cross the outbox boundary."""
    values = (board_id, appearance_id, episode_id, assigning_authority, patient_id)
    subject = {
        field: keyed_subject_hash(hmac_key, domain, value, key_version=key_version)
        for (field, domain), value in zip(_SUBJECT_DOMAINS.items(), values, strict=True)
    }
    subject["study_uid_hashes"] = list(dict.fromkeys(
        keyed_subject_hash(hmac_key, "study", uid, key_version=key_version) for uid in study_uids
    ))
    _subject(subject)
    return subject


def _human_only(value):
    if isinstance(value, dict):
        return any(_human_only(key) or _human_only(item) for key, item in value.items())
    if isinstance(value, list):
        return any(map(_human_only, value))
    return isinstance(value, str) and bool(_HUMAN_ONLY.search(value))


def _inbound_variant(kind, body):
    if kind == "question":
        return "question.patient_directed" if "item_id" in body else "question.clinician_directed"
    if kind == "answer":
        return "answer.agent_proposed" if body.get("answered_by") == "agent_proposed" else "answer.human"
    if kind == "status":
        code = body.get("code")
        if not isinstance(code, str) or not code:
            raise InboundAuthorityError("Invalid relay status event")
        return f"status.{code}"
    return kind


def verify_inbound_relay_event(
    envelope: dict[str, Any], *, local_human_session_verifier: Callable[[dict], bool] | None = None,
    trusted_keys: Mapping[str, dict] | None = None,
    thread_kind: str = "tb_case_appearance",
    expected_open_gate: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a verified event without applying it.

    Supply locally pinned key bindings by kid:
    ``{"jwk": <public_jwk>, "participant_id": str, "actor_type": str, "role": str}``.
    System authority is reserved for the pinned relay key (which also signs
    ``/v1/human/actions`` envelopes on behalf of human senders, still gated by
    ``local_human_session_verifier``). Agent keys are bound to their registered sender
    identity, visibility and thread-kind rules are enforced from the packaged v1.2
    authorization matrix, approvals must match ``expected_open_gate`` (including the
    exact versioned subject digest), and every human or human-only event requires an
    independent local human session verifier.
    """
    if thread_kind not in ("tb_case_appearance", "actionable_finding"):
        raise InboundAuthorityError("Unsupported thread kind")
    try:
        encoded = canonicalize(envelope)
        event = loads_strict(encoded)
        try:
            _MESSAGE_VALIDATOR_V12.validate(event)
        except ValidationError as exc:
            raise InboundAuthorityError("Envelope violates v1.2 wire schema") from exc
        try:
            _uuid_v47(event["message_id"])
            _uuid(event["thread_id"])
            if "in_reply_to" in event:
                _uuid(event["in_reply_to"])
        except OutboundDisclosureError as exc:
            raise InboundAuthorityError("Envelope violates v1.2 wire schema") from exc
        if (
            not re.fullmatch(r"[A-Za-z0-9_.:-]{16,128}", event["idempotency_key"])
            or "\n" in event["nonce"]
            or "\r" in event["nonce"]
        ):
            raise InboundAuthorityError("Envelope violates v1.2 wire schema")
        if "hop_count" in event and thread_kind == "tb_case_appearance" and event["hop_count"] > 1:
            raise InboundAuthorityError("Tumor board hop_count exceeds limit")
        kid = event["signature"]["kid"]
        binding = None if trusted_keys is None else trusted_keys.get(kid)
        if not isinstance(binding, Mapping):
            raise InboundAuthorityError("Untrusted relay event signature")
        key = binding.get("jwk")
        if (
            not isinstance(key, dict)
            or "d" in key
            or key.get("kid") != kid
            or not verify_envelope(event, key)
        ):
            raise InboundAuthorityError("Untrusted relay event signature")
        sender = event["sender"]
        actor = sender["actor_type"]
        if (
            actor not in ("human", "agent", "system")
            or not all(isinstance(sender.get(field), str) and sender[field] for field in ("participant_id", "role"))
            or not isinstance(event["type"], str)
        ):
            raise InboundAuthorityError("Invalid relay event identity")
        if actor == "agent" and ("provenance" in event or "draft_provenance" in event):
            raise InboundAuthorityError("Agent-signed envelopes must omit provenance fields")
        if not isinstance(event["body"], dict):
            raise InboundAuthorityError("Invalid relay event body")
        visibility = event.get("visibility")
        if (
            not isinstance(visibility, dict)
            or not ({"scope"} <= visibility.keys() <= {"scope", "roles"})
            or visibility["scope"] not in ("clinical_only", "all_participants")
        ):
            raise InboundAuthorityError("Invalid relay event visibility")
        if "roles" in visibility and (
            not isinstance(visibility["roles"], list)
            or not all(isinstance(item, str) and item for item in visibility["roles"])
        ):
            raise InboundAuthorityError("Invalid relay event visibility roles")
        scope = visibility["scope"]
        bound_pid = binding.get("participant_id")
        bound_actor = binding.get("actor_type")
        bound_role = binding.get("role")
        if (
            not isinstance(bound_pid, str) or not bound_pid
            or not isinstance(bound_actor, str) or bound_actor not in ("human", "agent", "system")
            or not isinstance(bound_role, str) or not bound_role
        ):
            raise InboundAuthorityError("Trusted key must bind kid to sender identity")
        role = _ROLE_ALIASES.get(sender["role"], sender["role"])
        expected_role = _ROLE_ALIASES.get(bound_role, bound_role)
        is_relay_key = bound_actor == "system" and expected_role == "relay"
        if not (actor == "human" and is_relay_key):
            if sender["participant_id"] != bound_pid or actor != bound_actor or role != expected_role:
                raise InboundAuthorityError("Signing key is not bound to event sender")
        definition = _ROLES_V12.get(role)
        if definition is None:
            raise InboundAuthorityError("Unknown relay event role")
        if actor == "system":
            if role != "relay":
                raise InboundAuthorityError("System authority is reserved for the relay key")
            principal = "relay"
        else:
            if not definition.get(f"{actor}_actor_allowed"):
                raise InboundAuthorityError("Actor type not permitted for role")
            principal = f"{definition['side']}_{actor}"
        variant = _inbound_variant(event["type"], event["body"])
        rule = _AUTHZ_V12["rules"].get(variant)
        if rule is None:
            raise InboundAuthorityError("Unsupported relay event type")
        if role in rule.get("deny_roles", ()) or actor in rule.get("deny_actor_types", ()):
            raise InboundAuthorityError("Sender role or actor denied for event type")
        allowed_thread_kinds = rule.get("thread_kinds")
        if allowed_thread_kinds is not None and thread_kind not in allowed_thread_kinds:
            raise InboundAuthorityError("Event type not permitted for thread kind")
        allowed_scopes = rule.get("allow", {}).get(principal)
        if not allowed_scopes or scope not in allowed_scopes:
            raise InboundAuthorityError("Sender principal or visibility scope not permitted for event type")
        allow_roles = rule.get("allow_roles")
        if allow_roles is not None and role not in allow_roles.get(principal, ()):
            raise InboundAuthorityError("Sender role not permitted for event type")
        if thread_kind == "tb_case_appearance":
            tb_rules = _AUTHZ_V12["thread_kinds"]["tb_case_appearance"]
            if variant not in tb_rules["allow"] or scope != tb_rules["scope"]:
                raise InboundAuthorityError("Event type or visibility scope not permitted on tumor board thread")
            if variant in ("approval", "approval_request"):
                gate_type = event["body"].get("gate_type")
                if not isinstance(gate_type, str) or gate_type not in tb_rules["gate_types"]:
                    raise InboundAuthorityError("Gate type not permitted on tumor board thread")
        if variant == "finding" and role != "radiologist":
            raise InboundAuthorityError("Findings require radiologist role")
        if variant == "status.acknowledged":
            actor_display = event["body"].get("actor_display")
            actor_cred = event["body"].get("actor_credential")
            if (
                not definition.get("may_acknowledge")
                or role not in _ACK_ROLES
                or actor_cred not in _LIP_CREDENTIALS
                or not isinstance(actor_display, str)
                or not actor_display.strip()
            ):
                raise InboundAuthorityError("Named accountable clinician with eligible credential required")
            if not is_relay_key:
                if (
                    binding.get("actor_display") != actor_display
                    or binding.get("actor_credential") != actor_cred
                ):
                    raise InboundAuthorityError("Clinician identity must match registered signing key")
        if variant == "approval":
            body = event["body"]
            allowed_keys = {"gate_type", "target_id", "decision", "subject_hash", "fhir_version_ref", "reason"}
            required_keys = {"gate_type", "target_id", "decision", "subject_hash"}
            if not (required_keys <= body.keys() <= allowed_keys):
                raise InboundAuthorityError("Approval body must bind gate_type, target_id, decision, and subject_hash")
            gate_type = body["gate_type"]
            if not isinstance(gate_type, str) or gate_type not in definition.get("may_approve", ()):
                raise InboundAuthorityError("Role may not approve gate")
            if body["decision"] not in ("approved", "rejected"):
                raise InboundAuthorityError("Invalid approval decision")
            if not isinstance(body["target_id"], str) or not body["target_id"].strip():
                raise InboundAuthorityError("Invalid approval target_id")
            if not isinstance(body["subject_hash"], str) or not re.fullmatch(_HASH, body["subject_hash"]):
                raise InboundAuthorityError("Invalid approval subject_hash")
            if not isinstance(expected_open_gate, Mapping):
                raise InboundAuthorityError("Approval requires expected open gate binding")
            if (
                expected_open_gate.get("thread_id") != event["thread_id"]
                or expected_open_gate.get("gate_type") != gate_type
                or expected_open_gate.get("target_id") != body["target_id"]
            ):
                raise InboundAuthorityError("Approval does not match expected open gate")
            if thread_kind == "tb_case_appearance":
                board_ref = expected_open_gate.get("board_ref_hash")
                appearance_ref = expected_open_gate.get("appearance_ref_hash")
                manifest_rev = expected_open_gate.get("manifest_revision")
                if (
                    not isinstance(board_ref, str) or not re.fullmatch(_HASH, board_ref)
                    or not isinstance(appearance_ref, str) or not re.fullmatch(_HASH, appearance_ref)
                    or type(manifest_rev) is not int or manifest_rev < 0
                ):
                    raise InboundAuthorityError("Invalid expected tumor board gate subject")
                expected_digest = subject_hash({
                    "board_ref_hash": board_ref,
                    "appearance_ref_hash": appearance_ref,
                    "manifest_revision": manifest_rev,
                })
                if "subject_hash" in expected_open_gate and expected_open_gate["subject_hash"] != expected_digest:
                    raise InboundAuthorityError("Expected gate subject_hash disagrees with versioned TB subject")
            else:
                expected_digest = expected_open_gate.get("subject_hash")
                if not isinstance(expected_digest, str) or not re.fullmatch(_HASH, expected_digest):
                    raise InboundAuthorityError("Invalid expected gate subject_hash")
            if body["subject_hash"] != expected_digest:
                raise InboundAuthorityError("Approval subject_hash does not match expected open gate")
        if variant == "close" and event["body"].get("reason") == "human_withdraw" and actor != "human":
            raise InboundAuthorityError("Human withdrawal requires human actor")
        if actor == "human" or _human_only(event):
            if (
                actor != "human"
                or local_human_session_verifier is None
                or local_human_session_verifier(loads_strict(encoded)) is not True
            ):
                raise InboundAuthorityError("Independent local human authority is required")
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError) as exc:
        if isinstance(exc, InboundAuthorityError):
            raise
        raise InboundAuthorityError("Invalid relay event") from exc
    return event


def _bridge_enabled():
    return os.getenv("TBP_HILUM_BRIDGE_ENABLED", "0").strip() == "1"


def _with_rejections(summary, rejected_ids):
    if rejected_ids:
        summary.update(rejected=len(rejected_ids), rejected_event_ids=rejected_ids)
    return summary


def _now():
    return datetime.now(UTC)


def _stamp(now):
    return now.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _json(data):
    return canonicalize(data).decode("utf-8")


def _authn(value):
    _object(value, ("issuer", "subject_sha256", "auth_time", "method"))
    _text(value["issuer"], r"[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,255}")
    _text(value["subject_sha256"], _HASH)
    _timestamp(value["auth_time"])
    _choice(value["method"], "oidc", "dev_jwt", "smart_pkce", "link+dob")


_SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
    event_id TEXT PRIMARY KEY NOT NULL,
    event_kind TEXT NOT NULL CHECK (event_kind IN ('thread_create', 'manifest_update')),
    thread_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence >= 0),
    wire_sequence INTEGER CHECK (wire_sequence IS NULL OR wire_sequence >= 1),
    payload_json TEXT NOT NULL,
    signed_envelope_json TEXT,
    signed_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'RETRY', 'DELIVERED', 'SUPERSEDED', 'REJECTED')),
    attempts INTEGER NOT NULL DEFAULT 0,
    auth_failures INTEGER NOT NULL DEFAULT 0,
    receipt_json TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    claimed_by TEXT,
    claimed_at REAL,
    UNIQUE (thread_id, sequence)
);
"""


# Client errors that no retry can fix. A 409 is terminal only once reconciliation has failed.
_PERMANENT_HTTP = frozenset({400, 404, 422})
_MAX_AUTH_RETRIES = 5


class _ClaimLost(Exception):
    """Another worker now owns this row."""


class _AmbiguousDeliveryError(RelayTransportError):
    """Reconciliation failed after a prior POST whose relay acceptance is unknown."""


class OpaqueOutbox:
    """An async queue for one tb_bridge principal on a durable SQLite file.

    Enqueue performs only local I/O. Run flush from a background worker. All
    workers sharing a file must use the same dedicated sender and signing key.
    Include that sender in each thread's participants for retry reconciliation.

    Permanent client rejections (400, 404, 422, and a 409 that cannot be reconciled
    as delivered or superseded) are REJECTED at once. Auth failures (401, 403) and any
    other client error retry, but only for ``max_auth_retries`` attempts in total, so
    no row can hold its thread's FIFO forever.
    """

    def __init__(
        self, db_path: str | Path, *, participant_id: str, private_jwk: dict,
        authn: dict, transport: OutboxTransport, max_auth_retries: int = _MAX_AUTH_RETRIES,
    ):
        if type(max_auth_retries) is not int or max_auth_retries < 1:
            raise ValueError("max_auth_retries must be a positive integer")
        _identifier(participant_id)
        _identifier(private_jwk["kid"])
        _authn(authn)
        self._path = Path(db_path).absolute()
        self._transport = transport
        self._sender = {"participant_id": participant_id, "role": "tb_bridge", "actor_type": "agent"}
        self._authn = authn.copy()
        self._public_jwk = {name: private_jwk[name] for name in ("kty", "crv", "kid", "x")}
        self._key = private_handle(private_jwk, self._public_jwk["kid"])
        self._max_auth_retries = max_auth_retries

    async def _write(self, operation):
        return await asyncio.to_thread(self._transaction, operation)

    def _transaction(self, operation):
        db = sqlite3.connect(self._path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            db.execute(_SCHEMA)
            db.execute("""CREATE INDEX IF NOT EXISTS outbox_rejected_creates ON outbox(thread_id)
                          WHERE event_kind='thread_create' AND status='REJECTED'""")
            columns = {r["name"] for r in db.execute("PRAGMA table_info(outbox)").fetchall()}
            if "auth_failures" not in columns:
                db.execute("ALTER TABLE outbox ADD COLUMN auth_failures INTEGER NOT NULL DEFAULT 0")
            result = operation(db)
            db.commit()
            return result
        finally:
            db.close()

    async def enqueue(self, event_kind: str, payload: dict, *, event_id: str | None = None) -> str:
        """Persist a validated event and return its stable UUID.

        A thread create without a thread_id uses its event_id as the thread_id.
        A UUID supplied by the caller makes re-enqueue idempotent.
        """
        validate_outbound_payload(event_kind, payload)
        id_validator = _uuid_v47 if event_kind == "manifest_update" else _uuid
        event_id = str(uuid4()) if event_id is None else id_validator(event_id)
        thread_id = _uuid(payload.get("thread_id", event_id))
        document = _json({**payload, "thread_id": thread_id})

        def insert(db):
            previous = db.execute("SELECT * FROM outbox WHERE event_id=?", (event_id,)).fetchone()
            if previous is not None:
                if (previous["event_kind"], previous["payload_json"]) != (event_kind, document):
                    raise ValueError("Outbox event ID already belongs to another payload")
                return
            sequence = 0
            status, error = "PENDING", None
            if event_kind == "manifest_update":
                rejected = db.execute(
                    """SELECT 1 FROM outbox WHERE thread_id=? AND sequence=0
                       AND event_kind='thread_create' AND status='REJECTED'""",
                    (thread_id,),
                ).fetchone()
                if rejected:
                    status, error = "REJECTED", "thread_create_rejected"
                sequence = db.execute(
                    "SELECT coalesce(max(sequence), 0) + 1 FROM outbox WHERE thread_id=?", (thread_id,)
                ).fetchone()[0]
            now = _stamp(_now())
            db.execute(
                """INSERT INTO outbox
                   (event_id,event_kind,thread_id,sequence,payload_json,status,last_error,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (event_id, event_kind, thread_id, sequence, document, status, error, now, now),
            )

        await self._write(insert)
        return event_id

    async def _claim(self, worker, cutoff):
        def claim(db):
            now = _now()
            row = db.execute(
                """SELECT q.* FROM outbox q
                   WHERE q.status IN ('PENDING','RETRY') AND q.updated_at < ?
                     AND (q.claimed_by IS NULL OR q.claimed_at <= ?)
                     AND NOT EXISTS (
                         SELECT 1 FROM outbox p WHERE p.thread_id=q.thread_id AND p.sequence<q.sequence
                         AND NOT (
                             p.status IN ('DELIVERED', 'SUPERSEDED')
                             OR (p.event_kind='manifest_update' AND p.status='REJECTED' AND p.wire_sequence IS NULL)
                         )
                     )
                   ORDER BY q.attempts ASC, q.rowid ASC LIMIT 1""",
                (cutoff, now.timestamp() - _CLAIM_SECONDS),
            ).fetchone()
            if row is not None:
                db.execute(
                    """UPDATE outbox SET status='RETRY', attempts=attempts+1,
                       claimed_by=?, claimed_at=?, updated_at=? WHERE event_id=?""",
                    (worker, now.timestamp(), _stamp(now), row["event_id"]),
                )
            return row

        return await self._write(claim)

    @staticmethod
    def _update_claimed(db, row, worker, assignment, parameters):
        result = db.execute(
            f"""UPDATE outbox SET {assignment}, updated_at=?
                WHERE event_id=? AND status='RETRY' AND claimed_by=?""",
            (*parameters, _stamp(_now()), row["event_id"], worker),
        )
        if result.rowcount != 1:
            raise _ClaimLost()

    async def _owned_update(self, row, worker, assignment, parameters):
        await self._write(lambda db: self._update_claimed(db, row, worker, assignment, parameters))

    async def _next_wire_sequence(self, thread_id):
        def query(db):
            return db.execute(
                """SELECT coalesce(max(wire_sequence), 0) + 1 FROM outbox
                   WHERE thread_id=? AND event_kind='manifest_update' AND status='DELIVERED'""",
                (thread_id,),
            ).fetchone()[0]

        return await self._write(query)

    async def _finish(
        self,
        row,
        worker,
        status,
        *,
        receipt=None,
        error=None,
        preserve_sequence=False,
        clear_envelope=False,
        increment_auth_failure=False,
    ):
        sets = ["status=?", "receipt_json=?", "last_error=?", "claimed_by=NULL", "claimed_at=NULL"]
        params: list[Any] = [status, None if receipt is None else _json(receipt), error]
        if increment_auth_failure:
            sets.append("auth_failures=auth_failures+1")
        if clear_envelope:
            sets.extend(["wire_sequence=NULL", "signed_envelope_json=NULL", "signed_at=NULL"])
        elif status in ("SUPERSEDED", "REJECTED") and not preserve_sequence:
            sets.append("wire_sequence=NULL")

        def finish(db):
            self._update_claimed(db, row, worker, ", ".join(sets), params)
            if status == "REJECTED" and row["event_kind"] == "thread_create":
                return self._reject_thread_dependents(db, row["thread_id"])
            return []

        return await self._write(finish)

    @staticmethod
    def _reject_thread_dependents(db, thread_id=None) -> list[str]:
        # A specific create just failed, or a previous version crashed between commits.
        if thread_id is None:
            scope = """thread_id IN (SELECT thread_id FROM outbox
                       WHERE event_kind='thread_create' AND status='REJECTED')"""
            args = ()
        else:
            scope, args = "thread_id=?", (thread_id,)
        rows = db.execute(
            f"""UPDATE outbox
                SET status='REJECTED', wire_sequence=NULL, signed_envelope_json=NULL, signed_at=NULL,
                    last_error='thread_create_rejected', claimed_by=NULL, claimed_at=NULL, updated_at=?
                WHERE {scope} AND sequence > 0 AND status IN ('PENDING', 'RETRY')
                RETURNING thread_id, sequence, event_id""",
            (_stamp(_now()), *args),
        )
        # SQLite does not guarantee RETURNING order. Report dependents in FIFO order.
        return [r["event_id"] for r in sorted(rows, key=lambda r: (r["thread_id"], r["sequence"]))]

    def _payload(self, row):
        payload = loads_strict(row["payload_json"])
        validate_outbound_payload(row["event_kind"], payload)
        if row["event_kind"] == "thread_create":
            _require(_uuid(row["event_id"]) == row["event_id"] and payload.get("thread_id") == row["thread_id"])
            _require(_uuid(row["thread_id"]) == row["thread_id"])
            _require(
                row["sequence"] == 0 and row["wire_sequence"] is None
                and row["signed_envelope_json"] is None and row["signed_at"] is None
            )
        else:
            _require(_uuid_v47(row["event_id"]) == row["event_id"] and payload.get("thread_id") == row["thread_id"])
            _require(_uuid(row["thread_id"]) == row["thread_id"])
            _integer(row["sequence"], 1)
        return payload

    def _unsigned(self, row, payload, stamp, nonce, authn, wire_sequence):
        return {
            "contract_version": _VERSION,
            "type": "manifest_update",
            "thread_id": row["thread_id"],
            "message_id": row["event_id"],
            "idempotency_key": row["event_id"],
            "sequence": wire_sequence,
            "created_at": stamp,
            "nonce": nonce,
            "sender": self._sender,
            "authn": authn,
            "visibility": {"scope": "clinical_only"},
            "hop_count": 0,
            "body": {name: value for name, value in payload.items() if name != "thread_id"},
        }

    def _validate_signed(self, envelope, row, payload, wire_sequence):
        _integer(wire_sequence, 1)
        _require(type(envelope) is dict and verify_envelope(envelope, self._public_jwk))
        unsigned = {name: value for name, value in envelope.items() if name != "signature"}
        _timestamp(unsigned.get("created_at"))
        _text(unsigned.get("nonce"), r"[A-Za-z0-9_-]{21}[AQgw]")
        _authn(unsigned.get("authn"))
        expected = self._unsigned(
            row, payload, unsigned["created_at"], unsigned["nonce"], unsigned["authn"], wire_sequence
        )
        _require(canonicalize(unsigned) == canonicalize(expected))

    async def _request(self, method, path, *, row=None, worker=None, payload=None):
        if row is not None:
            await self._owned_update(row, worker, "claimed_at=?", (_now().timestamp(),))
        if not _bridge_enabled():
            raise RelayTransportError(code="bridge_disabled")
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT):
                return await self._transport.request(method, path, payload=payload)
        except OSError as exc:
            raise RelayTransportError() from exc

    @staticmethod
    def _canonical_participants(participants):
        if type(participants) is not list:
            return None
        normalized = []
        for item in participants:
            if type(item) is not dict or type(item.get("role")) is not str:
                return None
            normalized.append({**item, "role": _ROLE_ALIASES.get(item["role"], item["role"])})
        return normalized

    async def _find_thread(self, row, worker, payload):
        try:
            existing = await self._request("GET", f"{_THREADS}/{row['thread_id']}", row=row, worker=worker)
        except RelayTransportError as exc:
            if exc.status == 404:
                return None
            raise
        # Revision and deadlines can advance independently after creation,
        # but the relay revision is monotonic and never regresses below the queued create.
        immutable = (
            "thread_id", "contract_version", "thread_kind", "scenario_id", "subject",
            "accession_hash", "discloses_result",
        )
        if not isinstance(existing, dict) or any(existing.get(k) != payload.get(k) for k in immutable):
            raise RelayTransportError(409, "THREAD_ID_CONFLICT")
        if self._canonical_participants(existing.get("participants")) != self._canonical_participants(
            payload.get("participants")
        ):
            raise RelayTransportError(409, "THREAD_ID_CONFLICT")
        expected_revision = payload.get("manifest_revision", 0)
        existing_revision = existing["manifest_revision"] if "manifest_revision" in existing else 0
        if type(existing_revision) is not int or existing_revision < expected_revision:
            raise RelayTransportError(409, "THREAD_ID_CONFLICT")
        if existing_revision == expected_revision and existing.get("deadline_policy") != payload.get("deadline_policy"):
            raise RelayTransportError(409, "THREAD_ID_CONFLICT")
        return {"thread_id": row["thread_id"], "reconciled": True}

    async def _create(self, row, worker, payload):
        if row["attempts"]:
            receipt = await self._find_thread(row, worker, payload)
            if receipt is not None:
                return receipt
        try:
            result = await self._request("POST", _THREADS, row=row, worker=worker, payload=payload)
        except RelayTransportError as exc:
            if exc.status == 409:
                receipt = await self._find_thread(row, worker, payload)
                if receipt is not None:
                    return receipt
            raise
        if not isinstance(result, dict) or result.get("thread_id") != row["thread_id"]:
            raise RelayTransportError()
        return {"thread_id": row["thread_id"]}

    def _manifest_receipt(self, result, row):
        """Persist only the relay's opaque receipt fields."""
        if not isinstance(result, dict):
            raise RelayTransportError()
        seq, digest = result.get("relay_seq"), result.get("audit_hash")
        if type(seq) is not int or seq < 1 or type(digest) is not str or not re.fullmatch(_HASH, digest):
            raise RelayTransportError()
        return {
            "thread_id": row["thread_id"], "message_id": row["event_id"],
            "idempotency_key": row["event_id"], "relay_seq": seq, "audit_hash": digest,
        }

    async def _find_message(self, path, row, worker, payload, wire_sequence):
        result = await self._request("GET", path, row=row, worker=worker)
        if not isinstance(result, dict) or not isinstance(result.get("messages"), list):
            raise RelayTransportError()
        for entry in result["messages"]:
            envelope = entry.get("envelope") if isinstance(entry, dict) else None
            if isinstance(envelope, dict) and envelope.get("idempotency_key") == row["event_id"]:
                try:
                    self._validate_signed(envelope, row, payload, wire_sequence)
                except OutboundDisclosureError as exc:
                    raise RelayTransportError(409, "IDEMPOTENCY_CONFLICT") from exc
                return {**self._manifest_receipt(entry, row), "reconciled": True}
        return None

    async def _send_message(self, row, worker, payload, envelope):
        path = f"{_THREADS}/{row['thread_id']}/messages"
        wire_sequence = row["wire_sequence"]
        if envelope is not None:
            try:
                receipt = await self._find_message(path, row, worker, payload, wire_sequence)
            except RelayTransportError as exc:
                raise _AmbiguousDeliveryError(exc.status, exc.code) from exc
            if receipt is not None:
                return "DELIVERED", receipt
        now = _now()
        if envelope is None or (now - _timestamp(row["signed_at"])).total_seconds() > _RESIGN_SECONDS:
            if wire_sequence is None:
                wire_sequence = await self._next_wire_sequence(row["thread_id"])
            stamp = _stamp(now)
            unsigned = self._unsigned(row, payload, stamp, secrets.token_urlsafe(16), self._authn, wire_sequence)
            envelope = sign_envelope(unsigned, self._key, self._public_jwk["kid"])
            self._validate_signed(envelope, row, payload, wire_sequence)
            # The exact bytes, wire sequence, and signing time survive a crash before or during POST.
            await self._owned_update(
                row, worker, "wire_sequence=?, signed_envelope_json=?, signed_at=?",
                (wire_sequence, _json(envelope), stamp),
            )
        try:
            result = await self._request("POST", path, row=row, worker=worker, payload=envelope)
        except RelayTransportError as exc:
            if exc.status == 409 and exc.code == "IDEMPOTENCY_CONFLICT":
                try:
                    receipt = await self._find_message(path, row, worker, payload, wire_sequence)
                except RelayTransportError as recon_exc:
                    raise _AmbiguousDeliveryError(recon_exc.status, recon_exc.code) from recon_exc
                if receipt is not None:
                    return "DELIVERED", receipt
            if exc.status == 409 and exc.code == "SUBJECT_CHANGED":
                try:
                    receipt = await self._find_message(path, row, worker, payload, wire_sequence)
                except RelayTransportError as recon_exc:
                    raise _AmbiguousDeliveryError(recon_exc.status, recon_exc.code) from recon_exc
                if receipt is not None:
                    return "DELIVERED", receipt
                # _find_message confirmed this message was NOT accepted by the relay, so a failure
                # on the subsequent thread lookup is not an ambiguous delivery.
                existing = await self._request("GET", f"{_THREADS}/{row['thread_id']}", row=row, worker=worker)
                if (
                    isinstance(existing, dict)
                    and type(existing.get("manifest_revision")) is int
                    and existing["manifest_revision"] >= payload["manifest_revision"]
                ):
                    return "SUPERSEDED", {
                        "thread_id": row["thread_id"],
                        "message_id": row["event_id"],
                        "superseded": True,
                        "relay_manifest_revision": existing["manifest_revision"],
                    }
            raise
        if not isinstance(result, dict) or (result.get("thread_id"), result.get("message_id")) != (
            row["thread_id"], row["event_id"],
        ):
            raise RelayTransportError()
        return "DELIVERED", self._manifest_receipt(result, row)

    def _load(self, row):
        try:
            payload = self._payload(row)
            envelope = None
            if row["signed_envelope_json"] is not None:
                envelope = loads_strict(row["signed_envelope_json"])
                self._validate_signed(envelope, row, payload, row["wire_sequence"])
                _require(envelope["created_at"] == row["signed_at"])
            else:
                _require(row["signed_at"] is None and row["wire_sequence"] is None)
        except (TypeError, ValueError, RecursionError) as exc:
            if isinstance(exc, OutboundDisclosureError):
                raise
            raise OutboundDisclosureError("Invalid stored outbox data") from exc
        return payload, envelope

    async def flush(self) -> dict[str, Any]:
        """Deliver eligible events in per-thread sequence after negotiating v1.2."""
        rejected_ids = await self._write(self._reject_thread_dependents)

        def local_only(reason):
            return _with_rejections({"status": "local_only", "reason": reason}, rejected_ids)

        if not _bridge_enabled():
            return local_only("bridge_disabled")
        try:
            card = await self._request("GET", _CARD)
        except RelayTransportError as exc:
            return local_only("bridge_disabled" if exc.code == "bridge_disabled" else "relay_unavailable")
        versions = card.get("supported_contract_versions") if isinstance(card, dict) else None
        if not isinstance(versions, list) or "1.2.0" not in versions:
            return local_only("contract_incompatible")

        delivered = retry = 0
        unavailable = False
        superseded_ids: list[str] = []
        worker = uuid4().hex
        cutoff = _stamp(_now())
        while (row := await self._claim(worker, cutoff)) is not None:
            try:
                try:
                    payload, envelope = self._load(row)
                    if row["event_kind"] == "thread_create":
                        outcome, receipt = "DELIVERED", await self._create(row, worker, payload)
                    else:
                        outcome, receipt = await self._send_message(row, worker, payload, envelope)
                except OutboundDisclosureError:
                    await self._finish(row, worker, "REJECTED", error="outbound_disclosure")
                    raise
                except RelayTransportError as exc:
                    if exc.code == "bridge_disabled":
                        await self._finish(row, worker, "RETRY", error="bridge_disabled")
                        return local_only("bridge_disabled")
                    if exc.status is None or exc.status >= 500 or exc.status in (408, 429):
                        await self._finish(row, worker, "RETRY", error="relay_unavailable")
                        retry += 1
                        unavailable = True
                        continue
                    ambiguous = isinstance(exc, _AmbiguousDeliveryError)
                    if ambiguous:
                        # A prior POST may already have been accepted by the relay. Preserve
                        # wire_sequence and signed_envelope_json so later rows cannot reuse it.
                        if exc.status in _PERMANENT_HTTP or row["auth_failures"] + 1 >= self._max_auth_retries:
                            suffix = "ambiguous" if exc.status in _PERMANENT_HTTP else "ambiguous_exhausted"
                            await self._finish(
                                row, worker, "REJECTED",
                                error=f"relay_http_{exc.status}_{suffix}",
                                preserve_sequence=True,
                                increment_auth_failure=True,
                            )
                            rejected_ids.append(row["event_id"])
                            continue
                        await self._finish(
                            row, worker, "RETRY",
                            error=f"relay_http_{exc.status}",
                            increment_auth_failure=True,
                        )
                        retry += 1
                        continue
                    # _send_message has already tried message reconciliation and the superseded
                    # check, so a manifest_update 409 reaching here can never be delivered.
                    # A thread_create 409 stays bounded-retryable: its thread may still converge.
                    if exc.status in _PERMANENT_HTTP or (
                        exc.status == 409 and row["event_kind"] == "manifest_update"
                    ):
                        dependents = await self._finish(row, worker, "REJECTED", error=f"relay_http_{exc.status}")
                    elif row["auth_failures"] + 1 >= self._max_auth_retries:
                        dependents = await self._finish(
                            row, worker, "REJECTED",
                            error=f"relay_http_{exc.status}_exhausted",
                            increment_auth_failure=True,
                        )
                    else:
                        await self._finish(
                            row, worker, "RETRY",
                            error=f"relay_http_{exc.status}",
                            clear_envelope=row["event_kind"] == "manifest_update",
                            increment_auth_failure=True,
                        )
                        retry += 1
                        continue
                    rejected_ids.append(row["event_id"])
                    rejected_ids.extend(dependents)
                else:
                    if outcome == "SUPERSEDED":
                        await self._finish(row, worker, "SUPERSEDED", receipt=receipt, error="superseded_revision")
                        superseded_ids.append(row["event_id"])
                    else:
                        await self._finish(row, worker, "DELIVERED", receipt=receipt)
                        delivered += 1
            except _ClaimLost:
                continue
        if unavailable and delivered == 0 and not superseded_ids and not rejected_ids:
            return local_only("relay_unavailable")
        summary: dict[str, Any] = {"status": "flushed", "delivered": delivered, "retry": retry}
        if superseded_ids:
            summary["superseded"] = len(superseded_ids)
            summary["superseded_event_ids"] = superseded_ids
        return _with_rejections(summary, rejected_ids)
