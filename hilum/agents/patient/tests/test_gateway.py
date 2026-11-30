import json
from dataclasses import replace
from datetime import date

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hilum.agents.patient import gateway
from hilum.relay import crypto

LIBRARY = gateway.load_question_library()
TERMS = LIBRARY["free_text_screen"]["terms"]


@pytest.mark.parametrize("term", TERMS)
def test_every_canonical_term_survives_unicode_punctuation_whitespace_and_negation(term):
    noisy = "".join(chr(ord(c.upper()) + 0xFEE0) if "a" <= c <= "z" else c for c in term)
    noisy = noisy.replace(" ", " —\u2003\t").replace("'", "ʼ\u00ad")
    assert term in gateway.screen_free_text(f"I do NOT have {noisy} today", LIBRARY)


def test_screen_normalization_is_exact():
    assert gateway.normalize_for_screen("Ｃａｎ’ｔ\u00ad — BREATHE！") == "cantbreathe"
    assert gateway.screen_free_text("I need a ride tomorrow") == []
    assert gateway.screen_free_text("chest ♥ pain") == []
    assert gateway.screen_free_text("dolor en el pecho") == []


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
