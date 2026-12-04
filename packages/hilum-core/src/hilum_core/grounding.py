"""Canonical verbatim verification over authoritative case data."""
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cache
from hashlib import sha256
from importlib.resources import files

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable

from .jcs import canonicalize, loads_strict, subject_hash

_FHIR_REF = re.compile(r"([A-Z][A-Za-z0-9]*)/([A-Za-z0-9.-]{1,64})(?:/_history/([A-Za-z0-9.-]{1,64}))?")
_CHECKS = frozenset(f"V{index}" for index in range(1, 10))
_STATUS_REQUIRED_FHIR_TYPES = frozenset({
    "Observation", "DiagnosticReport", "ServiceRequest", "MedicationRequest",
    "MedicationStatement", "MedicationAdministration", "Procedure", "ImagingStudy",
    "DocumentReference", "Encounter", "Task", "Specimen", "CarePlan", "Appointment",
    "Communication", "CommunicationRequest", "Consent", "Composition", "Flag",
    "List",
})
_GOAL_VALID_LIFECYCLE_STATUSES = frozenset({
    "proposed", "planned", "accepted", "active", "on-hold", "completed", "cancelled", "rejected",
})
_CLINICAL_STATUS_REQUIRED_FHIR_TYPES = frozenset({"Condition", "AllergyIntolerance"})


def _has_fhir_codeable_status(value):
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, Mapping):
        if isinstance(value.get("text"), str) and value["text"].strip():
            return True
        coding = value.get("coding")
        if isinstance(coding, list):
            return any(
                isinstance(entry, Mapping) and isinstance(entry.get("code"), str) and entry["code"].strip()
                for entry in coding
            )
    return False
_CITATION_ARRAY_KEYS = frozenset({"fhir_refs", "imaging_refs", "dicom_refs", "guideline_refs", "verbatim_spans"})


@dataclass(frozen=True)
class V1V9Context:
    identity_status: str
    episode_status: str
    subject: object
    expected_subject_hash: str
    identity_revoked: bool = False
    case_withdrawn: bool = False
    slot_mode: str = ""
    source_units: Mapping[str, str] = field(default_factory=dict)
    # Each index entry is (study_uid, series_uid, sop_uid, frame), with
    # absent components represented as None. Prefixes must be indexed explicitly.
    case_dicom_index: frozenset[tuple] = frozenset()
    fhir_versions: Mapping[str, Mapping] = field(default_factory=dict)
    guideline_registry: frozenset[str | tuple[str, str]] = frozenset()
    schema: dict | None = None
    verbatim_mode: bool = True
    pre_gate_verified_text: str | None = None
    signed_text: str | None = None
    required_checks: frozenset[str] = frozenset()
    # A closed wire body can carry text without having fields for internal spans.
    verbatim_spans: tuple[Mapping, ...] = ()
    verified_text: str | None = None
    verified_texts: tuple[str, ...] = ()


@dataclass(frozen=True)
class VerbatimVerificationResult:
    ok: bool
    failed_checks: tuple[str, ...]
    cited_refs: tuple = ()


def _claims(value, fields):
    if isinstance(value, dict):
        for name, item in value.items():
            if name in fields:
                if not isinstance(item, list):
                    raise ValueError("expected a claims list")
                yield from item
            else:
                yield from _claims(item, fields)
    elif isinstance(value, list):
        for item in value:
            yield from _claims(item, fields)


def _span_valid(claim, source_units):
    source = source_units[claim["unit_id"]]
    start, end, text = claim["raw_start"], claim["raw_end"], claim["text"]
    return (
        isinstance(source, str) and isinstance(text, str)
        and type(start) is int and type(end) is int
        and 0 <= start < end <= len(source)
        and source[start:end].encode("utf-8") == text.encode("utf-8")
        and sha256(text.encode("utf-8")).hexdigest() == claim["sha256"]
    )


def _dicom_valid(ref, index):
    wire = "sop_instance_uid" in ref or "series_instance_uid" in ref
    if wire and {"study_uid", "series_uid", "sop_uid"}.intersection(ref):
        return False
    if any(not isinstance(ref[name], str) or not ref[name] for name in
           ("study_uid", "series_uid", "sop_uid", "sop_instance_uid", "series_instance_uid")
           if name in ref):
        return False
    frame = ref.get("frame")
    if "frame" in ref and (type(frame) is not int or frame < 1):
        return False
    if wire:
        sop, series = ref["sop_instance_uid"], ref.get("series_instance_uid")
        # SOP UID identifies the instance globally. Match the supplied series
        # when present and require the exact frame (including None).
        return any(sop == indexed_sop and frame == indexed_frame
                   and (series is None or series == indexed_series)
                   for _, indexed_series, indexed_sop, indexed_frame in index)
    study = ref["study_uid"]
    series, sop = ref.get("series_uid"), ref.get("sop_uid")
    if frame is not None and sop is None:
        return False
    return (study, series, sop, frame) in index


