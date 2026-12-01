"""Deterministic safety rules for the patient link."""

import base64
import hashlib
import json
import os
import re
import unicodedata
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from uuid import uuid4

from hilum.relay.jcs import canonicalize

ROOT = Path(__file__).resolve().parents[3]
LIBRARY_PATH = ROOT / "apps/shared/clinical-strings.ts"
VERSION = "1.1.0"
SYMPTOM_CHECK = "pe.symptom_check"
CONFIRM = "pe.symptom_confirm"
EMERGENCY = "sn.emergency_now"
ITEM_IDS = (SYMPTOM_CHECK, EMERGENCY, CONFIRM)
DIAGNOSTIC = re.compile(
    r"\b(?:dvt|pe|deep[\W_]*vein[\W_]*thrombosis|pulmonary[\W_]*embol\w*|diagnos\w*|"
    r"embolus|thrombus|nodule\w*|cyst\w*|mass(?:es)?|tumor\w*|cancer\w*|malignan\w*|"
    r"lesion\w*|adenoma\w*|adrenal\w*|pancreatic[\W_]*cyst\w*|carcinoma\w*|"
    r"hepatocellular|hcc|li[\W_]*rads|incidentaloma\w*|metastas\w*)\b",
    re.IGNORECASE,
)
WIRE_KEY = re.compile(r"[A-Za-z0-9_.:-]{16,128}")
SNOMED = "http://snomed.info/sct"
RXNORM = "http://www.nlm.nih.gov/research/umls/rxnorm"
ALLERGY_STATUS = "http://terminology.hl7.org/CodeSystem/allergyintolerance-"
PROCEDURES = {
    "609588000": "right total knee arthroplasty",
    "1303413007": "laparoscopic sigmoid colectomy",
    "6025007": "laparoscopic appendectomy",
    "76009000": "upper endoscopy (EGD)",
    "443755009": "ultrasound-guided liver biopsy",
}
EXAMS = {
    "39443-7": ("US", "leg ultrasound"),
    "79077-4": ("CT", "CTA pulmonary arteries"),
    "36813-4": ("CT", "CT abdomen and pelvis"),
    "30670-4": ("MR", "multiphasic liver MRI"),
}
MEDICATIONS = {"1364430": "Apixaban", "6809": "Metformin"}
ALLERGENS = {"372687004": "amoxicillin", "764146007": "penicillin", "398731002": "sulfamethoxazole-trimethoprim"}
NEGATED_REPORT = re.compile(r"\b(?:no|not|never|without|den(?:y|ies|ied)|don['’]?t|didn['’]?t)\b", re.I)


def agent_runtime() -> str:
    return "replay" if os.getenv("AGENT_RUNTIME", "native").strip().lower() == "replay" else "native"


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
    text = unicodedata.normalize("NFKC", text).lower()
    text = text.translate(str.maketrans("", "", "'‘’ʼ\u00ad"))
    text = "".join(" " if unicodedata.category(char).startswith("P") else char for char in text)
    return "".join(text.split())


def load_question_library(path=LIBRARY_PATH):
    _, marker, generated = Path(path).read_text(encoding="utf-8").partition("export const CLINICAL_STRINGS = ")
    if not marker:
        raise ValueError("Missing generated patient question library")
    library, _ = json.JSONDecoder().raw_decode(generated)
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
    return [term for term in library["free_text_screen"]["terms"] if normalize_for_screen(term) in normalized]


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


def prepare_submissions(library, *, kind, text, matches, item_id, selected, base_key, token=None):
    key = base_key or str(uuid4())
    if text is not None:
        if selected or not text.strip() or kind == "answer" or (item_id is not None and item_id not in ITEM_IDS):
            raise ValueError("Invalid written response")
        if matches or kind != "question":
            body = {"text": text, "possible_red_flag": bool(matches)}
            if matches:
                body["matched_terms"] = matches
            if item_id is not None:
                body["item_id"] = item_id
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
    emergency_exam: str | None = None
    medication_statuses: tuple[str, ...] = ()
    other_allergies: tuple[str, ...] = ()


def _date(value):
    try:
        return date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return None


