# SPDX-License-Identifier: Apache-2.0
"""Council-M1 (#75) & #88 hardening regression tests for hilum/llm and ClinicalGroundingGate."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from hilum.agents.runner import ClinicalGroundingGate
from hilum.agents.traces import AgentTraceRecorder
from hilum.llm.evidence import verify_evidence, verify_resource
from hilum.llm.types import UnsignedTurnDraft
from hilum.llm.untrusted import scrub_volatile_fields
from hilum.sdk.py import Ed25519KeyPair, generate_nonce


def test_entered_in_error_or_refuted_allergy_verification_status_rejected():
    for status in ("entered-in-error", "refuted"):
        allergy = {
            "resourceType": "AllergyIntolerance",
            "id": "a1",
            "verificationStatus": {"coding": [{"code": status}]},
        }
        with pytest.raises(ValueError, match="verificationStatus"):
            verify_resource("AllergyIntolerance/a1", allergy)


async def test_unsearched_anticoagulant_absence_claim_fails_closed():
    draft = UnsignedTurnDraft(
        "answer",
        {"text": "Patient has no active anticoagulant on file.", "answered_by": "agent_proposed"},
        {"scope": "clinical_only"},
        ["Patient/syn-patient-casea", "MedicationRequest/syn-medreq-enoxaparin"],
        [],
        [],
        None,
        [],
        str(uuid4()),
        "test",
        "test",
        "native",
    )

    async def fhir_reader_no_search(ref):
        if ref.startswith("MedicationRequest/"):
            return {"resourceType": "MedicationRequest", "id": "syn-medreq-enoxaparin", "status": "stopped"}
        return {"resourceType": "Patient", "id": "syn-patient-casea"}

    # Even a stopped MedicationRequest alone MUST NOT satisfy an anticoagulant absence claim (#113.3).
    with pytest.raises(ValueError, match="complete active medication search"):
        await verify_evidence(draft, str(uuid4()), AgentTraceRecorder(None), fhir_reader_no_search, None, None)

    async def fhir_reader_with_search(ref):
        if ref.startswith("MedicationRequest/"):
            return {"resourceType": "MedicationRequest", "id": "syn-medreq-enoxaparin", "status": "stopped"}
        return {
            "resource": {"resourceType": "Patient", "id": "syn-patient-casea"},
            "checks": {"active_med_search_complete": True},
        }

    refs = await verify_evidence(draft, str(uuid4()), AgentTraceRecorder(None), fhir_reader_with_search, None, None)
    assert "Patient/syn-patient-casea" in refs

    # Broader phrasing ("not on anticoagulation" / "not taking an anticoagulant") also requires complete search (#119).
    for phrasing in (
        "Patient is not on anticoagulation.",
        "Patient is not taking an anticoagulant.",
        "Patient has no anticoagulants on file.",
        "Patient is not currently on anticoagulation.",
        "Patient is without anticoagulation.",
    ):
        draft_alt = UnsignedTurnDraft(
            "answer",
            {"text": phrasing, "answered_by": "agent_proposed"},
            {"scope": "clinical_only"},
            ["MedicationRequest/syn-medreq-enoxaparin"],
            [],
            [],
            None,
            [],
            str(uuid4()),
            "test",
            "test",
            "native",
        )
        with pytest.raises(ValueError, match="complete active medication search"):
            await verify_evidence(draft_alt, str(uuid4()), AgentTraceRecorder(None), fhir_reader_no_search, None, None)


def test_scrub_volatile_fields_normalizes_envelope_crypto_and_trace_keys():
    payload = (
        '{"nonce":"abc123XYZ","sequence":4,"idempotency_key":"tr:'
        + "a" * 32
        + ':12345678-1234-12","signature":{"kid":"radiologist-agent-deadbeef","jws":"hdr..sig"}}'
    )
    scrubbed = scrub_volatile_fields(payload)
    assert "abc123XYZ" not in scrubbed
    assert "deadbeef" not in scrubbed
    assert "hdr..sig" not in scrubbed
    assert '"sequence":<SEQ>' in scrubbed
    assert "<TRACE_KEY>" in scrubbed


async def test_deterministic_order_draft_staging_allowed_under_chaos_offline():
    pair = Ed25519KeyPair.generate("prov-chaos-test")
    traces = AgentTraceRecorder(None)
    await traces.set_chaos_offline(True)
    tid = str(uuid4())
    trigger = str(uuid4())
    receipt = await traces.record(
        thread_id=tid,
        in_reply_to=trigger,
        role="ordering_provider",
        runtime="native",
        model="deterministic",
        tool_name="stage_order",
        result={"ok": True},
    )
    draft = UnsignedTurnDraft(
        "approval_request",
        {
            "gate_type": "patient_instruction",
            "target_id": "instr.go_to_ed_now",
            "subject_hash": "a" * 64,
            "summary": "Go to ED",
        },
        {"scope": "clinical_only"},
        [],
        [],
        [],
        None,
        [receipt.tool_result_sha256],
        trigger,
        "deterministic",
        "",
        "native",
    )
    gate = ClinicalGroundingGate(pair.private_jwk(), pair.kid, trace_recorder=traces)
    res = await gate.verify_and_sign(
        draft,
        thread_id=tid,
        sender={"participant_id": "provider-agent", "role": "ordering_provider", "actor_type": "agent"},
        authn={
            "issuer": "hilum-provider",
            "subject_sha256": "b" * 64,
            "auth_time": datetime.now(UTC).isoformat(),
            "method": "dev_jwt",
        },
        sequence=1,
        nonce=generate_nonce(),
    )
    assert res.unlocked is True and res.signed_envelope is not None
