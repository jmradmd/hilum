"""Deterministic evidence checks used by the signing gate.

Verifiers are trusted out-of-band readers. A FHIR reader returns a resource, or
{"resource": resource, "checks": {...}} for claim-specific checks. An imaging
reader confirms the exact SOP/series/frame tuple. The peer reader looks up a
relay-accepted answer and returns its sender's pinned public JWK.
"""
import asyncio
import inspect
import json
import re
from functools import cache
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from .signatures import verify_envelope

_PROTOCOL = Path(__file__).resolve().parents[1] / "protocol/v1"
_FHIR_RESOURCE_TYPES = (
    "Account|ActivityDefinition|AdverseEvent|AllergyIntolerance|Appointment|AppointmentResponse|"
    "AuditEvent|Basic|Binary|BiologicallyDerivedProduct|BodyStructure|Bundle|CapabilityStatement|"
    "CarePlan|CareTeam|CatalogEntry|ChargeItem|ChargeItemDefinition|Claim|ClaimResponse|"
    "ClinicalImpression|CodeSystem|Communication|CommunicationRequest|CompartmentDefinition|"
    "Composition|ConceptMap|Condition|Consent|Contract|Coverage|CoverageEligibilityRequest|"
    "CoverageEligibilityResponse|DetectedIssue|Device|DeviceDefinition|DeviceMetric|"
    "DeviceRequest|DeviceUseStatement|DiagnosticReport|DocumentManifest|DocumentReference|"
    "EffectEvidenceSynthesis|Encounter|Endpoint|EnrollmentRequest|EnrollmentResponse|"
    "EpisodeOfCare|EventDefinition|Evidence|EvidenceVariable|ExampleScenario|"
    "ExplanationOfBenefit|FamilyMemberHistory|Flag|Goal|GraphDefinition|Group|GuidanceResponse|"
    "HealthcareService|ImagingStudy|Immunization|ImmunizationEvaluation|"
    "ImmunizationRecommendation|ImplementationGuide|InsurancePlan|Invoice|Library|Linkage|"
    "List|Location|Measure|MeasureReport|Media|Medication|MedicationAdministration|"
    "MedicationDispense|MedicationKnowledge|MedicationRequest|MedicationStatement|"
    "MedicinalProduct|MedicinalProductAuthorization|MedicinalProductContraindication|"
    "MedicinalProductIndication|MedicinalProductIngredient|MedicinalProductInteraction|"
    "MedicinalProductManufactured|MedicinalProductPackaged|MedicinalProductPharmaceutical|"
    "MedicinalProductUndesirableEffect|MessageDefinition|MessageHeader|MolecularSequence|"
    "NamingSystem|NutritionOrder|Observation|ObservationDefinition|OperationDefinition|"
    "OperationOutcome|Organization|OrganizationAffiliation|Parameters|Patient|PaymentNotice|"
    "PaymentReconciliation|Person|PlanDefinition|Practitioner|PractitionerRole|Procedure|"
    "Provenance|Questionnaire|QuestionnaireResponse|RelatedPerson|RequestGroup|"
    "ResearchDefinition|ResearchElementDefinition|ResearchStudy|ResearchSubject|"
    "RiskAssessment|RiskEvidenceSynthesis|Schedule|SearchParameter|ServiceRequest|Slot|"
    "Specimen|SpecimenDefinition|StructureDefinition|StructureMap|Subscription|Substance|"
    "SubstanceNucleicAcid|SubstancePolymer|SubstanceProtein|SubstanceReferenceInformation|"
    "SubstanceSourceMaterial|SubstanceSpecification|SupplyDelivery|SupplyRequest|Task|"
    "TerminologyCapabilities|TestReport|TestScript|ValueSet|VerificationResult|VisionPrescription"
)
FHIR_REF = re.compile(rf"\b(?:{_FHIR_RESOURCE_TYPES})/[A-Za-z0-9.-]{{1,64}}(?:/_history/[A-Za-z0-9.-]{{1,64}})?")
_DICOM_UID = re.compile(r"(?<![.\w])[012](?:\.[0-9]+){2,}(?!\w)")
_FRAME = re.compile(r"^\s*[,;:(-]?\s*frame\s+(\d+)\b", re.IGNORECASE)
_GUIDELINES = _PROTOCOL.parents[2] / "config/guidelines"
# Common words with an established prose rendering ("Appointment/slot" -> "appointment slot").
_PROSE_SLASH_WORDS = frozenset("""
    proxy caregiver guardian family relative representative surrogate spouse parent partner
    contact contacts slot slots visit visits reminder reminders prior authorization auth
    insurance plan provider physician clinician doctor nurse team member staff referrer
    appointment schedule scheduling order orders request requests referral consult
    consultation followup follow outreach callback call phone portal message messages
    notification alert update updates note notes record records chart summary status
    result results report reports location transport mobility barrier barriers task tasks
    todo readiness info information details context history window time date day
""".split())
# Curated hyphenated clinical prose phrases that are not FHIR resource IDs.
_PROSE_HYPHEN_WORDS = frozenset("""
    follow-up check-in pre-auth prior-auth same-day non-contrast work-up walk-in
    call-back read-back in-person on-call after-hours in-progress out-of-network
    self-care first-time short-term long-term high-risk low-risk post-op pre-op
    co-pay no-show
""".split())
# Curated clinical venue/modality terms written with slash shorthand ("Encounter/ED", "Procedure/MRI", "Location/bay").
_PROSE_CLINICAL_TERMS = frozenset("""
    ed er icu pacu bay ward clinic mri ct us cta mra pet xray ultrasound
""".split())
# Non-prose structured proposal detail keys excluded from prose rewriting and narrative UID scans.
STRUCTURED_DETAIL_KEYS = frozenset({
    "prompt_kind", "policy_preset", "recommended", "recommended_order_key",
    "order_key_a", "order_key_b", "order_key_c", "target_id", "subject_hash",
    "gate_type", "fhir_draft_ref", "fhir_version_ref", "study_instance_uid",
    "patient_mrn", "callback_phone", "callback_window", "mode", "outcome",
    "step", "delay", "orderset",
})
FHIR_REF_DETAIL_KEYS = frozenset({"fhir_draft_ref", "fhir_version_ref"})
# A "/" between two alternative people reads as "or" ("Patient/Proxy" -> "patient or proxy").
_PERSON_TYPES = frozenset({"Patient", "Person", "RelatedPerson", "Practitioner", "PractitionerRole"})
_PERSON_WORDS = frozenset({"proxy", "caregiver", "guardian", "family", "relative",
                           "representative", "surrogate", "spouse", "parent", "partner",
                           "contact", "contacts", "provider", "physician", "clinician",
                           "doctor", "nurse", "staff", "referrer"})
