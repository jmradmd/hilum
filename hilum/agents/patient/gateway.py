"""Deterministic safety rules for the patient link."""

import base64
import hashlib
import json
import re
import unicodedata
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from uuid import uuid4

import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hilum.protocol import locales
from hilum.relay.jcs import canonicalize

ROOT = Path(__file__).resolve().parents[3]
LIBRARY_PATH = ROOT / "config/question-library/core.v1.yaml"
VERSION = "1.1.0"
SYMPTOM_CHECK = "pe.symptom_check"
CONFIRM = "pe.symptom_confirm"
EMERGENCY = "sn.emergency_now"
ITEM_IDS = (SYMPTOM_CHECK, EMERGENCY, CONFIRM)
DIAGNOSTIC = re.compile(
    r"\b(?:dvt|pe|deep[\W_]*vein[\W_]*thrombosis|pulmonary[\W_]*embol\w*|diagnos\w*|"
    r"embolus|thrombus)\b",
    re.IGNORECASE,
)
WIRE_KEY = re.compile(r"[A-Za-z0-9_.:-]{16,128}")
# Red-flag terms of every enabled, clinically approved non-English locale pack.
# Loaded at import so a broken or unapproved enabled pack stops the gateway (fail closed).
LOCALE_RED_FLAG_TERMS = tuple(locales.locale_red_flag_terms())
EMERGENCY_NUMBER = locales.check_institution_emergency_number()


def enabled(value):
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "no", "off"}
    return bool(value)


def validate_safe_dial_config(app_profile, demo_safe_dial=False):
    safe_dial = enabled(demo_safe_dial)
    if safe_dial and app_profile != "demo":
        raise RuntimeError("DEMO_SAFE_DIAL=1 is forbidden outside APP_PROFILE=demo")
    return safe_dial


def normalize_for_screen(text):
    # One definition for the gateway and the locale checks; also folds accents and other marks.
    return locales.normalize_for_screen(text)


def load_question_library(path=LIBRARY_PATH):
    library = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    terms = library["free_text_screen"]["terms"]
    card = library["ems_summary_card"]
    if (
        library["version"] != VERSION
        or len(set(terms)) != len(terms)
        or len(terms) != 34
        or not all(normalize_for_screen(term) for term in terms)
        or any(library["items"][key]["discloses_result"] is not False for key in ITEM_IDS)
        or card["discloses_result"] is not False
        or card["include_imaging_results"] is not False
        or card["require_verified_facts"] is not True
    ):
        raise ValueError("Invalid patient question library")
    return library


def screen_free_text(text, library=None):
    library = load_question_library() if library is None else library
    normalized = normalize_for_screen(text)
    terms = dict.fromkeys([*library["free_text_screen"]["terms"], *LOCALE_RED_FLAG_TERMS])
    return [term for term in terms if normalize_for_screen(term) in normalized]


def _item(item_id, library):
    library = load_question_library() if library is None else library
    return deepcopy(library["items"][item_id])


def get_symptom_check_item(library=None):
    return _item(SYMPTOM_CHECK, library)


def get_emergency_item(library=None):
    return _item(EMERGENCY, library)


def get_confirm_item(library=None):
    return _item(CONFIRM, library)


def confirm_question(library):
    item = get_confirm_item(library)
    return {**{key: value for key, value in item.items() if key != "after_text"}, "item_id": CONFIRM}


@dataclass(frozen=True)
class Submission:
    kind: str
    body: dict
    key: str


def _wire_key(key, token=None):
    # Never allow raw enrollment link tokens to pass through into wire envelopes or audit logs.
    if token and token in key:
        return "pat:" + hashlib.sha256(key.encode()).hexdigest()
    if key.startswith("pat:") and len(key.split(":")) >= 3:
        return "pat:" + hashlib.sha256(key.encode()).hexdigest()
    if WIRE_KEY.fullmatch(key):
        return key
    return "pat:" + hashlib.sha256(key.encode()).hexdigest()