def _codes(concept, system):
    return {coding["code"] for coding in concept.get("coding", [])
            if coding.get("system") == system and "code" in coding}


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
    procedure_label = None
    for resource in related:
        if resource["resourceType"] != "Procedure" or resource.get("status") != "completed":
            continue
        performed = _date(resource.get("performedDateTime"))
        if not performed or performed > as_of or (procedure_day and performed <= procedure_day):
            continue
        codes = _codes(resource.get("code", {}), SNOMED) & PROCEDURES.keys()
        if len(codes) != 1:
            continue
        code = codes.pop()
        if code == "609588000" and not any(site.get("text") == "Right knee" for site in resource.get("bodySite", [])):
            continue
        procedure_day, procedure, procedure_label = performed, resource, PROCEDURES[code]

    orders = {ref.get("reference") for ref in study.get("basedOn", [])}
    modalities = _codes({"coding": study.get("modality", [])}, "http://dicom.nema.org/resources/ontology/DCM")
    exam_names = {
        EXAMS[code][1] for r in related
        if r["resourceType"] == "ServiceRequest" and r.get("status") == "completed" and accession_matches(r)
        and f"ServiceRequest/{r['id']}" in orders
        for code in _codes(r.get("code", {}), "http://loinc.org") & EXAMS.keys() if EXAMS[code][0] in modalities
    }
    exam = exam_names.pop() if study_day == as_of and len(exam_names) == 1 else None
    setting = next(
        (r.get("class", {}).get("code") for r in related if r["resourceType"] == "Encounter"
         and f"Encounter/{r['id']}" == study.get("encounter", {}).get("reference")), None,
    )

    stop_pod = None
    if procedure:
        for medication in related:
            reason = medication.get("statusReason", {}).get("text", "")
            match = re.search(r"\bPOD(\d+) \((\d{4}-\d{2}-\d{2})\)", reason)
            if (
                medication["resourceType"] == "MedicationRequest"
                and medication.get("status") == "stopped"
                and medication.get("encounter") == procedure.get("encounter")
                and "854235" in _codes(medication.get("medicationCodeableConcept", {}), RXNORM)
                and reason.lower().startswith("surgical-site hematoma ")
                and match
            ):
                stop = _date(match[2])
                if stop and procedure_day <= stop <= as_of and (stop - procedure_day).days == int(match[1]):
                    stop_pod = int(match[1])
                    break

    medication_statuses = {
        f"{MEDICATIONS[code]} {med['status'].replace('-', ' ')}" for med in related
        if med["resourceType"] == "MedicationRequest" and med.get("intent") == "order"
        and med.get("status") in {"on-hold", "stopped"}
        and (authored := _date(med.get("authoredOn"))) and authored <= as_of
        for code in _codes(med.get("medicationCodeableConcept", {}), RXNORM) & MEDICATIONS.keys()
    }
    confirmed = [
        allergy for allergy in related
        if allergy["resourceType"] == "AllergyIntolerance"
        and "active" in _codes(allergy.get("clinicalStatus", {}), ALLERGY_STATUS + "clinical")
        and "confirmed" in _codes(allergy.get("verificationStatus", {}), ALLERGY_STATUS + "verification")
    ]
    verified_severities = {
        reaction.get("severity") for allergy in confirmed if "426722004" in _codes(allergy.get("code", {}), SNOMED)
        for reaction in allergy.get("reaction", [])
    }
    severity = next((value for value in ("severe", "moderate", "mild") if value in verified_severities), None)
    other_allergies = {
        f"{ALLERGENS[code].capitalize()} allergy" for allergy in confirmed
        for code in _codes(allergy.get("code", {}), SNOMED) & ALLERGENS.keys()
    }
    days = (as_of - procedure_day).days if procedure_day else None
    return VerifiedChart(
        age=age, sex=sex, surgery_days=days, procedure=procedure_label,
        outpatient_exam=exam if setting == "AMB" else None, emergency_exam=exam if setting == "EMER" else None,
        medication_stop_pod=stop_pod, medication_stop_reason="surgical hematoma" if stop_pod is not None else None,
        contrast_severity=severity, medication_statuses=tuple(sorted(medication_statuses)),
        other_allergies=tuple(sorted(other_allergies)),
    )


_WORD_TOKENS = re.compile(r"[a-z0-9]+")


def _clause_tokens(clause: str) -> list[str]:
    text = unicodedata.normalize("NFKC", clause).lower()
    text = text.translate(str.maketrans("", "", "'‘’ʼ\u00ad"))
    return _WORD_TOKENS.findall(text)


def _term_affirmed_in_clause(clause: str, term: str) -> bool:
    term_tokens = _clause_tokens(term)
    clause_tokens = _clause_tokens(clause)
    if term_tokens and len(clause_tokens) >= len(term_tokens):
        width = len(term_tokens)
        found = False
        for idx in range(len(clause_tokens) - width + 1):
            if clause_tokens[idx:idx + width] == term_tokens:
                found = True
                pre_window = clause_tokens[max(0, idx - 3):idx]
                if not any(NEGATED_REPORT.fullmatch(tok) for tok in pre_window):
                    return True
        if found:
            return False
    normalized_term = normalize_for_screen(term)
    normalized_clause = normalize_for_screen(clause)
    if normalized_term and normalized_term in normalized_clause:
        return not NEGATED_REPORT.search(clause)
    return False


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
    # Screen even negations for safety, but evaluate negation per term in a narrow 0-3 word pre-term window.
    clauses = [
        clause
        for text in symptom_reports
        for clause in re.split(r"[.;!?,]|\bbut\b", unicodedata.normalize("NFKC", text), flags=re.I)
        if clause.strip()
    ]
    for term in library["free_text_screen"]["terms"]:
        normalized = normalize_for_screen(term)
        if any(_term_affirmed_in_clause(clause, term) for clause in clauses):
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
    elif chart.emergency_exam:
        fields["outpatient_imaging_today"] = f"{chart.emergency_exam} today"
    if chart.medication_stop_pod is not None and chart.medication_stop_reason:
        fields["medication_stop_reason"] = templates["medication_stop_reason"].format(
            day=chart.medication_stop_pod, reason=chart.medication_stop_reason,
        )
    elif chart.medication_statuses:
        fields["medication_stop_reason"] = "; ".join(chart.medication_statuses)
    allergies = list(chart.other_allergies)
    if chart.contrast_severity:
        allergies.insert(0, templates["contrast_allergy"].format(severity=chart.contrast_severity.capitalize()))
    if allergies:
        fields["contrast_allergy"] = "; ".join(allergies)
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

    def __init__(self, private_key, kid: str):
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
    entries = {}
    for case in "abcd":
        bundle = json.loads((ROOT / f"data/seed/case-{case}-fhir.json").read_text(encoding="utf-8"))
        for entry in bundle["entry"]:
            if entries.setdefault(entry["fullUrl"], entry) != entry:
                raise ValueError(f"Conflicting synthetic chart entries for {entry['fullUrl']}")
    return {"resourceType": "Bundle", "type": "transaction", "entry": list(entries.values())}
