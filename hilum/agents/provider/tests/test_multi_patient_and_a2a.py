"""Tests for multi-patient Chart.claims() (Cases B, C, D) and signed /pr/v1/a2a/chart-qa."""

from copy import deepcopy
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from hilum.agents.provider.ask import classify
from hilum.agents.provider.settings import COPY
from hilum.agents.runner import ClinicalGroundingGate, DETERMINISTIC_FALLBACK
from hilum.llm import LLMResponse, UnsignedTurnDraft
from hilum.llm.evidence import validator
from hilum.llm.jcs import sha256_jcs
from hilum.sdk.py import Ed25519KeyPair, generate_nonce, verify_envelope_or_raise

from .conftest import AUTHN, RAD


def _rad_question_envelope(rad_pair: Ed25519KeyPair, question: str, *, thread_id: str | None = None, sender=None):
    tid = thread_id or str(uuid4())
    trigger = str(uuid4())
    sender = sender or RAD
    gate = ClinicalGroundingGate(rad_pair.private_jwk(), rad_pair.kid)
    draft = UnsignedTurnDraft(
        message_type="question",
        body={"text": question, "client_request_id": trigger},
        visibility={"scope": "clinical_only"},
        cited_fhir_refs=[],
        cited_imaging_refs=[],
        cited_guideline_refs=[],
        peer_answer_envelope=None,
        trace_hashes=[],
        trigger_id=trigger,
        model="a2a-chart-qa",
        provider="hilum",
        runtime="native",
    )
    res = gate.traces
    assert res is not None
    return tid, trigger, gate, draft


async def _sign_rad_question(rad_pair: Ed25519KeyPair, question: str, *, thread_id: str | None = None, sender=None):
    tid, trigger, gate, draft = _rad_question_envelope(rad_pair, question, thread_id=thread_id, sender=sender)
    receipt = await gate.traces.record(
        thread_id=tid,
        in_reply_to=trigger,
        role=(sender or RAD)["role"],
        runtime="native",
        model="a2a-chart-qa",
        tool_name="a2a_chart_question",
        result={"question": question},
        cited_refs=[],
    )
    draft.trace_hashes = [receipt.tool_result_sha256]
    authn = dict(
        issuer="radiologist-agent",
        subject_sha256=sha256_jcs((sender or RAD)["participant_id"]),
        auth_time=datetime.now(UTC).isoformat(),
        method="dev_jwt",
    )
    signed = await gate.verify_and_sign(
        draft,
        thread_id=tid,
        sender=sender or RAD,
        authn=authn,
        sequence=1,
        nonce=generate_nonce(),
        in_reply_to=trigger,
    )
    assert signed.unlocked and signed.signed_envelope is not None
    return signed.signed_envelope


