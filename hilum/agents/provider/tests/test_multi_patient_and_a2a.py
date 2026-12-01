"""Tests for multi-patient Chart.claims() (Cases B, C, D) and signed /pr/v1/a2a/chart-qa."""

from copy import deepcopy
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from hilum.agents.provider.ask import classify
from hilum.agents.provider.settings import COPY
from hilum.agents.runner import ClinicalGroundingGate, DETERMINISTIC_FALLBACK
from hilum.llm import LLMResponse, ToolCall, UnsignedTurnDraft
from hilum.llm.evidence import validator
from hilum.llm.jcs import sha256_jcs
from hilum.sdk.py import Ed25519KeyPair, generate_nonce, verify_envelope_or_raise

from .conftest import AUTHN, RAD


async def _sign_rad_question(rad_pair: Ed25519KeyPair, question: str, *, thread_id: str | None = None,
                             sender=None, context=None):
    tid = thread_id or str(uuid4())
    trigger = str(uuid4())
    sender = sender or RAD
    context = context or {}
    gate = ClinicalGroundingGate(rad_pair.private_jwk(), rad_pair.kid, fhir_verifier=context.__getitem__)
    draft = UnsignedTurnDraft(
        message_type="question",
        body={"text": question, "client_request_id": trigger},
        visibility={"scope": "clinical_only"},
        cited_fhir_refs=list(context),
        cited_imaging_refs=[],
        cited_guideline_refs=[],
        peer_answer_envelope=None,
        trace_hashes=[],
        trigger_id=trigger,
        model="a2a-chart-qa",
        provider="hilum",
        runtime="native",
    )
    receipt = await gate.traces.record(
        thread_id=tid,
        in_reply_to=trigger,
        role=(sender or RAD)["role"],
        runtime="native",
        model="a2a-chart-qa",
        tool_name="a2a_chart_question",
        result={"question": question},
        cited_refs=list(context),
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


async def _chart_qa(world, question, *, refs=()):
    envelope = await _sign_rad_question(world.rad, question, context={r: world.resources[r] for r in refs})
    return await world.client.post("/pr/v1/a2a/chart-qa", json={
        "question_envelope": envelope, "question": question,
        "patient_ref": world.thread["patient_ref"], "accession": world.thread["accession"],
    })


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


@pytest.mark.parametrize("enriched", [False, True])
async def test_casea_claims_preserve_core_ids_and_project_available_evidence(world, enriched):
    observations = {"creatinine": 1.1, "platelets": 237, "inr": 1.0,
                    "vitals-hr": 96, "vitals-bp": "128/76", "vitals-spo2": 95}
    extra_refs = {
        **{f"obs-syn-obs-{k}": f"Observation/syn-obs-{k}" for k in observations},
        **{f"cond-syn-cond-{k}": f"Condition/syn-cond-{k}" for k in ("oa", "hematoma")},
        **{f"study-syn-img-{k}": f"ImagingStudy/syn-img-{k}" for k in ("a001", "a002")},
    }
    if not enriched:
        for ref in extra_refs.values():
            del world.resources[ref]
    ctx_a = (await world.client.get(world.path + "/context")).json()
    claims = {c["claim_id"]: c for c in ctx_a["claims"]}
    assert set(claims) == {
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
    } | (set(extra_refs) if enriched else set())
    if enriched:
        for key, ref in extra_refs.items():
            assert claims[key]["fhir_refs"] == [ref] and ref in world.reads
        assert {k: claims["obs-syn-obs-" + k]["fields"]["value"] for k in observations} == observations
        response = await world.client.post(world.path + "/ask", json={
            "question": "What is her creatinine?", "client_request_id": str(uuid4()),
        })
        assert response.status_code == 200 and "1.1 mg/dL" in response.json()["answer"]


async def test_multi_patient_claims_work(world):
    _enrich_multi_patient_resources(world.resources)

    class ClinicalRouter:
        mode = "live"

        async def complete(self, req):
            if req.tools and req.messages[-1].role != "tool":
                from hilum.llm import ToolCall
                return LLMResponse("", [ToolCall("c1", "read_chart", {})], "openai", "gpt-6.2-astra", 25, {})
            tool_text = req.messages[-1].content
            return LLMResponse(
                "Summary from chart \u2014 " + tool_text[:140],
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
        assert "\u2014" not in body["answer"]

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
                    "(Hgb 12.4 to 9.1 g/dL) \u2014 prophylactic enoxaparin stopped on POD2. "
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
        assert "\u2014" not in data["answer"]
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


@pytest.mark.parametrize("case,question,names", [
    ("b", "Is the patient on blood thinners?", ("apixaban", "lisinopril", "atorvastatin")),
    ("c", "Which medications are active or held?", ("metformin", "naproxen", "losartan")),
])
async def test_medication_evidence_and_prose_on_both_routes(world, monkeypatch, case, question, names):
    world.thread.update(patient_ref=f"Patient/syn-patient-case{case}", accession=f"SYN-ACC-{case.upper()}001")
    expected = {f"MedicationRequest/syn-medreq-{case}-{name}" for name in names}
    prose = ("Apixaban was stopped; lisinopril and atorvastatin are active." if case == "b" else
             "Metformin is on hold and naproxen was stopped. Losartan is active.")

    async def complete(req):
        if req.tools:
            assert "bullet" in req.messages[0].content and "markdown" in req.messages[0].content
            if req.messages[-1].role != "tool":
                return LLMResponse("", [ToolCall("chart", "read_chart", {})], "local", "chart-model", 1, {})
        facts = req.messages[-1].content.lower()
        assert all(name in facts for name in names)
        assert "recorded reason" in facts and "status active" in facts
        assert "imaging order" not in facts
        return LLMResponse(prose, [], "local", "chart-model", 1, {})

    monkeypatch.setattr(world.service.router, "complete", complete)
    ask = await world.client.post(world.path + "/ask", json={"client_request_id": str(uuid4()), "question": question})
    a2a = await _chart_qa(world, question)
    for result in (ask, a2a):
        assert result.status_code == 200, result.text
        assert result.json()["answer"] == prose and set(result.json()["cited_refs"]) == expected


async def test_allergies_and_hold_date_follow_the_chart(world):
    world.thread.update(patient_ref="Patient/syn-patient-casec", accession="SYN-ACC-C001")
    question = "What are her allergies?"
    for response in (await _chart_qa(world, question), await world.client.post(
        world.path + "/ask", json={"question": question, "client_request_id": str(uuid4())},
    )):
        assert response.status_code == 200, response.text
        assert set(response.json()["cited_refs"]) == {
            "AllergyIntolerance/syn-allergy-c-penicillin", "AllergyIntolerance/syn-allergy-c-contrast",
        }
    med = world.resources["MedicationRequest/syn-medreq-c-metformin"]
    for expected in ("2026-11-17", "2026-11-16", "current encounter"):
        if expected != "2026-11-17":
            med["statusReason"]["text"] = "Held around contrast administration."
            med["note"] = [{"text": "Held 2026-11-16."}] if expected == "2026-11-16" else []
        ctx = await world.client.get(world.path + "/context")
        reason = next(c for c in ctx.json()["claims"] if c["claim_id"] == "med-reason-syn-medreq-c-metformin")
        assert reason["fields"]["date"] == expected


async def test_historical_procedure_study_and_word_boundary_quotes(world):
    world.thread.update(patient_ref="Patient/syn-patient-cased", accession="SYN-ACC-D002")
    ctx = await world.client.get(world.path + "/context")
    claims = {c["claim_id"]: c for c in ctx.json()["claims"]}
    biopsy = claims["proc-syn-proc-d-biopsy"]
    assert biopsy["template"] == "procedure_recorded" and "days before" not in biopsy["text"]
    assert biopsy["fields"]["date"] == "2023-08-15" and biopsy["fhir_refs"] == ["Procedure/syn-proc-d-biopsy"]
    med_ref = "MedicationRequest/syn-medreq-d-ibuprofen"
    reason = claims["med-reason-syn-medreq-d-ibuprofen"]["fields"]["status_reason"]
    assert 0 < len(reason) <= 200 and world.resources[med_ref]["statusReason"]["text"].startswith(reason + " ")
    answer = await _chart_qa(world, "When was the prior MRI?")
    study = next(m for m in answer.json()["record_matches"] if m["ref"] == "ImagingStudy/syn-img-d001")
    assert study["slots"]["date"] == "2026-04-13" and "indeterminate hepatic observation" in study["text"]
    assert "2026-04-13" in answer.json()["answer"]


async def test_active_numeric_orders_must_be_tracked_to_enter_chart_history(world):
    order = world.resources["ServiceRequest/syn-sr-duplex"]
    for rid in ("1041", "1042"):
        world.resources[f"ServiceRequest/{rid}"] = dict(order, id=rid, status="active", code={"text": "CTA"})
    world.service.orders.proposals["ServiceRequest/1042/_history/1"] = world.resources["ServiceRequest/1042"]
    result = await _chart_qa(world, "What is the clinical history?")
    assert result.status_code == 200, result.text
    refs = result.json()["cited_refs"]
    assert "ServiceRequest/1041" not in refs and "ServiceRequest/1041" not in world.reads
    assert "ServiceRequest/1042" in refs and "ServiceRequest/syn-sr-duplex" in refs


@pytest.mark.parametrize("question,prose", [
    ("What is LI-RADS 5?", "LR-5 denotes definite hepatocellular carcinoma on imaging. It applies to an at-risk population."),
    ("What is a Wells score?", "A Wells score estimates the clinical probability of venous thromboembolism. There are separate rules for DVT and PE."),
    ("What is a PE?", "PE stands for pulmonary embolism. It usually results from a blood clot in a pulmonary artery."),
])
async def test_general_a2a_signs_only_patient_context(world, monkeypatch, question, prose):
    async def complete(req):
        assert req.messages[-1].content == question
        return LLMResponse(prose, [], "local", "reference-model", 1, {})

    monkeypatch.setattr(world.service.router, "complete", complete)
    patient = world.thread["patient_ref"]
    result = await _chart_qa(world, question, refs=[patient, "ImagingStudy/syn-img-a001"])
    assert result.status_code == 200, result.text
    data = result.json()
    verify_envelope_or_raise(data["answer_envelope"], world.service.public_key)
    assert data["answer"] == data["answer_envelope"]["body"]["text"] == prose
    assert data["record_matches"] == [] and data["cited_refs"] == [patient]
    assert data["answer_envelope"]["body"]["context_items"] == [{"fhir_refs": [patient]}]


async def test_decision_a2a_signs_deferral_and_verified_facts(world):
    result = await _chart_qa(world, "Should we restart enoxaparin?")
    assert result.status_code == 200, result.text
    data = result.json()
    verify_envelope_or_raise(data["answer_envelope"], world.service.public_key)
    text = data["answer_envelope"]["body"]["text"]
    assert text == data["answer"] and text.startswith(COPY["treatment_deferral"])
    assert "stopped" in text and "MedicationRequest/syn-medreq-enoxaparin" in data["cited_refs"]


@pytest.mark.parametrize("ref", ["Patient/syn-patient-caseb", "ImagingStudy/syn-img-a002", "ImagingStudy/syn-img-b001"])
async def test_a2a_rejects_signed_patient_or_study_mismatch(world, ref):
    result = await _chart_qa(world, "What is a PE?", refs=[ref])
    assert result.status_code == 403 and "answer_envelope" not in result.json()
    assert world.service.router.calls == 0


async def test_chaos_toggle_during_a2a_generation_returns_unsigned_verified_facts(world, monkeypatch):
    async def complete(req):
        await world.service.traces.set_chaos_offline(True)
        return LLMResponse("Unpublished model answer.", [], "local", "chart-model", 1, {})

    monkeypatch.setattr(world.service.router, "complete", complete)
    result = await _chart_qa(world, "What is her creatinine?")
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["chaos_offline"] and data["answer_envelope"] is None and data["grounding_gate"] == "REFUSED"
    assert "1.1 mg/dL" in data["answer"] and "Unpublished" not in data["answer"]


async def test_b4_07_a2a_enforces_directory_tr_binding_thread_participant_patient_accession_and_replay(world):
    from hilum.sdk.py import sign_envelope

    q_text = "What's the clinical history?"
    # 1. Positive on real relay thread
    real_env = await _sign_rad_question(world.rad, q_text, thread_id=world.thread["thread_id"])
    ok_res = await world.client.post(
        "/pr/v1/a2a/chart-qa",
        json={
            "question_envelope": real_env,
            "patient_ref": "Patient/syn-patient-casea",
            "accession": "SYN-ACC-A001",
            "question": q_text,
        },
    )
    assert ok_res.status_code == 200, ok_res.text

    # 2. Replay of already-answered question_envelope fails closed with 403
    replay_res = await world.client.post(
        "/pr/v1/a2a/chart-qa",
        json={
            "question_envelope": real_env,
            "patient_ref": "Patient/syn-patient-casea",
            "accession": "SYN-ACC-A001",
            "question": q_text,
        },
    )
    assert replay_res.status_code == 403

    # 3. Foreign patient_ref against existing Case A thread fails closed with 403
    foreign_env = await _sign_rad_question(world.rad, q_text, thread_id=world.thread["thread_id"])
    foreign_res = await world.client.post(
        "/pr/v1/a2a/chart-qa",
        json={
            "question_envelope": foreign_env,
            "patient_ref": "Patient/syn-patient-caseb",
            "accession": "SYN-ACC-B001",
            "question": q_text,
        },
    )
    assert foreign_res.status_code == 403

    # 4. Existing thread missing provider/covering participant fails closed with 403
    saved_participants = list(world.thread["participants"])
    try:
        world.thread["participants"] = [RAD]
        no_prov_env = await _sign_rad_question(world.rad, q_text, thread_id=world.thread["thread_id"])
        no_prov_res = await world.client.post(
            "/pr/v1/a2a/chart-qa",
            json={
                "question_envelope": no_prov_env,
                "patient_ref": "Patient/syn-patient-casea",
                "accession": "SYN-ACC-A001",
                "question": q_text,
            },
        )
        assert no_prov_res.status_code == 403
    finally:
        world.thread["participants"] = saved_participants

    # 5. Unknown random thread_id without accession (and empty signed context) fails closed with 403
    rand_no_acc = await _sign_rad_question(world.rad, q_text)
    no_acc_res = await world.client.post(
        "/pr/v1/a2a/chart-qa",
        json={
            "question_envelope": rand_no_acc,
            "patient_ref": "Patient/syn-patient-caseb",
            "accession": None,
            "question": q_text,
        },
    )
    assert no_acc_res.status_code == 403

    # 6. Unknown random thread_id with accession belonging to another patient fails closed with 403
    rand_bad_acc = await _sign_rad_question(world.rad, q_text)
    bad_acc_res = await world.client.post(
        "/pr/v1/a2a/chart-qa",
        json={
            "question_envelope": rand_bad_acc,
            "patient_ref": "Patient/syn-patient-caseb",
            "accession": "SYN-ACC-A001",
            "question": q_text,
        },
    )
    assert bad_acc_res.status_code == 403

    # 7. JWKS-only unlisted key (absent from /v1/directory/agents) fails closed with 403
    unlisted = Ed25519KeyPair.generate("jwks-only-non-dir-key")
    unlisted_env = await _sign_rad_question(unlisted, q_text, thread_id=world.thread["thread_id"])
    orig_relay = world.relay

    import httpx

    async def jwks_only_relay(req):
        if req.url.path == "/v1/jwks":
            return httpx.Response(
                200,
                json={"keys": [world.issuer.public_jwk(), world.rad.public_jwk(), unlisted.public_jwk(), world.service.public_key]},
            )
        return await orig_relay(req)

    world.service.transport = httpx.MockTransport(jwks_only_relay)
    try:
        jwks_res = await world.client.post(
            "/pr/v1/a2a/chart-qa",
            json={
                "question_envelope": unlisted_env,
                "patient_ref": "Patient/syn-patient-casea",
                "accession": "SYN-ACC-A001",
                "question": q_text,
            },
        )
        assert jwks_res.status_code == 403
    finally:
        world.service.transport = httpx.MockTransport(orig_relay)

    # 8. Valid directory radiologist key with non-tr: idempotency_key fails closed with 403
    non_tr_raw = dict(await _sign_rad_question(world.rad, q_text, thread_id=world.thread["thread_id"]))
    non_tr_raw.pop("signature", None)
    non_tr_raw["idempotency_key"] = "not-a-tr-receipt-key"
    non_tr_env = sign_envelope(non_tr_raw, world.rad)
    non_tr_res = await world.client.post(
        "/pr/v1/a2a/chart-qa",
        json={
            "question_envelope": non_tr_env,
            "patient_ref": "Patient/syn-patient-casea",
            "accession": "SYN-ACC-A001",
            "question": q_text,
        },
    )
    assert non_tr_res.status_code == 403


async def test_b4_07_inbox_single_pg_batch_summaries_and_docker_fhir_search_pagination(world, monkeypatch):
    import httpx
    import psycopg
    from hilum.agents.provider.chart import Chart

    # 1. Verify /pr/v1/inbox uses a single Postgres connection across N open threads
    tids = [str(uuid4()) for _ in range(4)]
    threads = [dict(world.thread, thread_id=t) for t in tids]
    connect_calls = 0

    class FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        async def fetchall(self):
            return list(self._rows)

        async def fetchone(self):
            return self._rows[0] if self._rows else None

    class FakeConn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def execute(self, sql, params=()):
            if "open_gates" in sql:
                return FakeCursor([
                    {"thread_id": tids[0], "gate_type": "finding_ack", "target_id": tids[0], "subject_hash": None, "category": 2},
                ])
            if "escalation_timers" in sql:
                return FakeCursor([
                    {"thread_id": tids[1], "category": 2, "timer_kind": "ack", "level": 0, "due_at": "2026-11-17T15:00:00Z", "status": "ACTIVE"},
                ])
            return FakeCursor([])

    async def fake_connect(*args, **kwargs):
        nonlocal connect_calls
        connect_calls += 1
        return FakeConn()

    orig_relay = world.relay

    async def multi_thread_relay(req):
        if req.method == "GET" and req.url.path == "/v1/threads":
            return httpx.Response(200, json={"threads": threads})
        return await orig_relay(req)

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", fake_connect)
    world.service.db_url = "postgresql://mock/hilum"
    world.service.transport = httpx.MockTransport(multi_thread_relay)
    try:
        inbox_res = await world.client.get("/pr/v1/inbox")
        assert inbox_res.status_code == 200, inbox_res.text
        assert connect_calls == 1
        out_threads = inbox_res.json()["threads"]
        assert len(out_threads) == 4
        assert len(out_threads[0]["open_gates"]) == 1
        assert out_threads[1]["active_timer"]["timer_kind"] == "ack"
        assert out_threads[2]["open_gates"] == [] and out_threads[2]["active_timer"] is None
    finally:
        world.service.db_url = None
        world.service.transport = httpx.MockTransport(orig_relay)

    # 2. Verify Chart.search() handles Docker HAPI host.docker.internal -> localhost _getpages next link
    med1 = deepcopy(world.resources["MedicationRequest/syn-medreq-enoxaparin"])
    med1.update(id="syn-medreq-page1", status="active")
    med2 = deepcopy(med1)
    med2.update(id="syn-medreq-page2", status="on-hold")

    def paged_fhir(req: httpx.Request) -> httpx.Response:
        if "_getpages" in str(req.url):
            return httpx.Response(200, json={
                "resourceType": "Bundle",
                "type": "searchset",
                "total": 2,
                "link": [{"relation": "self", "url": "http://localhost:8888/fhir?_getpages=abc&page=2"}],
                "entry": [{"resource": med2}],
            })
        if req.url.path == "/fhir/MedicationRequest":
            return httpx.Response(200, json={
                "resourceType": "Bundle",
                "type": "searchset",
                "total": 2,
                "link": [
                    {"relation": "self", "url": "http://localhost:8888/fhir/MedicationRequest?patient=syn-patient-casea"},
                    {"relation": "next", "url": "http://localhost:8888/fhir?_getpages=abc&page=2"},
                ],
                "entry": [{"resource": med1}],
            })
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(paged_fhir)) as hc:
        chart = Chart(hc, "http://host.docker.internal:8888/fhir", "Patient/syn-patient-casea", False, {})
        rows = await chart.search("MedicationRequest", "active,on-hold")
        assert [r["id"] for r in rows] == ["syn-medreq-page1", "syn-medreq-page2"]