_EM_DASH = re.compile("[ \t]*,?[ \t]*\u2014[ \t]*")
ALLOWED_RESOURCE_CHECKS = frozenset(
    {"laterality", "status", "active_anticoagulant", "active_med_search_complete"}
)


def _humanize_type(resource_type):
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", resource_type).lower()


def is_prose_slash_shorthand(ref: str, cited_fhir_refs=()) -> bool:
    """True when a ResourceType/word token is curated clinical prose shorthand, not a FHIR ID."""
    if ref in cited_fhir_refs or "/" not in ref:
        return False
    _, word = ref.split("/", 1)
    lowered = word.lower()
    return (
        lowered in _PROSE_SLASH_WORDS
        or lowered in _PROSE_HYPHEN_WORDS
        or lowered in _PROSE_CLINICAL_TERMS
    )


def sanitize_agent_prose(text: str, cited_fhir_refs=()) -> str:
    """Clean curated narrative shorthand without rewriting declared or unverified FHIR references."""
    def prose_slash(match):
        raw = match.group()
        ref = raw.rstrip(".")
        if not is_prose_slash_shorthand(ref, cited_fhir_refs):
            return raw
        resource_type, word = ref.split("/", 1)
        lowered = word.lower()
        if lowered in _PROSE_CLINICAL_TERMS:
            return raw.replace("/", " ", 1)
        joiner = " or " if resource_type in _PERSON_TYPES and lowered in _PERSON_WORDS else " "
        return _humanize_type(resource_type) + joiner + lowered + raw[len(ref):]

    text = FHIR_REF.sub(prose_slash, text)
    text = _EM_DASH.sub(", ", text)
    # A dash that opened a line or the text has no clause to join.
    return re.sub(r"(?m)^, ", "", text)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