def prepare_submissions(library, *, kind, text, matches, item_id, selected, base_key, token=None, locale=None):
    key = base_key or str(uuid4())
    if locale is not None and (not locales.LOCALE_TAG.fullmatch(locale)):
        raise ValueError("Invalid language")
    if text is not None:
        if selected or not text.strip() or kind == "answer" or (item_id is not None and item_id not in ITEM_IDS):
            raise ValueError("Invalid written response")
        if matches or kind != "question":
            body = {"text": text, "possible_red_flag": bool(matches)}
            if matches:
                body["matched_terms"] = matches
            if item_id is not None:
                body["item_id"] = item_id
            # Design decision B: the patient's language travels with free text so the English-speaking
            # team knows a qualified medical interpreter is needed (no machine translation).
            if locale not in (None, locales.BASE_LOCALE):
                body["locale"] = locale
            return [Submission("symptom_report", body, _wire_key(key, token))]
        return [Submission("question", {"text": text}, _wire_key(key, token))]

    if item_id not in (SYMPTOM_CHECK, CONFIRM) or not selected or kind not in (None, "answer"):
        raise ValueError("Choose a response from the symptom checklist")
    item = _item(item_id, library)
    options = {option["id"]: option["red_flag"] for option in item["options"]}
    unique = list(dict.fromkeys(selected))
    if not set(unique) <= options.keys() or (len(unique) > 1 and not item.get("allow_multi_select")):
        raise ValueError("Invalid symptom selection")
    return [
        Submission(
            "answer",
            {"item_id": item_id, "selected_option_id": option, "red_flag": options[option]},
            _wire_key(f"{key}:{option}" if len(selected) > 1 else key, token),
        )
        for option in unique
    ]


def evaluate_circuit_breaker(
    library, *, already_open=False, offline=False, emergency=False, matches=(), negative_confirmation=False
):
    pause = bool(already_open or emergency or matches)
    banners = library["companion_banners"]
    return {
        "circuit_breaker_open": pause or bool(offline),
        "companion_banner": banners["paused_emergency"] if pause else banners["offline"] if offline else None,
        "keep_clinician_review_timer": negative_confirmation,
        "after_text": library["items"][CONFIRM]["after_text"]["no"] if negative_confirmation else None,
    }


@dataclass(frozen=True)
class VerifiedChart:
    """Structured fields from the bound patient and accession in the synthetic chart."""

    age: int | None = None
    sex: str | None = None
    surgery_days: int | None = None
    procedure: str | None = None
    outpatient_exam: str | None = None
    medication_stop_pod: int | None = None
    medication_stop_reason: str | None = None
    contrast_severity: str | None = None


def _date(value):
    try:
        return date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return None


def _codes(concept):
    return {coding.get("code") for coding in concept.get("coding", [])}


def chart_facts(bundle, patient_ref, accession, as_of, *, replay_study_day=False):
    resources = [entry["resource"] for entry in bundle["entry"]]
    patient = next((r for r in resources if r["resourceType"] == "Patient" and
                    f"Patient/{r['id']}" == patient_ref), None)
    if patient is None:
        return VerifiedChart()
    related = [
        r for r in resources
        if (r.get("subject") or r.get("patient") or {}).get("reference") == patient_ref
    ]

    def accession_matches(resource):
        return any(identifier.get("system") == "urn:openpacs:synthetic:accession" and
                   identifier.get("value") == accession for identifier in resource.get("identifier", []))

    study = next((r for r in related if r["resourceType"] == "ImagingStudy" and
                  r.get("status") == "available" and accession_matches(r)), {})
    study_day = _date(study.get("started"))
    if replay_study_day and study_day:
        as_of = study_day
    birth = _date(patient.get("birthDate"))
    age = None if birth is None or birth > as_of else (
        as_of.year - birth.year - ((as_of.month, as_of.day) < (birth.month, birth.day))
    )
    sex = {"female": "F", "male": "M"}.get(patient.get("gender"))

    procedure_day = None
    procedure = None
    for resource in related:
        if (
            resource["resourceType"] == "Procedure"
            and resource.get("status") == "completed"
            and "609588000" in _codes(resource.get("code", {}))
            and any(site.get("text") == "Right knee" for site in resource.get("bodySite", []))
        ):
            performed = _date(resource.get("performedDateTime"))
            if performed and performed <= as_of and (procedure_day is None or performed > procedure_day):
                procedure_day = performed
                procedure = resource

    requested = any(
        r["resourceType"] == "ServiceRequest"
        and r.get("status") == "completed"
        and accession_matches(r)
        and f"ServiceRequest/{r['id']}" in {ref.get("reference") for ref in study.get("basedOn", [])}
        and "39443-7" in _codes(r.get("code", {}))
        for r in related
    )
    outpatient = any(
        r["resourceType"] == "Encounter"
        and r.get("class", {}).get("code") == "AMB"
        and f"Encounter/{r['id']}" == study.get("encounter", {}).get("reference")
        for r in related
    )
    exam = "leg ultrasound" if requested and outpatient and study_day == as_of and any(
        modality.get("code") == "US" for modality in study.get("modality", [])
    ) else None

    stop_pod = None
    if procedure:
        for medication in related:
            reason = medication.get("statusReason", {}).get("text", "")
            match = re.search(r"\bPOD(\d+) \((\d{4}-\d{2}-\d{2})\)", reason)
            if (
                medication["resourceType"] == "MedicationRequest"
                and medication.get("status") == "stopped"
                and medication.get("encounter") == procedure.get("encounter")
                and "854235" in _codes(medication.get("medicationCodeableConcept", {}))
                and reason.lower().startswith("surgical-site hematoma ")
                and match
            ):
                stop = _date(match[2])
                if stop and procedure_day <= stop <= as_of and (stop - procedure_day).days == int(match[1]):
                    stop_pod = int(match[1])
                    break

    severities = ("mild", "moderate", "severe")
    verified_severities = {
        reaction.get("severity")
        for allergy in related
        if allergy["resourceType"] == "AllergyIntolerance"
        and "active" in _codes(allergy.get("clinicalStatus", {}))
        and "confirmed" in _codes(allergy.get("verificationStatus", {}))
        and "426722004" in _codes(allergy.get("code", {}))
        for reaction in allergy.get("reaction", [])
    }
    severity = next((value for value in reversed(severities) if value in verified_severities), None)
    days = (as_of - procedure_day).days if procedure_day else None
    return VerifiedChart(
        age, sex, days, "right total knee arthroplasty" if procedure else None, exam,
        stop_pod, "surgical hematoma" if stop_pod is not None else None, severity,
    )