def _invalid_fhir_status(value):
    if isinstance(value, Mapping):
        return any(_invalid_fhir_status(item) for item in value.values())
    if isinstance(value, list):
        return any(_invalid_fhir_status(item) for item in value)
    return isinstance(value, str) and value.strip().lower() in {"entered-in-error", "refuted"}


def _fhir_valid(ref, versions, *, required):
    match = _FHIR_REF.fullmatch(ref)
    if match is None:
        return False
    resource_type, resource_id, version = match.groups()
    if required and version is None:
        return False
    observed = versions[ref]
    if not isinstance(observed, Mapping):
        return False
    if resource_type in _STATUS_REQUIRED_FHIR_TYPES:
        raw_status = observed.get("status")
        if not isinstance(raw_status, str) or not raw_status.strip():
            return False
    if resource_type == "Goal":
        lifecycle = observed.get("lifecycleStatus")
        if not isinstance(lifecycle, str) or lifecycle not in _GOAL_VALID_LIFECYCLE_STATUSES:
            return False
    if resource_type in _CLINICAL_STATUS_REQUIRED_FHIR_TYPES:
        if not _has_fhir_codeable_status(observed.get("clinicalStatus")):
            return False
    return (
        observed.get("resourceType") == resource_type
        and observed.get("id") == resource_id
        and (version is None or (
            observed["meta"]["versionId"] == version
            and ("version_id" not in observed or observed["version_id"] == version)
        ))
        and not any(_invalid_fhir_status(observed.get(key)) for key in
                    ("status", "lifecycleStatus", "clinicalStatus", "verificationStatus"))
    )


def _guideline_valid(ref, registry):
    if isinstance(ref, str):
        return ref in registry or any(
            ref in (f"{entry[0]}@{entry[1]}", f"{entry[0]}-v{entry[1]}")
            for entry in registry if isinstance(entry, tuple)
        )
    return (ref["guideline_id"], ref["version"]) in registry


def _closed_objects(schema):
    if not isinstance(schema, dict):
        return True
    kind = schema.get("type")
    if kind == "object" or isinstance(kind, list) and "object" in kind:
        if schema.get("additionalProperties") is not False:
            return False
    children = [
        child
        for key in ("$defs", "properties", "patternProperties", "dependentSchemas")
        for child in schema.get(key, {}).values()
    ]
    for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
        children.extend(schema.get(key, ()))
    children.extend(schema.get(key) for key in ("items", "contains", "if", "then", "else", "not"))
    return all(_closed_objects(child) for child in children)


@cache
def _schema_registry():
    packaged = files("hilum_core").joinpath("schemas", "v1_2")
    schemas = (loads_strict(path.read_bytes()) for path in packaged.iterdir()
               if path.name.endswith(".schema.json"))
    return Registry().with_resources((schema["$id"], Resource.from_contents(schema)) for schema in schemas)


def _schema_valid(payload, schema):
    if (not isinstance(payload, dict) or not isinstance(schema, dict)
            or schema.get("additionalProperties") is not False):
        return False
    canonicalize(payload)
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, registry=_schema_registry(), format_checker=FormatChecker())
    return _closed_objects(schema) and validator.is_valid(payload)


def _resolve_schema_node(node, root_schema):
    if not isinstance(node, dict):
        return {}
    ref = node.get("$ref")
    if not isinstance(ref, str):
        return node
    registry = _schema_registry()
    if ref.startswith("#/"):
        target = root_schema
        for part in ref[2:].split("/"):
            target = target[part]
        return _resolve_schema_node(target, root_schema)
    uri, _, frag = ref.partition("#")
    base = root_schema.get("$id", "https://schemas.openpacs.example/hilum/v1_2/thread-message.schema.json")
    if "://" not in uri:
        uri = base.rsplit("/", 1)[0] + "/" + uri
    resolved_doc = registry.contents(uri)
    target = resolved_doc
    if frag.startswith("/"):
        for part in frag[1:].split("/"):
            target = target[part]
    return _resolve_schema_node(target, resolved_doc)


def _select_branch(value, schema, root_schema):
    node = _resolve_schema_node(schema, root_schema)
    for combiner in ("oneOf", "anyOf"):
        branches = node.get(combiner)
        if isinstance(branches, list):
            for branch in branches:
                candidate = _resolve_schema_node(branch, root_schema)
                if Draft202012Validator(candidate, registry=_schema_registry(), format_checker=FormatChecker()).is_valid(value):
                    return candidate
    return node


def _is_constrained_string_schema(node):
    return isinstance(node, dict) and any(k in node for k in ("const", "enum", "pattern", "format"))