@cache
def validator(definition=None, *, version="1.1.0"):
    if version == "1.1.0":
        directory = _PROTOCOL
    elif version == "1.2.0":
        directory = _PROTOCOL.with_name("v1_2")
    else:
        raise ValueError("unsupported contract version")
    registry = Registry()
    for filename in ("common.schema.json", "thread-message.schema.json"):
        schema = json.loads((directory / filename).read_bytes())
        registry = registry.with_resource(schema["$id"], Resource.from_contents(schema))
    ref = schema["$id"] + (f"#/$defs/{definition}" if definition else "")
    return Draft202012Validator({"$ref": ref}, registry=registry, format_checker=FormatChecker())


async def read_verified(reader, argument):
    require(reader is not None, "missing out-of-band verifier")
    if inspect.iscoroutinefunction(reader):
        return await reader(argument)
    value = await asyncio.to_thread(reader, argument)
    return await value if inspect.isawaitable(value) else value


@cache
def _rxnorm():
    return json.loads((_PROTOCOL / "rxnorm-anticoagulants.json").read_bytes())


def _extract_rxnorm_codes(resource, rx):
    return {
        c.get("code")
        for c in resource.get("medicationCodeableConcept", {}).get("coding", [])
        if c.get("system") == rx["system"] and c.get("code")
    }


def verify_resource(ref, result, *, claims_no_active_anticoagulant=False):
    require(isinstance(result, dict), "missing FHIR resource")
    resource = result.get("resource", result)
    identity, marker, version = ref.partition("/_history/")
    require(identity == f"{resource['resourceType']}/{resource['id']}", "FHIR identity mismatch")
    if marker:
        require(resource.get("meta", {}).get("versionId") == version, "FHIR version mismatch")
    require(resource.get("status") != "entered-in-error", "invalidated resource")
    ver_status = resource.get("verificationStatus")
    if isinstance(ver_status, dict):
        ver_codes = {
            str(c.get("code", "")).strip().lower()
            for c in ver_status.get("coding", [])
            if isinstance(c, dict)
        }
        if isinstance(ver_status.get("text"), str):
            ver_codes.add(ver_status["text"].strip().lower())
        require(not (ver_codes & {"entered-in-error", "refuted"}), "invalidated verificationStatus")
    elif isinstance(ver_status, str):
        require(ver_status.strip().lower() not in {"entered-in-error", "refuted"}, "invalidated verificationStatus")
    checks = result.get("checks", {})
    require(set(checks) <= ALLOWED_RESOURCE_CHECKS, "unknown resource check")
    if "laterality" in checks:
        sites = resource.get("bodySite", [])
        sites = sites if isinstance(sites, list) else [sites]
        labels = [resource.get("laterality", "")]
        for site in sites:
            labels.append(site.get("text", ""))
            labels.extend(c.get("display", "") for c in site.get("coding", []))
        sides = set(re.findall(r"\b(left|right|bilateral)\b", " ".join(labels), re.I))
        require({s.lower() for s in sides} == {checks["laterality"].lower()}, "laterality mismatch")
    if "status" in checks:
        require(bool(checks["status"]) and resource.get("status") == checks["status"], "status mismatch")
    active_med_statuses = {
        "MedicationRequest": {"active", "on-hold"},
        "MedicationStatement": {"active", "intended"},
        "MedicationAdministration": {"in-progress"},
    }
    if "active_anticoagulant" in checks:
        require(checks["active_anticoagulant"] is True, "absence requires a complete search")
        require(resource.get("status") in active_med_statuses.get(resource["resourceType"], set()), "inactive medication")
        rx = _rxnorm()
        members = {r["rxcui"] for r in rx["members"]}
        codes = _extract_rxnorm_codes(resource, rx)
        mappings = rx["scd_sbd_to_ingredient_map"] | rx["related_concept_to_ingredient_map"]
        require(any(mappings.get(c, c) in members for c in codes), "unverified anticoagulant")
    elif claims_no_active_anticoagulant and resource.get("status") in active_med_statuses.get(
        resource["resourceType"], set()
    ):
        # CLINICAL_RULES.md §4B: fail closed if any active/on-hold medication is an anticoagulant
        # OR carries an unmapped/indeterminate RxCUI product code.
        rx = _rxnorm()
        members = {r["rxcui"] for r in rx["members"]}
        mappings = rx["scd_sbd_to_ingredient_map"] | rx["related_concept_to_ingredient_map"]
        non_members = rx.get("non_members", {})
        codes = _extract_rxnorm_codes(resource, rx)
        require(bool(codes), "unmapped medication code blocks anticoagulant absence claim")
        for code in codes:
            require(mappings.get(code, code) not in members, "active anticoagulant contradicts absence claim")
            nm = non_members.get(code)
            require(nm is not None and "require" not in nm, "unmapped product code blocks anticoagulant absence claim")