def _enrich_multi_patient_resources(resources: dict):
    # Case B: Desmond (61M, CTPA for acute dyspnea / saddle PE workup)
    resources["Condition/syn-cond-b-dvt"] = {
        "resourceType": "Condition",
        "id": "syn-cond-b-dvt",
        "subject": {"reference": "Patient/syn-patient-caseb"},
        "clinicalStatus": {"coding": [{"code": "active"}]},
        "onsetDateTime": "2026-11-10",
        "code": {"text": "Unprovoked proximal left femoral vein thrombosis"},
    }
    resources["Procedure/syn-proc-b-arthroscopy"] = {
        "resourceType": "Procedure",
        "id": "syn-proc-b-arthroscopy",
        "status": "completed",
        "subject": {"reference": "Patient/syn-patient-caseb"},
        "performedDateTime": "2026-11-03",
        "code": {"text": "Left knee arthroscopic meniscectomy"},
    }
    resources["ServiceRequest/syn-sr-b001"]["authoredOn"] = "2026-11-17"
    resources["MedicationRequest/syn-medreq-b-apixaban"] = {
        "resourceType": "MedicationRequest",
        "id": "syn-medreq-b-apixaban",
        "status": "on-hold",
        "intent": "order",
        "subject": {"reference": "Patient/syn-patient-caseb"},
        "authoredOn": "2026-11-11",
        "medicationCodeableConcept": {
            "text": "Apixaban 5 mg PO BID",
            "coding": [{"system": "http://www.nlm.nih.gov/research/umls/rxnorm", "code": "1364430"}],
        },
        "statusReason": {"text": "Held in ED pending emergent PERT catheter-directed intervention review."},
    }
    resources["Observation/syn-obs-b-troponin"] = {
        "resourceType": "Observation",
        "id": "syn-obs-b-troponin",
        "status": "final",
        "subject": {"reference": "Patient/syn-patient-caseb"},
        "effectiveDateTime": "2026-11-17",
        "code": {"text": "High-sensitivity troponin I", "coding": [{"system": "http://loinc.org", "code": "89579-7"}]},
        "valueQuantity": {"value": 148, "unit": "ng/L"},
        "referenceRange": [{"high": {"value": 34, "unit": "ng/L"}}],
    }
    resources["Observation/syn-obs-b-bnp"] = {
        "resourceType": "Observation",
        "id": "syn-obs-b-bnp",
        "status": "final",
        "subject": {"reference": "Patient/syn-patient-caseb"},
        "effectiveDateTime": "2026-11-17",
        "code": {"text": "NT-proBNP", "coding": [{"system": "http://loinc.org", "code": "33762-6"}]},
        "valueQuantity": {"value": 1820, "unit": "pg/mL"},
        "referenceRange": [{"high": {"value": 300, "unit": "pg/mL"}}],
    }
    resources["Observation/syn-obs-b-bp"] = {
        "resourceType": "Observation",
        "id": "syn-obs-b-bp",
        "status": "final",
        "subject": {"reference": "Patient/syn-patient-caseb"},
        "effectiveDateTime": "2026-11-17",
        "code": {"text": "Blood pressure"},
        "component": [
            {"code": {"coding": [{"system": "http://loinc.org", "code": "8480-6"}]}, "valueQuantity": {"value": 92, "unit": "mmHg"}},
            {"code": {"coding": [{"system": "http://loinc.org", "code": "8462-4"}]}, "valueQuantity": {"value": 58, "unit": "mmHg"}},
        ],
    }

    # Case C: Corinne (54F, CT abdomen/pelvis with incidental adrenal nodule)
    resources["Condition/syn-cond-c-htn"] = {
        "resourceType": "Condition",
        "id": "syn-cond-c-htn",
        "subject": {"reference": "Patient/syn-patient-casec"},
        "clinicalStatus": {"coding": [{"code": "active"}]},
        "code": {"text": "Resistant essential hypertension"},
    }
    resources["Observation/syn-obs-c-potassium"] = {
        "resourceType": "Observation",
        "id": "syn-obs-c-potassium",
        "status": "final",
        "subject": {"reference": "Patient/syn-patient-casec"},
        "effectiveDateTime": "2026-11-17",
        "code": {"text": "Potassium", "coding": [{"system": "http://loinc.org", "code": "2823-3"}]},
        "valueQuantity": {"value": 3.2, "unit": "mmol/L"},
    }
    resources["Observation/syn-obs-c-lipase"] = {
        "resourceType": "Observation",
        "id": "syn-obs-c-lipase",
        "status": "final",
        "subject": {"reference": "Patient/syn-patient-casec"},
        "effectiveDateTime": "2026-11-17",
        "code": {"text": "Lipase", "coding": [{"system": "http://loinc.org", "code": "3040-3"}]},
        "valueQuantity": {"value": 44, "unit": "U/L"},
    }

    # Case D: Leonard (63M, multiphasic liver MRI for cirrhosis surveillance)
    resources["Condition/syn-cond-d-cirrhosis"] = {
        "resourceType": "Condition",
        "id": "syn-cond-d-cirrhosis",
        "subject": {"reference": "Patient/syn-patient-cased"},
        "clinicalStatus": {"coding": [{"code": "active"}]},
        "code": {"text": "Compensated HCV cirrhosis"},
    }
    resources["Observation/syn-obs-d-afp"] = {
        "resourceType": "Observation",
        "id": "syn-obs-d-afp",
        "status": "final",
        "subject": {"reference": "Patient/syn-patient-cased"},
        "effectiveDateTime": "2026-11-16",
        "code": {"text": "Alpha-1-fetoprotein", "coding": [{"system": "http://loinc.org", "code": "1834-1"}]},
        "valueQuantity": {"value": 42.5, "unit": "ng/mL"},
        "referenceRange": [{"high": {"value": 8.4, "unit": "ng/mL"}}],
    }
    resources["Observation/syn-obs-d-tbili"] = {
        "resourceType": "Observation",
        "id": "syn-obs-d-tbili",
        "status": "final",
        "subject": {"reference": "Patient/syn-patient-cased"},
        "effectiveDateTime": "2026-11-16",
        "code": {"text": "Total bilirubin", "coding": [{"system": "http://loinc.org", "code": "1975-2"}]},
        "valueQuantity": {"value": 1.6, "unit": "mg/dL"},
    }
    resources["Observation/syn-obs-d-meld"] = {
        "resourceType": "Observation",
        "id": "syn-obs-d-meld",
        "status": "final",
        "subject": {"reference": "Patient/syn-patient-cased"},
        "effectiveDateTime": "2026-11-16",
        "code": {"text": "MELD-Na score"},
        "valueQuantity": {"value": 11, "unit": "{score}"},
    }


