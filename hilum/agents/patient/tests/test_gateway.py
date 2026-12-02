import json
from dataclasses import replace
from datetime import date

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from hilum.agents.patient import gateway
from hilum.agents.patient.app import create_app
from hilum.relay import crypto

LIBRARY = gateway.load_question_library()
TERMS = LIBRARY["free_text_screen"]["terms"]


@pytest.mark.parametrize(("demo", "runtime", "expected_mode"), [
    ("live", "native", "live"),
    ("live", "replay", "replay"),
    ("replay", "native", "replay"),
    ("replay", "replay", "replay"),
])
def test_patient_health_reports_effective_mode_and_configured_runtime(monkeypatch, demo, runtime, expected_mode):
    monkeypatch.setenv("DEMO_MODE", demo)
    monkeypatch.setenv("AGENT_RUNTIME", runtime)
    with TestClient(create_app()) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["demo_mode"] == expected_mode
    assert response.json()["agent_runtime"] == runtime


@pytest.mark.parametrize("term", TERMS)
def test_every_canonical_term_survives_unicode_punctuation_whitespace_and_negation(term):
    noisy = "".join(chr(ord(c.upper()) + 0xFEE0) if "a" <= c <= "z" else c for c in term)
    noisy = noisy.replace(" ", " \u2014\u2003\t").replace("'", "ʼ\u00ad")
    assert term in gateway.screen_free_text(f"I do NOT have {noisy} today", LIBRARY)


def test_screen_normalization_is_exact():
    assert gateway.normalize_for_screen("Ｃａｎ’ｔ\u00ad \u2014 BREATHE！") == "cantbreathe"
    assert gateway.normalize_for_screen("chest+pain") == "chestpain"
    assert gateway.normalize_for_screen("can`t breathe") == "cantbreathe"
    assert gateway.screen_free_text("I need a ride tomorrow") == []
    assert "chest pain" in gateway.screen_free_text("chest+pain")
    assert "chest pain" in gateway.screen_free_text("chest ♥ pain")
    assert "can't breathe" in gateway.screen_free_text("can`t breathe")
    assert "chest pain" in gateway.screen_free_text("chest\u200bpain")
    assert gateway.screen_free_text("dolor en el pecho") == []


@pytest.mark.parametrize("sample", [
    "chest+pain",
    "can`t breathe",
    "I can\u02bct breathe right now",
    "chest ♥ pain",
    "chest=tightness",
    "shortness|of~breath",
    "I need a ride tomorrow",
    "dolor en el pecho",
])
def test_screen_normalization_matches_relay_policy(sample):
    from hilum.relay import policy

    assert gateway.screen_free_text(sample, LIBRARY) == policy.screen(sample)


def test_ems_card_uses_bound_verified_fields_and_refuses_diagnostics():
    bundle = gateway.load_seed_bundle()
    chart = gateway.chart_facts(bundle, "Patient/syn-patient-casea", "SYN-ACC-A001", date(2026, 11, 17))
    card = gateway.build_ems_summary_card(
        chart, symptom_ids=["chest_pain", "difficulty_breathing", "DVT"], alerted=True, library=LIBRARY,
    )
    assert card == {
        "button_label": LIBRARY["ems_summary_card"]["button_label"],
        "discloses_result": False,
        "include_imaging_results": False,
        "age_sex": "68F",
        "recent_surgery": "5 days post right total knee arthroplasty",
        "patient_reported_symptoms": "Reporting chest pain, difficulty breathing",
        "outpatient_imaging_today": "Outpatient leg ultrasound today",
        "care_team_alert_receipt": "Care team alerted",
        "medication_stop_reason": "Blood thinner stopped POD2 for surgical hematoma",
        "contrast_allergy": "Moderate iodinated CT contrast allergy",
    }
    other = gateway.chart_facts(bundle, "Patient/different-patient", "SYN-ACC-A001", date(2026, 11, 17))
    assert other == gateway.VerifiedChart()
    assert gateway.chart_facts(
        bundle, "Patient/syn-patient-casea", "SYN-ACC-A002", date(2026, 11, 17),
    ).outpatient_exam is None
    assert gateway.chart_facts(
        bundle, "Patient/syn-patient-casea", "SYN-ACC-A001", date(2026, 11, 30),
    ).outpatient_exam is None

    unsafe = replace(chart, procedure="Pulmonary embolism", outpatient_exam="ＤＶＴ",
                     medication_stop_reason="diagnosed deep-vein thrombosis", contrast_severity="PE")
    refused = gateway.build_ems_summary_card(unsafe, library=LIBRARY)
    assert refused.keys() == {"button_label", "discloses_result", "include_imaging_results",
                              "care_team_alert_receipt", "age_sex"}


def test_ems_projects_named_symptoms_without_echoing_narrative():
    card = gateway.build_ems_summary_card(
        symptom_ids=["chest_pain"],
        symptom_reports=["CHEST PAIN", "Can't breathe!", "I do not have fainting", "Diagnosed with DVT"],
        library=LIBRARY,
    )
    assert card["patient_reported_symptoms"] == "Reporting chest pain, can't breathe"