def citation_lists(body):
    refs = {"fhir_refs": [], "imaging_refs": [], "guideline_refs": []}
    context = body.get("context_items", [])
    require(isinstance(context, list), "invalid citation context")
    for item in [body, *context]:
        require(isinstance(item, dict), "invalid citation item")
        for field in refs:
            group = item.get(field, [])
            kind = dict if field == "imaging_refs" else str
            require(isinstance(group, list) and all(isinstance(r, kind) for r in group),
                    "invalid citation list")
            for ref in group:
                if ref not in refs[field]:
                    refs[field].append(ref)
    if "fhir_draft_ref" in body and body["fhir_draft_ref"] is not None:
        ref = body["fhir_draft_ref"]
        require(isinstance(ref, str), "invalid citation ref")
        if ref and ref not in refs["fhir_refs"]:
            refs["fhir_refs"].append(ref)
    return refs


async def verified_peer_images(peer, draft, thread_id, reader, traces, wanted):
    validator().validate(peer)
    require(peer["type"] == "answer" and peer["body"].get("answered_by") == "agent_proposed"
            and peer["sender"]["actor_type"] == "agent" and peer["sender"]["role"] == "radiologist"
            and peer["visibility"]["scope"] == "clinical_only" and peer["thread_id"] == thread_id
            and peer.get("in_reply_to") == draft.trigger_id, "unrelated peer answer")
    jwk = await read_verified(reader, peer)
    require(verify_envelope(peer, jwk), "unverified peer signature")
    images = citation_lists(peer["body"])["imaging_refs"]
    # A text-only clip citation also needs the matching, signed executor receipt.
    if any(r not in images for r in wanted):
        from hilum.agents.traces import derive_trace_idempotency_key

        rows = [r for r in await traces.list_for_thread(thread_id) if r.message_id == peer["message_id"]]
        hashes = [r.tool_result_sha256 for r in rows]
        if (rows and all(r.kid == jwk["kid"] and r.in_reply_to == draft.trigger_id for r in rows)
                and peer["idempotency_key"] == derive_trace_idempotency_key(hashes, draft.trigger_id)):
            for row in rows:
                for ref in row.cited_refs:
                    if not isinstance(ref, dict) or not ref.get("sop_instance_uid"):
                        continue
                    uid = re.escape(ref["sop_instance_uid"])
                    frame = ref.get("frame")
                    pattern = rf"(?<![0-9.]){uid}(?!\.\d|\d)"
                    if frame is not None:
                        pattern += rf"\s*[,;:(-]?\s*frame\s+{frame}\b"
                    if re.search(pattern, peer["body"]["text"], re.I):
                        images.append(ref)
    return images