def test_classify_covers_multi_patient_and_clinical_history_queries():
    for q in (
        "What's the clinical history?",
        "What is Desmond's troponin and BNP?",
        "What are Corinne's potassium and lipase?",
        "What is Leonard's AFP, bilirubin, and MELD score?",
        "Does the patient have cirrhosis or adrenal history?",
        "What are the vitals and surgical history before CTPA or MRI?",
    ):
        assert classify(q) == "chart", q
    assert classify("Why was anticoagulation held?") == "medication"
    assert classify("what is a PE?") == "general"


async def test_casea_claims_remain_untouched_and_multi_patient_claims_work(world):
    # 1. Verify Case A claim IDs remain 100% untouched.
    ctx_a = (await world.client.get(world.path + "/context")).json()
    assert {c["claim_id"] for c in ctx_a["claims"]} == {
        "a-hgb-pre",
        "a-hgb-post",
        "a-egfr",
        "a-ddimer",
        "a-postop-day5",
        "a-medication",
        "a-stop-reason",
        "a-contrast-allergy",
        "a-order-reason",
        "a-no-anticoagulant",
    }

    # 2. Enrich Cases B, C, D and verify /context + /ask for each patient.
    _enrich_multi_patient_resources(world.resources)

    class ClinicalRouter:
        mode = "live"

        async def complete(self, req):
            if req.tools and req.messages[-1].role != "tool":
                from hilum.llm import ToolCall
                return LLMResponse("", [ToolCall("c1", "read_chart", {})], "openai", "gpt-6.2-astra", 25, {})
            tool_text = req.messages[-1].content
            return LLMResponse(
                "Summary from chart — " + tool_text[:140],
                [],
                "openai",
                "gpt-6.2-astra",
                30,
                {},
            )

    world.service.router = ClinicalRouter()

    for patient_ref, accession, question, expected_ref in [
        ("Patient/syn-patient-caseb", "SYN-ACC-B001", "What is Desmond's troponin and BNP?", "Observation/syn-obs-b-troponin"),
        ("Patient/syn-patient-casec", "SYN-ACC-C001", "What is Corinne's potassium?", "Observation/syn-obs-c-potassium"),
        ("Patient/syn-patient-cased", "SYN-ACC-D002", "What is Leonard's AFP and MELD?", "Observation/syn-obs-d-afp"),
    ]:
        world.thread.update(patient_ref=patient_ref, accession=accession)
        ctx = await world.client.get(world.path + "/context")
        assert ctx.status_code == 200, ctx.text
        claims = ctx.json()["claims"]
        verified = [c for c in claims if c["status"] == "verified"]
        assert any(expected_ref in c["fhir_refs"] for c in verified)

        ask_res = await world.client.post(
            world.path + "/ask",
            json={"client_request_id": str(uuid4()), "question": question},
        )
        assert ask_res.status_code == 200, ask_res.text
        body = ask_res.json()
        assert expected_ref in body["cited_refs"]
        assert "—" not in body["answer"]

    # Medication stop/hold question on Case B without Case A's hardcoded a-hgb-pre requirement:
    world.thread.update(patient_ref="Patient/syn-patient-caseb", accession="SYN-ACC-B001")
    med_res = await world.client.post(
        world.path + "/ask",
        json={"client_request_id": str(uuid4()), "question": "Why was apixaban held?"},
    )
    assert med_res.status_code == 200, med_res.text
    assert "MedicationRequest/syn-medreq-b-apixaban" in med_res.json()["cited_refs"]