def build_ems_summary_card(
    chart=VerifiedChart(), *, symptom_ids=(), symptom_reports=(), alerted=False, library=None
):
    library = load_question_library() if library is None else library
    policy = library["ems_summary_card"]
    templates = policy["field_templates"]
    selected = set(symptom_ids)
    labels = {
        normalize_for_screen(option["label"]): option["label"].lower()
        for option in get_symptom_check_item(library)["options"]
        if option["red_flag"] and option["id"] in selected
    }
    # Accept a named symptom as a report. A substring match alone does not
    # establish what the patient reported, and narrative can contain results.
    terms = {normalize_for_screen(text) for text in symptom_reports}
    for term in library["free_text_screen"]["terms"]:
        normalized = normalize_for_screen(term)
        if normalized in terms:
            labels.setdefault(normalized, term)
    fields = {
        "care_team_alert_receipt": templates["care_team_alert_receipt"] if alerted
        else library["items"][EMERGENCY]["status_sending"],
    }
    if chart.age is not None and chart.sex:
        fields["age_sex"] = templates["age_sex"].format(age=chart.age, sex=chart.sex)
    if chart.surgery_days is not None and chart.procedure:
        fields["recent_surgery"] = templates["recent_surgery"].format(
            days=chart.surgery_days, procedure=chart.procedure,
        )
    if labels:
        fields["patient_reported_symptoms"] = templates["patient_reported_symptoms"].format(
            symptoms=", ".join(labels.values()),
        )
    if chart.outpatient_exam:
        fields["outpatient_imaging_today"] = templates["outpatient_imaging_today"].format(exam=chart.outpatient_exam)
    if chart.medication_stop_pod is not None and chart.medication_stop_reason:
        fields["medication_stop_reason"] = templates["medication_stop_reason"].format(
            day=chart.medication_stop_pod, reason=chart.medication_stop_reason,
        )
    if chart.contrast_severity:
        fields["contrast_allergy"] = templates["contrast_allergy"].format(severity=chart.contrast_severity.capitalize())
    return {
        "button_label": policy["button_label"],
        "discloses_result": False,
        "include_imaging_results": False,
        **{key: value for key, value in fields.items()
           if not DIAGNOSTIC.search(unicodedata.normalize("NFKC", value).casefold())},
    }


def cookie_secure_flag(public_patient_base_url):
    return bool(public_patient_base_url.strip().lower().startswith("https://"))


def cookie_path_for_token(token):
    return f"/p/v1/link/{token}"


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class GatewaySigner:
    """Sign unsigned protocol envelopes with a caller-owned Ed25519 key."""

    def __init__(self, private_key: Ed25519PrivateKey, kid: str):
        self._private_key = private_key
        self.kid = kid

    def public_jwk(self):
        return {
            "alg": "EdDSA", "kty": "OKP", "crv": "Ed25519", "kid": self.kid,
            "x": b64url(self._private_key.public_key().public_bytes_raw()),
        }

    def _jws(self, payload, *, jwt=False):
        protected = {"alg": "EdDSA", "kid": self.kid}
        if jwt:
            protected["typ"] = "JWT"
        header = b64url(canonicalize(protected))
        body = b64url(canonicalize(payload))
        signature = b64url(self._private_key.sign(f"{header}.{body}".encode("ascii")))
        return f"{header}.{body if jwt else ''}.{signature}"

    def sign(self, envelope):
        if "signature" in envelope:
            raise ValueError("Expected an unsigned envelope")
        return {**envelope, "signature": {"alg": "EdDSA", "kid": self.kid, "jws": self._jws(envelope)}}

    def sign_session(self, claims):
        return self._jws(claims, jwt=True)


def load_seed_bundle():
    return json.loads((ROOT / "data/seed/case-a-fhir.json").read_text(encoding="utf-8"))