@pytest.mark.parametrize(("report", "symptom"), [
    ("I am having new CHEST PAIN and my report mentioned a lesion", "chest pain"),
    ("shortness of breath", "shortness of breath"),
    ("I've noticed shortness OF breath today.", "shortness of breath"),
    ("No fainting, but I have new chest pain.", "chest pain"),
])
def test_ems_projects_only_canonical_substrings(report, symptom):
    card = gateway.build_ems_summary_card(symptom_reports=[report], library=LIBRARY)
    assert card["patient_reported_symptoms"] == f"Reporting {symptom}"


@pytest.mark.parametrize(("case", "accession", "age", "procedure", "exam", "medication", "allergy"), [
    ("b", "B001", "61M", "19 days post laparoscopic sigmoid colectomy", "CTA pulmonary arteries today",
     "Apixaban stopped", "Amoxicillin allergy"),
    ("c", "C001", "54F", "5600 days post laparoscopic appendectomy", "Outpatient CT abdomen and pelvis today",
     "Metformin on hold", "Mild iodinated CT contrast allergy; Penicillin allergy"),
    ("d", "D002", "63M", "372 days post upper endoscopy (EGD)", "Outpatient multiphasic liver MRI today",
     None, "Sulfamethoxazole-trimethoprim allergy"),
])
def test_multicase_ems_uses_outcome_free_chart_facts(case, accession, age, procedure, exam, medication, allergy):
    chart = gateway.chart_facts(gateway.load_seed_bundle(), f"Patient/syn-patient-case{case}", f"SYN-ACC-{accession}",
                                date(2026, 11, 30), replay_study_day=True)
    card = gateway.build_ems_summary_card(chart, library=LIBRARY)
    assert card["age_sex"] == age
    assert card["recent_surgery"] == procedure
    assert card["outpatient_imaging_today"] == exam
    assert card.get("medication_stop_reason") == medication
    assert card["contrast_allergy"] == allergy


def test_multicase_ems_omits_unverified_evidence():
    bundle = gateway.load_seed_bundle()
    for entry in bundle["entry"]:
        resource = entry["resource"]
        if resource["resourceType"] == "AllergyIntolerance":
            resource.pop("verificationStatus")
        elif resource["resourceType"] == "Procedure":
            resource["status"] = "in-progress"
        elif resource["resourceType"] == "MedicationRequest":
            resource["status"] = "active"
    chart = gateway.chart_facts(bundle, "Patient/syn-patient-caseb", "SYN-ACC-D002", date(2026, 11, 17))
    card = gateway.build_ems_summary_card(chart, library=LIBRARY)
    assert card["age_sex"] == "61M"
    assert not {"recent_surgery", "outpatient_imaging_today", "medication_stop_reason", "contrast_allergy"} & card.keys()


def test_gateway_signer_matches_the_frozen_detached_jws_vectors():
    vectors = json.loads((gateway.ROOT / "hilum/protocol/v1/test-vectors.json").read_text())["vectors"]
    for vector in vectors:
        if vector["valid"]:
            envelope = vector["unsigned_envelope"]
            key = Ed25519PrivateKey.generate()
            signer = gateway.GatewaySigner(key, "test-gateway")
            signed = signer.sign(envelope)
            assert signed == crypto.sign(envelope, key, "test-gateway")
            crypto.verify(signed, signer.public_jwk())


@pytest.mark.parametrize("phrase", [
    "adrenal adenoma",
    "pancreatic cyst",
    "hepatocellular carcinoma",
    "LI-RADS 5 liver mass",
    "cancer",
    "malignancy",
    "pulmonary nodule",
    "hepatic lesion",
    "metastasis",
    "incidentaloma",
])
def test_ems_card_refuses_v03_case_c_and_d_diagnostic_terms(phrase):
    chart = gateway.VerifiedChart(age=63, sex="M", procedure=phrase, outpatient_exam=phrase,
                                  medication_stop_reason=phrase, contrast_severity=phrase)
    card = gateway.build_ems_summary_card(chart, library=LIBRARY)
    assert card.keys() == {"button_label", "discloses_result", "include_imaging_results",
                           "care_team_alert_receipt", "age_sex"}


@pytest.mark.parametrize(("report", "expected"), [
    ("I have chest pain and I don't know why", "Reporting chest pain"),
    ("No relief, chest pain is worse", "Reporting chest pain"),
    ("chest pain, not getting better", "Reporting chest pain"),
    ("I have chest pain, not shortness of breath", "Reporting chest pain"),
    ("I do not have any chest pain", None),
])
def test_ems_evaluates_negation_per_term_within_narrow_pre_term_window(report, expected):
    card = gateway.build_ems_summary_card(symptom_reports=[report], library=LIBRARY)
    assert card.get("patient_reported_symptoms") == expected


def test_gateway_module_has_zero_llm_or_http_client_imports():
    import ast
    from pathlib import Path

    source = Path(gateway.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    banned = {"openai", "anthropic", "google", "genai", "ollama", "httpx", "aiohttp",
              "requests", "urllib", "urllib3", "hilum.llm"}
    assert not [name for name in imported if name in banned or name.split(".")[0] in banned]