async def verify_evidence(draft, thread_id, traces, fhir_reader, imaging_reader, peer_reader):
    body = draft.body
    refs = citation_lists(body)
    for field, listed in (("fhir_refs", draft.cited_fhir_refs), ("imaging_refs", draft.cited_imaging_refs),
                          ("guideline_refs", draft.cited_guideline_refs)):
        for ref in listed:
            if ref not in refs[field]:
                refs[field].append(ref)
    narratives = [v for k in ("text", "summary", "note", "reason") if isinstance(v := body.get(k), str)]
    narratives.extend(v for item in body.get("context_items", []) if isinstance(v := item.get("text"), str))
    details = body.get("details")
    if isinstance(details, dict):
        for key, value in details.items():
            if not isinstance(value, str):
                continue
            if key in FHIR_REF_DETAIL_KEYS:
                if value:
                    require(FHIR_REF.fullmatch(value), "invalid FHIR reference")
                    if value not in refs["fhir_refs"]:
                        refs["fhir_refs"].append(value)
            elif key not in STRUCTURED_DETAIL_KEYS:
                narratives.append(value)
    elif isinstance(details, str):
        narratives.append(details)
    barriers = body.get("barriers")
    if isinstance(barriers, list):
        narratives.extend(v for v in barriers if isinstance(v, str))
    declared_fhir_refs = set(refs["fhir_refs"])
    for text in narratives:
        for ref in FHIR_REF.findall(text):
            ref = ref.rstrip(".")
            if is_prose_slash_shorthand(ref, declared_fhir_refs):
                continue
            if ref not in refs["fhir_refs"]:
                refs["fhir_refs"].append(ref)
        for match in _DICOM_UID.finditer(text):
            uid = match.group()
            frame = _FRAME.match(text[match.end():])
            # Version strings also contain dotted numbers. A registered DICOM
            # root, clip/frame label, or structured image identifies a UID.
            if not (uid.startswith(("2.25.", "1.2.840.", "1.3.6.")) or frame or
                    re.search(r"(?:clip|sop|uid|series)\s*$", text[:match.start()], re.I)):
                continue
            matches = [r for r in refs["imaging_refs"] if uid in
                       (r.get("sop_instance_uid"), r.get("series_instance_uid"))]
            require(any(not frame or (uid == r.get("sop_instance_uid") and r.get("frame") == int(frame[1]))
                        for r in matches), "unbound narrative imaging reference")
    claims_no_active_anticoagulant = any(
        re.search(
            r"\b(?:no(?:\s+(?:current|active))?\s+anticoagul\w*|"
            r"not\s+(?:currently\s+|actively\s+)?(?:on|taking|receiving)\s+(?:an?\s+)?anticoagul\w*|"
            r"(?:off|without)\s+(?:any\s+)?anticoagul\w*)\b",
            text,
            re.I,
        )
        for text in narratives
    )
    complete_med_search_verified = False
    for ref in refs["fhir_refs"]:
        require(FHIR_REF.fullmatch(ref), "invalid FHIR reference")
        fetched = await read_verified(fhir_reader, ref)
        verify_resource(
            ref,
            fetched,
            claims_no_active_anticoagulant=claims_no_active_anticoagulant,
        )
        if isinstance(fetched, dict) and fetched.get("checks", {}).get("active_med_search_complete") is True:
            complete_med_search_verified = True
    if claims_no_active_anticoagulant:
        require(
            complete_med_search_verified,
            "anticoagulant absence requires verified complete active medication search",
        )

    peer_images = []
    peer = draft.peer_answer_envelope
    if peer is not None:
        peer_images = await verified_peer_images(peer, draft, thread_id, peer_reader, traces, refs["imaging_refs"])
    for ref in refs["imaging_refs"]:
        validator("key_image").validate(ref)
        if ref not in peer_images:
            observed = await read_verified(imaging_reader, ref)
            require(observed is True or observed == ref, "unverified imaging reference")
    for ref in refs["guideline_refs"]:
        require(re.fullmatch(r"[a-z0-9-]+", ref) and (_GUIDELINES / (ref + ".yaml")).is_file(),
                "unknown guideline or version")
    all_refs = [r for group in refs.values() for r in group]
    if draft.message_type == "answer":
        require(all_refs, "clinical answer without evidence")
    if any(refs.values()) and draft.message_type in {"answer", "question", "proposal"}:
        # Preserve labeled context and bind every sidecar citation to the signed body.
        original = citation_lists(body)
        missing = {k: [r for r in group if r not in original[k]] for k, group in refs.items()}
        if any(missing.values()):
            body.setdefault("context_items", []).append({k: v for k, v in missing.items() if v or k == "fhir_refs"})
    return all_refs