async def test_a2a_chart_qa_verifies_radiologist_jws_and_signs_provider_summary_without_inbox_thread(world):
    _enrich_multi_patient_resources(world.resources)

    class SummaryRouter:
        mode = "live"

        async def complete(self, req):
            prompt = req.messages[-1].content
            if "68F" in prompt:
                text = (
                    "68F POD5 right total knee arthroplasty complicated by POD2 surgical-site hematoma "
                    "(Hgb 12.4 to 9.1 g/dL) — prophylactic enoxaparin stopped on POD2. "
                    "Confirmed moderate iodinated contrast allergy (diffuse urticaria); D-dimer 2,840 ng/mL FEU and eGFR 54 mL/min/1.73m2."
                )
            elif "61M" in prompt:
                text = (
                    "61M s/p left knee arthroscopic meniscectomy with unprovoked left femoral DVT presenting for CTPA due to shortness of breath. "
                    "Apixaban 5 mg BID is on hold pending PERT review; troponin I 148 ng/L, NT-proBNP 1,820 pg/mL, and BP 92/58 mmHg."
                )
            elif "54F" in prompt:
                text = (
                    "54F with resistant essential hypertension undergoing CT abdomen and pelvis. "
                    "Pertinent labs show hypokalemia (potassium 3.2 mmol/L) and lipase 44 U/L."
                )
            else:
                text = (
                    "63M with compensated HCV cirrhosis undergoing multiphasic liver MRI surveillance. "
                    "AFP is elevated at 42.5 ng/mL with total bilirubin 1.6 mg/dL and MELD-Na score 11."
                )
            return LLMResponse(text, [], "openai", "gpt-6.2-astra", 40, {})

    world.service.router = SummaryRouter()
    world.posts.clear()

    for patient_ref, accession, age_sex in [
        ("Patient/syn-patient-casea", "SYN-ACC-A001", "68F"),
        ("Patient/syn-patient-caseb", "SYN-ACC-B001", "61M"),
        ("Patient/syn-patient-casec", "SYN-ACC-C001", "54F"),
        ("Patient/syn-patient-cased", "SYN-ACC-D002", "63M"),
    ]:
        q_text = "What's the clinical history?"
        q_env = await _sign_rad_question(world.rad, q_text)
        res = await world.client.post(
            "/pr/v1/a2a/chart-qa",
            json={
                "question_envelope": q_env,
                "patient_ref": patient_ref,
                "accession": accession,
                "question": q_text,
            },
        )
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["grounding_gate"] == "UNLOCKED"
        assert data["provider_kid"] == world.service.gate.kid
        assert data["provider_kid"] != world.rad.kid
        assert age_sex in data["answer"]
        assert "—" not in data["answer"]
        assert "{" not in data["answer"]
        assert patient_ref in data["cited_refs"]
        assert data["fhir_refs"] == data["cited_refs"]

        ans_env = data["answer_envelope"]
        validator().validate(ans_env)
        verify_envelope_or_raise(ans_env, world.service.public_key)
        assert ans_env["type"] == "answer"
        assert ans_env["sender"]["role"] == "ordering_provider"
        assert ans_env["sender"]["actor_type"] == "agent"
        assert ans_env["in_reply_to"] == q_env["message_id"]
        assert ans_env["thread_id"] == q_env["thread_id"]
        for m in data["record_matches"]:
            if "template_key" in m:
                assert m["template_key"] in COPY["record_match_templates"]

    # Zero messages published to relay / zero phantom finding threads created!
    assert world.posts == []


async def test_a2a_chart_qa_rejects_tampered_or_wrong_role_envelopes_and_handles_chaos(world):
    q_text = "What's the clinical history?"
    q_env = await _sign_rad_question(world.rad, q_text)

    # 1. Tampered signature / body fails closed with 403
    tampered = deepcopy(q_env)
    tampered["body"]["text"] = "Tampered question?"
    bad_sig = await world.client.post(
        "/pr/v1/a2a/chart-qa",
        json={
            "question_envelope": tampered,
            "patient_ref": "Patient/syn-patient-casea",
            "accession": "SYN-ACC-A001",
            "question": "Tampered question?",
        },
    )
    assert bad_sig.status_code == 403

    # 2. Unregistered key fails closed with 403
    rogue = Ed25519KeyPair.generate("rogue-rad-key")
    rogue_env = await _sign_rad_question(rogue, q_text)
    unreg = await world.client.post(
        "/pr/v1/a2a/chart-qa",
        json={
            "question_envelope": rogue_env,
            "patient_ref": "Patient/syn-patient-casea",
            "accession": "SYN-ACC-A001",
            "question": q_text,
        },
    )
    assert unreg.status_code == 403

    # 3. Wrong sender role fails closed with 403
    wrong_role_env = await _sign_rad_question(
        world.rad, q_text, sender={"role": "ordering_provider", "actor_type": "agent", "participant_id": "provider-agent"}
    )
    wrong_role = await world.client.post(
        "/pr/v1/a2a/chart-qa",
        json={
            "question_envelope": wrong_role_env,
            "patient_ref": "Patient/syn-patient-casea",
            "accession": "SYN-ACC-A001",
            "question": q_text,
        },
    )
    assert wrong_role.status_code == 403

    # 4. Chaos offline returns deterministic fallback with grounding_gate REFUSED
    await world.service.traces.set_chaos_offline(True)
    chaos_res = await world.client.post(
        "/pr/v1/a2a/chart-qa",
        json={
            "question_envelope": q_env,
            "patient_ref": "Patient/syn-patient-casea",
            "accession": "SYN-ACC-A001",
            "question": q_text,
        },
    )
    assert chaos_res.status_code == 200
    c_data = chaos_res.json()
    assert c_data["chaos_offline"] is True
    assert c_data["grounding_gate"] == "REFUSED"
    assert c_data["answer_envelope"] is None
    assert c_data["badge"] == DETERMINISTIC_FALLBACK
    assert "68F" in c_data["answer"]