def _prose_strings(value, schema=None, root_schema=None, *, key=None, in_dynamic_map=False):
    node = _select_branch(value, schema, root_schema) if isinstance(schema, dict) else {}
    if isinstance(value, str):
        if in_dynamic_map or not _is_constrained_string_schema(node):
            yield value
        return
    if in_dynamic_map and isinstance(value, (bool, int, float)):
        yield canonicalize(value).decode("utf-8")
        return
    if isinstance(value, list):
        if key in _CITATION_ARRAY_KEYS:
            return
        item_schema = node.get("items") if isinstance(node, dict) else None
        for item in value:
            yield from _prose_strings(item, item_schema, root_schema, key=key, in_dynamic_map=in_dynamic_map)
        return
    if isinstance(value, dict):
        props = node.get("properties", {}) if isinstance(node, dict) else {}
        pattern_props = node.get("patternProperties", {}) if isinstance(node, dict) else {}
        for name, item in value.items():
            if name in _CITATION_ARRAY_KEYS:
                continue
            if name in props:
                yield from _prose_strings(item, props[name], root_schema, key=name, in_dynamic_map=in_dynamic_map)
            else:
                # Dynamic map keys (e.g. proposal.details patternProperties) can carry free-text instructions.
                yield name
                matched_schema = next(
                    (sub for pat, sub in pattern_props.items() if re.search(pat, name)),
                    None,
                )
                yield from _prose_strings(item, matched_schema, root_schema, key=name, in_dynamic_map=True)


def _text_valid(payload, context, span_texts):
    if context.verbatim_mode is not True or isinstance(context.verified_texts, str):
        return False
    approved = {text.encode("utf-8") for text in (*context.verified_texts, *span_texts)}
    if context.verified_text is not None:
        approved.add(context.verified_text.encode("utf-8"))
    if context.pre_gate_verified_text is not None:
        verified = context.pre_gate_verified_text.encode("utf-8")
        if context.signed_text is not None and context.signed_text.encode("utf-8") != verified:
            return False
        approved.add(verified)
    if context.signed_text is not None and context.signed_text.encode("utf-8") not in approved:
        return False
    if not isinstance(context.schema, dict) or not _closed_objects(context.schema):
        # V8 already fails closed on missing/open schemas; still verify any supplied text fields.
        return all(
            payload[k].encode("utf-8") in approved
            for k in ("text", "summary", "note", "reason")
            if isinstance(payload, Mapping) and isinstance(payload.get(k), str)
        )
    return all(
        text.encode("utf-8") in approved
        for text in _prose_strings(payload, context.schema, context.schema)
    )


def verify_v1_v9(payload, context: V1V9Context, *, required_checks=()) -> VerbatimVerificationResult:
    """Verify the payload as it will be signed.

    Claims live under verbatim_spans, dicom_refs (or imaging_refs), fhir_refs
    and guideline_refs. FHIR facts are indexed by the exact reference.
    Required V6 claims must be versioned. Required citation groups cannot be empty.
    """
    required = frozenset(required_checks) | context.required_checks
    if not required <= _CHECKS:
        raise ValueError("unknown verbatim check")

    failures, refs = [], []
    span_texts = []

    def check(name, predicate):
        try:
            valid = predicate()
        except (AttributeError, KeyError, TypeError, ValueError, OSError, SchemaError, Unresolvable, RecursionError):
            valid = False
        if not valid:
            failures.append(name)

    def references(fields, verify, *, required=False):
        claims = list(_claims(payload, fields))
        if required and not claims:
            return False
        if not all(verify(claim) for claim in claims):
            return False
        refs.extend(claims)
        return True

    def spans_valid():
        claims = (*context.verbatim_spans, *_claims(payload, {"verbatim_spans"}))
        if "V4" in required and not claims:
            return False
        valid = True
        for claim in claims:
            if _span_valid(claim, context.source_units):
                span_texts.append(claim["text"])
            else:
                valid = False
        return valid

    check("V1", lambda: context.identity_status in {"matched", "confirmed"}
          and context.identity_revoked is False and context.case_withdrawn is False)
    check("V2", lambda: context.episode_status in {"single", "confirmed"}
          or context.slot_mode == "unconfirmed_episode_verdict")
    check("V3", lambda: subject_hash(context.subject) == context.expected_subject_hash)
    check("V4", spans_valid)
    check("V5", lambda: references({"dicom_refs", "imaging_refs"},
                                  lambda ref: _dicom_valid(ref, context.case_dicom_index),
                                  required="V5" in required))
    need_fhir = "V6" in required
    check("V6", lambda: references({"fhir_refs"}, lambda ref: _fhir_valid(ref, context.fhir_versions,
                                                                       required=need_fhir),
                                  required=need_fhir))
    check("V7", lambda: references({"guideline_refs"}, lambda ref: _guideline_valid(ref, context.guideline_registry),
                                  required="V7" in required))
    check("V8", lambda: _schema_valid(payload, context.schema))
    check("V9", lambda: _text_valid(payload, context, span_texts))
    return VerbatimVerificationResult(not failures, tuple(failures), tuple(refs) if not failures else ())
