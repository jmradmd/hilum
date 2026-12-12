# SPDX-License-Identifier: Apache-2.0
"""Phase 2 Stage 3 red-to-green hardening tests for runner, traces, evidence, untrusted, and replay."""

import asyncio
import json
from copy import copy
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from hilum.agents.runner import AgentRunner, ClinicalGroundingGate, ToolRegistry
from hilum.agents.traces import (
    AgentTraceRecorder,
    compute_tool_result_sha256,
    derive_trace_idempotency_key,
)
from hilum.llm.evidence import (
    citation_lists,
    sanitize_agent_prose,
    verify_evidence,
)
from hilum.llm.replay import ReplayStore, request_sha256
from hilum.llm.spend import LiveBudgetExceeded, reset_for_tests
from hilum.llm.types import (
    AgentTurnContext,
    ChaosOfflineError,
    LLMRequest,
    LLMResponse,
    Message,
    ToolCall,
    ToolSpec,
    UnsignedTurnDraft,
)
from hilum.llm.untrusted import scrub_volatile_fields
from hilum.sdk.py import Ed25519KeyPair, generate_nonce


def _make_gate(traces, *, fhir_verifier=None, chaos_check=None):
    pair = Ed25519KeyPair.generate("hardening-test-kid")
    reader = fhir_verifier or (
        lambda r: {"resourceType": "Patient", "id": "syn-patient-casec"}
        if r == "Patient/syn-patient-casec"
        else None
    )
    return ClinicalGroundingGate(
        pair.private_jwk(),
        pair.kid,
        fhir_verifier=reader,
        trace_recorder=traces,
        chaos_check=chaos_check,
    )


async def _sign_proposal(gate, details, *, cited_refs=None, trace_hashes=None, trigger=None, llm_latency_ms=0):
    refs = ["Patient/syn-patient-casec"] if cited_refs is None else list(cited_refs)
    tid = str(uuid4())
    trig = trigger or str(uuid4())
    draft = UnsignedTurnDraft(
        message_type="proposal",
        body={
            "proposal_type": "scheduling_readiness",
            "summary": "Scheduling readiness prepared for clinician review.",
            "details": details,
            "context_items": [{"label": "to:ordering_provider", "fhir_refs": refs}],
        },
        visibility={"scope": "clinical_only"},
        cited_fhir_refs=refs,
        cited_imaging_refs=[],
        cited_guideline_refs=[],
        peer_answer_envelope=None,
        trace_hashes=list(trace_hashes or []),
        trigger_id=trig,
        model="gpt-6.2-sol",
        provider="openai",
        runtime="native",
    )
    if llm_latency_ms:
        draft.llm_latency_ms = llm_latency_ms
    return await gate.verify_and_sign(
        draft,
        thread_id=tid,
        sender={"participant_id": "provider-agent", "actor_type": "agent", "role": "ordering_provider"},
        authn={
            "issuer": "hilum-provider",
            "subject_sha256": "0" * 64,
            "auth_time": "2026-12-01T00:00:00Z",
            "method": "dev_jwt",
        },
        sequence=1,
        nonce=generate_nonce(),
    )


async def test_l1_body_details_blocks_unverified_refs_uids_and_anticoag_claims():
    traces = AgentTraceRecorder(None)
    gate = _make_gate(traces)

    # 1. Fabricated FHIR ref in body.details must fail closed.
    res_fhir = await _sign_proposal(gate, {"prompt_kind": "scheduler_slot_preauth", "option_a": "See Patient/fake-999"})
    assert not res_fhir.unlocked

    # 2. Fabricated DICOM UID in body.details must fail closed.
    res_uid = await _sign_proposal(
        gate, {"prompt_kind": "scheduler_slot_preauth", "fov_roadmap_note": "Series 2.25.99999999999999"}
    )
    assert not res_uid.unlocked

    # 3. Unverified anticoagulant absence claim in body.details must fail closed.
    res_ac = await _sign_proposal(
        gate, {"prompt_kind": "scheduler_slot_preauth", "option_a": "Patient is off anticoagulation"}
    )
    assert not res_ac.unlocked

    # 4. Unverified fhir_version_ref in structured details must fail closed.
    res_sr = await _sign_proposal(
        gate,
        {
            "prompt_kind": "request_scheduling",
            "fhir_version_ref": "ServiceRequest/forged-99/_history/1",
        },
    )
    assert not res_sr.unlocked

    # 5. Benign prose-slash + em-dash in body.details is sanitized while structured keys stay intact.
    def reader(ref):
        if ref == "Patient/syn-patient-casec":
            return {"resourceType": "Patient", "id": "syn-patient-casec"}
        if ref == "ServiceRequest/syn-sr-c001/_history/1":
            return {"resourceType": "ServiceRequest", "id": "syn-sr-c001", "meta": {"versionId": "1"}}
        return None

    gate2 = _make_gate(AgentTraceRecorder(None), fhir_verifier=reader)
    res_ok = await _sign_proposal(
        gate2,
        {
            "prompt_kind": "scheduler_slot_preauth",
            "option_a": "Notify Patient/Proxy \u2014 confirm Appointment/slot",
            "study_instance_uid": "2.25.32816404978747237876866242326013674973",
            "fhir_version_ref": "ServiceRequest/syn-sr-c001/_history/1",
            "callback_phone": "555-0199",
        },
        cited_refs=["Patient/syn-patient-casec", "ServiceRequest/syn-sr-c001/_history/1"],
    )
    assert res_ok.unlocked
    details = res_ok.signed_envelope["body"]["details"]
    assert details["option_a"] == "Notify patient or proxy, confirm appointment slot"
    assert details["study_instance_uid"] == "2.25.32816404978747237876866242326013674973"
    assert details["fhir_version_ref"] == "ServiceRequest/syn-sr-c001/_history/1"


async def test_l2_invalid_tool_citations_and_non_json_output_record_sanitized_error():
    class TwoTurnRouter:
        def __init__(self):
            self.calls = 0

        async def complete(self, req):
            self.calls += 1
            if self.calls == 1:
                return LLMResponse("", [ToolCall("c1", "bad_tool", {})], "openai", "gpt-6.2-sol", 45, {})
            return LLMResponse("Done.", [], "openai", "gpt-6.2-sol", 30, {})

    async def bad_citations(_args):
        return {"fhir_refs": [12345], "leaked": "RAW_UNVALIDATED"}

    reg = ToolRegistry()
    reg.register(ToolSpec("bad_tool", "test", {"type": "object", "properties": {}}), bad_citations)
    traces = AgentTraceRecorder(None)
    ctx = AgentTurnContext(str(uuid4()), str(uuid4()), "radiologist", "rad-1", "sys", "usr")
    draft = await AgentRunner(TwoTurnRouter(), reg, traces).run_turn(ctx)
    assert not draft.fallback
    rows = await traces.list_for_thread(ctx.thread_id)
    assert len(rows) == 1
    assert rows[0].status == "ERROR"
    assert rows[0].tool_result_sha256 == compute_tool_result_sha256({"error": "INVALID_TOOL_CITATIONS"})

    # Non-JSON object inside tool output must not crash run_turn.
    async def non_json(_args):
        return {"fhir_refs": [object()]}

    reg2 = ToolRegistry()
    reg2.register(ToolSpec("bad_tool", "test", {"type": "object", "properties": {}}), non_json)
    traces2 = AgentTraceRecorder(None)
    ctx2 = AgentTurnContext(str(uuid4()), str(uuid4()), "radiologist", "rad-1", "sys", "usr")
    draft2 = await AgentRunner(TwoTurnRouter(), reg2, traces2).run_turn(ctx2)
    assert not draft2.fallback
    rows2 = await traces2.list_for_thread(ctx2.thread_id)
    assert rows2[0].status == "ERROR"
    assert rows2[0].tool_result_sha256 == compute_tool_result_sha256({"error": "INVALID_TOOL_CITATIONS"})

    async def non_json_value(_args):
        return {"unserializable": object()}

    reg3 = ToolRegistry()
    reg3.register(ToolSpec("bad_tool", "test", {"type": "object", "properties": {}}), non_json_value)
    traces3 = AgentTraceRecorder(None)
    ctx3 = AgentTurnContext(str(uuid4()), str(uuid4()), "radiologist", "rad-1", "sys", "usr")
    draft3 = await AgentRunner(TwoTurnRouter(), reg3, traces3).run_turn(ctx3)
    assert not draft3.fallback
    rows3 = await traces3.list_for_thread(ctx3.thread_id)
    assert rows3[0].status == "ERROR"
    assert rows3[0].tool_result_sha256 == compute_tool_result_sha256({"error": "INVALID_TOOL_OUTPUT"})


def test_l3_hyphenated_clinical_prose_sanitized_but_fabricated_ids_preserved():
    assert sanitize_agent_prose("Patient/follow-up planned.") == "patient follow-up planned."
    assert sanitize_agent_prose("Encounter/pre-auth submitted.") == "encounter pre-auth submitted."
    assert sanitize_agent_prose("Appointment/same-day consolidation.") == "appointment same-day consolidation."
    assert sanitize_agent_prose("Procedure/non-contrast MRI.") == "procedure non-contrast MRI."
    assert sanitize_agent_prose("Observation/check-in logged.") == "observation check-in logged."
    # Declared cited_fhir_refs and ID-like / unknown hyphenated refs remain untouched for fail-closed verification.
    assert sanitize_agent_prose("Patient/follow-up", cited_fhir_refs={"Patient/follow-up"}) == "Patient/follow-up"
    assert sanitize_agent_prose("Patient/syn-fake-999") == "Patient/syn-fake-999"
    assert sanitize_agent_prose("Patient/proxy-1") == "Patient/proxy-1"
    assert sanitize_agent_prose("Observation/abc-def") == "Observation/abc-def"
    assert sanitize_agent_prose("Task/reminder-1/_history/2") == "Task/reminder-1/_history/2"


async def test_l4_and_f5_latency_ms_and_replay_runtime_propagate_to_grounding_gate():
    class ReplayMultiTurnRouter:
        def __init__(self):
            self.calls = 0

        async def complete(self, req):
            self.calls += 1
            if self.calls == 1:
                return LLMResponse("", [ToolCall("t1", "chart", {})], "openai", "gpt-6.2-sol", 1234, {}, from_replay=True)
            return LLMResponse("Verified chart answer.", [], "openai", "gpt-6.2-sol", 567, {}, from_replay=True)

    async def chart_tool(_args):
        return {"fhir_refs": ["Patient/syn-patient-casec"]}

    reg = ToolRegistry()
    reg.register(ToolSpec("chart", "read", {"type": "object", "properties": {}}), chart_tool)
    traces = AgentTraceRecorder(None)
    ctx = AgentTurnContext(str(uuid4()), str(uuid4()), "ordering_provider", "provider-agent", "sys", "usr")
    draft = await AgentRunner(ReplayMultiTurnRouter(), reg, traces).run_turn(ctx)
    assert draft.llm_latency_ms == 1801
    assert draft.runtime == "replay"
    gate = _make_gate(traces)
    res = await gate.verify_and_sign(
        draft,
        thread_id=ctx.thread_id,
        sender={"participant_id": "provider-agent", "actor_type": "agent", "role": "ordering_provider"},
        authn={
            "issuer": "hilum-provider",
            "subject_sha256": "0" * 64,
            "auth_time": "2026-12-01T00:00:00Z",
            "method": "dev_jwt",
        },
        sequence=1,
        nonce=generate_nonce(),
    )
    assert res.unlocked
    rows = await traces.list_for_thread(ctx.thread_id)
    gate_row = next(r for r in rows if r.tool_name == "grounding_gate")
    assert gate_row.duration_ms == 1801
    assert gate_row.runtime == "replay"
    assert all(r.runtime == "replay" for r in rows)


async def test_l5_same_microsecond_trace_tie_and_in_memory_list_ordering():
    traces = AgentTraceRecorder(None)
    tid, trig = str(uuid4()), str(uuid4())
    fixed = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
    r1 = await traces.record(
        thread_id=tid, in_reply_to=trig, role="ordering_provider", runtime="native",
        model="gpt-6.2-sol", tool_name="t1", result={"step": 1},
    )
    r2 = await traces.record(
        thread_id=tid, in_reply_to=trig, role="ordering_provider", runtime="native",
        model="gpt-6.2-sol", tool_name="t2", result={"step": 2},
    )
    # Invert trace_id order with identical timestamps, mirroring Postgres ORDER BY created_at, trace_id.
    traces._rows = {
        "ffffffff-ffff-4fff-8fff-ffffffffffff": replace(r1, trace_id="ffffffff-ffff-4fff-8fff-ffffffffffff", created_at=fixed),
        "00000000-0000-4000-8000-000000000002": replace(r2, trace_id="00000000-0000-4000-8000-000000000002", created_at=fixed),
    }
    listed = await traces.list_for_thread(tid)
    assert [r.trace_id for r in listed] == [
        "00000000-0000-4000-8000-000000000002",
        "ffffffff-ffff-4fff-8fff-ffffffffffff",
    ]
    # Execution append order [r1, r2] differs from (created_at, trace_id) order [r2, r1], yet must unlock cleanly.
    gate = _make_gate(traces)
    draft = UnsignedTurnDraft(
        message_type="proposal",
        body={
            "proposal_type": "scheduling_readiness",
            "summary": "Verified readiness.",
            "details": {"prompt_kind": "scheduler_slot_preauth"},
            "context_items": [{"label": "to:ordering_provider", "fhir_refs": ["Patient/syn-patient-casec"]}],
        },
        visibility={"scope": "clinical_only"},
        cited_fhir_refs=["Patient/syn-patient-casec"],
        cited_imaging_refs=[],
        cited_guideline_refs=[],
        peer_answer_envelope=None,
        trace_hashes=[r1.tool_result_sha256, r2.tool_result_sha256],
        trigger_id=trig,
        model="gpt-6.2-sol",
        provider="openai",
        runtime="native",
    )
    res = await gate.verify_and_sign(
        draft,
        thread_id=tid,
        sender={"participant_id": "provider-agent", "actor_type": "agent", "role": "ordering_provider"},
        authn={
            "issuer": "hilum-provider",
            "subject_sha256": "0" * 64,
            "auth_time": "2026-12-01T00:00:00Z",
            "method": "dev_jwt",
        },
        sequence=1,
        nonce=generate_nonce(),
    )
    assert res.unlocked
    bound_rows = await traces.list_for_thread(tid)
    assert res.signed_envelope["idempotency_key"] == derive_trace_idempotency_key(
        [r.tool_result_sha256 for r in bound_rows], trig
    )


async def test_l6_f8_and_budget_degrade_do_not_poison_seen():
    reset_for_tests()
    try:
        mode = {"state": "chaos"}

        class FlakyRouter:
            async def complete(self, req):
                if mode["state"] == "chaos":
                    raise ChaosOfflineError("LLM_CHAOS_OFFLINE")
                if mode["state"] == "budget":
                    raise LiveBudgetExceeded("budget exhausted")
                if mode["state"] == "empty_length":
                    return LLMResponse("", [], "openai", "gpt-6.2-sol", 90, {}, raw_finish_reason="length")
                return LLMResponse("Recovered reply.", [], "openai", "gpt-6.2-sol", 110, {})

        runner = AgentRunner(FlakyRouter(), ToolRegistry(), AgentTraceRecorder(None))
        ctx = AgentTurnContext(str(uuid4()), str(uuid4()), "radiologist", "rad-1", "sys", "usr")

        d1 = await runner.run_turn(ctx)
        assert d1.fallback and d1.fallback_reason == "LLM_CHAOS_OFFLINE"

        mode["state"] = "budget"
        d2 = await runner.run_turn(ctx)
        assert d2.fallback and d2.fallback_reason == "LIVE_BUDGET_EXCEEDED"

        mode["state"] = "empty_length"
        d3 = await runner.run_turn(ctx)
        assert d3.fallback and d3.fallback_reason == "EMPTY_REPLY"

        mode["state"] = "ok"
        d4 = await runner.run_turn(ctx)
        assert not d4.fallback and d4.body["text"] == "Recovered reply."

        # Once succeeded, re-running the exact same trigger must still return DUPLICATE_TRIGGER.
        d5 = await runner.run_turn(ctx)
        assert d5.fallback and d5.fallback_reason == "DUPLICATE_TRIGGER"
    finally:
        reset_for_tests()


async def test_l7_citation_lists_dedupe_type_guard_and_none_narrative_safety():
    dup = citation_lists(
        {
            "fhir_draft_ref": "ServiceRequest/s1/_history/1",
            "context_items": [{"fhir_refs": ["ServiceRequest/s1/_history/1"]}],
        }
    )
    assert dup["fhir_refs"] == ["ServiceRequest/s1/_history/1"]
    with pytest.raises(ValueError):
        citation_lists({"fhir_draft_ref": 12345})

    draft = UnsignedTurnDraft(
        "proposal",
        {"text": None, "summary": "Verified summary.", "context_items": [{"text": None, "fhir_refs": []}]},
        {"scope": "clinical_only"},
        [],
        [],
        [],
        None,
        [],
        str(uuid4()),
        "gpt-6.2-sol",
        "openai",
        "native",
    )
    refs = await verify_evidence(draft, str(uuid4()), AgentTraceRecorder(None), lambda r: None, None, None)
    assert refs == []


async def test_f4_copied_grounding_gate_rebinds_chaos_check_to_new_traces():
    t_old = AgentTraceRecorder(None)
    t_new = AgentTraceRecorder(None)
    await t_new.set_chaos_offline(True)

    g1 = _make_gate(t_old)
    g2 = copy(g1)
    g2.traces = t_new
    assert await g2.chaos_check() is True

    res = await _sign_proposal(g2, {"prompt_kind": "scheduler_slot_preauth"})
    assert not res.unlocked

    # Explicit custom chaos_check override still wins over traces.is_chaos_offline.
    g3 = _make_gate(t_new, chaos_check=lambda: False)
    assert g3.chaos_check() is False


def test_r2_scrub_volatile_fields_normalizes_dynamic_service_requests_only():
    r_hapi_1 = LLMRequest(
        [Message("user", json.dumps({"fhir_refs": ["ServiceRequest/1042/_history/1", "ServiceRequest/syn-sr-c001"]}))],
        cassette_name="care_navigator.schedule-readiness",
    )
    r_hapi_2 = LLMRequest(
        [Message("user", json.dumps({"fhir_refs": ["ServiceRequest/1043/_history/2", "ServiceRequest/syn-sr-c001"]}))],
        cassette_name="care_navigator.schedule-readiness",
    )
    r_offline = LLMRequest(
        [
            Message(
                "user",
                json.dumps(
                    {
                        "fhir_refs": [
                            "ServiceRequest/syn-" + "a" * 48 + "/_history/1",
                            "ServiceRequest/syn-sr-c001",
                        ]
                    }
                ),
            )
        ],
        cassette_name="care_navigator.schedule-readiness",
    )
    r_diff_seed = LLMRequest(
        [Message("user", json.dumps({"fhir_refs": ["ServiceRequest/1042/_history/1", "ServiceRequest/syn-sr-b001"]}))],
        cassette_name="care_navigator.schedule-readiness",
    )
    assert request_sha256(r_hapi_1) == request_sha256(r_hapi_2) == request_sha256(r_offline)
    assert request_sha256(r_hapi_1) != request_sha256(r_diff_seed)
    assert "ServiceRequest/syn-sr-c001" in scrub_volatile_fields("ServiceRequest/syn-sr-c001")
    assert scrub_volatile_fields("ServiceRequest/9876") == "ServiceRequest/<DYNAMIC_SR>"


def test_replay_record_rejects_serialized_pixel_sentinels_without_publishing(tmp_path):
    store = ReplayStore(tmp_path)
    req = LLMRequest([Message("user", "Inspect candidate")], cassette_name="pixel_guard")
    sentinels = [
        LLMResponse('{"data_b64":"SENTINEL_PIXEL_TEXT"}', [], "openai", "gpt-6.2-sol", 10, {}),
        LLMResponse("data:image/png;base64,SENTINEL_DATA_URI", [], "openai", "gpt-6.2-sol", 10, {}),
        LLMResponse("iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB", [], "openai", "gpt-6.2-sol", 10, {}),
        LLMResponse(
            "",
            [ToolCall("c1", "inspect", {"note": "data:image/jpeg;base64,SENTINEL_ARG_URI"})],
            "openai",
            "gpt-6.2-sol",
            10,
            {},
        ),
    ]
    for bad in sentinels:
        with pytest.raises(ValueError, match="pixel payload") as exc_info:
            store.record(req, bad)
        # Diagnostic must remain payload-free.
        assert "SENTINEL" not in str(exc_info.value)
        assert not (tmp_path / "cassettes/pixel_guard.json").exists()
        assert not (tmp_path / "manifest.json").exists()

    # Ordinary clinical text round-trips cleanly.
    ok = LLMResponse("Reviewed series 2, candidate C04 ready for radiologist confirmation.", [], "openai", "gpt-6.2-sol", 15, {})
    store.record(req, ok)
    assert store.replay(req).text == ok.text


def test_b4_04_env_example_defaults_patient_bind_loopback_and_pin_slot():
    env_example = (Path(__file__).resolve().parents[3] / ".env.example").read_text(encoding="utf-8")
    lines = {line.split("=", 1)[0]: line.split("=", 1)[1] for line in env_example.splitlines() if "=" in line and not line.startswith("#")}
    assert lines.get("PATIENT_BIND") == "127.0.0.1"
    assert "PATIENT_DEMO_PIN" in lines and lines["PATIENT_DEMO_PIN"] == ""


async def test_b4_05_complete_fhir_r4_resource_types_fail_closed():
    gate = _make_gate(AgentTraceRecorder(None))
    for bad_ref in (
        "FamilyMemberHistory/syn-history",
        "AdverseEvent/syn-ae-1",
        "DetectedIssue/syn-di-1",
        "PlanDefinition/syn-pd-1",
        "ClinicalImpression/syn-ci-1",
        "Flag/syn-flag-1",
    ):
        res = await _sign_proposal(
            gate,
            {"prompt_kind": "scheduler_slot_preauth", "option_a": f"Reviewed {bad_ref}."},
        )
        assert not res.unlocked, f"Expected unverified R4 ref {bad_ref} to fail closed"


async def test_b4_05_string_proposal_details_and_barriers_verified_and_sanitized():
    gate = _make_gate(AgentTraceRecorder(None))

    async def sign_body(extra):
        tid, trig = str(uuid4()), str(uuid4())
        draft = UnsignedTurnDraft(
            message_type="proposal",
            body={
                "proposal_type": "unreachable_patient_ladder",
                "summary": "Prepared staff outreach summary.",
                "context_items": [{"label": "to:ordering_provider", "fhir_refs": ["Patient/syn-patient-casec"]}],
                **extra,
            },
            visibility={"scope": "clinical_only"},
            cited_fhir_refs=["Patient/syn-patient-casec"],
            cited_imaging_refs=[],
            cited_guideline_refs=[],
            peer_answer_envelope=None,
            trace_hashes=[],
            trigger_id=trig,
            model="gpt-6.2-sol",
            provider="openai",
            runtime="native",
        )
        return await gate.verify_and_sign(
            draft,
            thread_id=tid,
            sender={"participant_id": "provider-agent", "actor_type": "agent", "role": "ordering_provider"},
            authn={
                "issuer": "hilum-provider",
                "subject_sha256": "0" * 64,
                "auth_time": "2026-12-01T00:00:00Z",
                "method": "dev_jwt",
            },
            sequence=1,
            nonce=generate_nonce(),
        )

    # String proposal.body.details must fail closed on fabricated FHIR ref, UID, or unverified anticoag absence.
    assert not (await sign_body({"details": "See Patient/fake-999 for history."})).unlocked
    assert not (await sign_body({"details": "Inspect series 2.25.99999999999999."})).unlocked
    assert not (await sign_body({"details": "Patient has no active anticoagulant."})).unlocked

    # proposal.body.barriers (list[str]) must fail closed on the same unverified claims.
    assert not (await sign_body({"details": {}, "barriers": ["Patient/fake-888 cannot travel"]})).unlocked
    assert not (await sign_body({"details": {}, "barriers": ["Review clip 2.25.88888888888888"]})).unlocked
    assert not (await sign_body({"details": {}, "barriers": ["Patient is off anticoagulant"]})).unlocked

    # Benign prose-slash and em-dash in string details and barriers are sanitized cleanly and unlock.
    ok_str = await sign_body({"details": "Coordinate Patient/Proxy \u2014 Appointment/slot"})
    assert ok_str.unlocked
    assert ok_str.signed_envelope["body"]["details"] == "Coordinate patient or proxy, appointment slot"

    ok_bar = await sign_body({"details": {}, "barriers": ["Transport \u2014 confirm Patient/Proxy pickup"]})
    assert ok_bar.unlocked
    assert ok_bar.signed_envelope["body"]["barriers"] == ["Transport, confirm patient or proxy pickup"]


async def test_b4_05_mid_tool_timeout_retry_unlocks_via_draft_trace_ids_and_blocks_double_sign():
    state = {"attempt": 0}

    class TimeoutAfterToolRouter:
        async def complete(self, req):
            has_tool = any(m.role == "tool" for m in req.messages)
            if not has_tool:
                state["attempt"] += 1
                return LLMResponse(
                    "", [ToolCall(f"c-{state['attempt']}", "read_chart", {})], "openai", "gpt-6.2-sol", 50, {}
                )
            if state["attempt"] == 1:
                raise TimeoutError("simulated second-hop stall")
            return LLMResponse("Verified chart reply after retry.", [], "openai", "gpt-6.2-sol", 75, {})

    async def read_chart(_args):
        return {"fhir_refs": ["Patient/syn-patient-casec"], "attempt": state["attempt"]}

    reg = ToolRegistry()
    reg.register(ToolSpec("read_chart", "read", {"type": "object", "properties": {}}), read_chart)
    traces = AgentTraceRecorder(None)
    runner = AgentRunner(TimeoutAfterToolRouter(), reg, traces)
    ctx = AgentTurnContext(str(uuid4()), str(uuid4()), "ordering_provider", "provider-agent", "sys", "usr")

    # Attempt 1 executes the tool (recording an unbound receipt) and then times out on hop 2.
    first = await runner.run_turn(ctx)
    assert first.fallback and first.fallback_reason == "TIMEOUT"
    orphan_rows = await traces.list_for_thread(ctx.thread_id)
    assert len(orphan_rows) == 1 and orphan_rows[0].message_id is None

    # Attempt 2 retries the exact same trigger, succeeds, and must unlock cleanly via draft.trace_ids.
    second = await runner.run_turn(ctx)
    assert not second.fallback
    assert len(second.trace_ids) == 1 and second.trace_ids[0] != orphan_rows[0].trace_id

    gate = _make_gate(traces)
    sender = {"participant_id": "provider-agent", "actor_type": "agent", "role": "ordering_provider"}
    authn = {
        "issuer": "hilum-provider",
        "subject_sha256": "0" * 64,
        "auth_time": "2026-12-01T00:00:00Z",
        "method": "dev_jwt",
    }
    res = await gate.verify_and_sign(
        second, thread_id=ctx.thread_id, sender=sender, authn=authn, sequence=1, nonce=generate_nonce()
    )
    assert res.unlocked
    env = res.signed_envelope
    assert "trace_ids" not in env and "trace_ids" not in env["body"]

    # Bound traces must include ONLY retry tool receipt + grounding_gate (matching relay audit tr: digest).
    all_rows = await traces.list_for_thread(ctx.thread_id)
    bound_rows = [r for r in all_rows if r.message_id == env["message_id"]]
    unbound_rows = [r for r in all_rows if r.message_id is None]
    assert len(unbound_rows) == 1 and unbound_rows[0].trace_id == orphan_rows[0].trace_id
    assert len(bound_rows) == 2
    assert env["idempotency_key"] == derive_trace_idempotency_key(
        [r.tool_result_sha256 for r in bound_rows], ctx.trigger_id
    )

    # Re-signing the same (trigger_id, role) must still fail closed as previously bound!
    dup = await gate.verify_and_sign(
        second, thread_id=ctx.thread_id, sender=sender, authn=authn, sequence=2, nonce=generate_nonce()
    )
    assert not dup.unlocked

    # A forged trace_id belonging to another trigger must fail closed.
    other_ctx = AgentTurnContext(ctx.thread_id, str(uuid4()), "ordering_provider", "provider-agent", "sys", "usr")
    forged = UnsignedTurnDraft(
        "answer",
        {"answered_by": "agent_proposed", "text": "Forged."},
        {"scope": "clinical_only"},
        ["Patient/syn-patient-casec"],
        [],
        [],
        None,
        [orphan_rows[0].tool_result_sha256],
        other_ctx.trigger_id,
        "gpt-6.2-sol",
        "openai",
        "native",
        trace_ids=[orphan_rows[0].trace_id],
    )
    assert not (
        await gate.verify_and_sign(
            forged, thread_id=ctx.thread_id, sender=sender, authn=authn, sequence=2, nonce=generate_nonce()
        )
    ).unlocked


@pytest.mark.parametrize("fabricated", ["Patient/alice", "Observation/forged", "MedicationRequest/warfarin"])
async def test_o1b_verify_evidence_rejects_fabricated_alpha_fhir_ref_before_sanitization(fabricated):
    # sanitize_agent_prose must never mask arbitrary ResourceType/<alpha_word> strings.
    assert sanitize_agent_prose(f"Reviewed {fabricated}.") == f"Reviewed {fabricated}."

    seen = []

    async def fhir_reader(ref):
        seen.append(ref)
        if ref == "Patient/syn-patient-casea":
            return {"resourceType": "Patient", "id": "syn-patient-casea"}
        return None

    traces = AgentTraceRecorder(None)
    gate = _make_gate(traces, fhir_verifier=fhir_reader)
    thread_id = str(uuid4())
    trigger_id = str(uuid4())
    sender = {"actor_type": "agent", "role": "ordering_provider", "participant_id": "provider-agent"}
    authn = {
        "issuer": "hilum-provider",
        "subject_sha256": "0" * 64,
        "auth_time": "2026-12-01T00:00:00Z",
        "method": "dev_jwt",
    }
    draft = UnsignedTurnDraft(
        "answer",
        {
            "answered_by": "agent_proposed",
            "text": f"Contact Patient/Proxy at Encounter/ED; see {fabricated} and Patient/syn-patient-casea.",
        },
        {"scope": "clinical_only"},
        ["Patient/syn-patient-casea"],
        [],
        [],
        None,
        [],
        trigger_id,
        "gpt-6.2-sol",
        "openai",
        "native",
    )
    res = await gate.verify_and_sign(
        draft, thread_id=thread_id, sender=sender, authn=authn, sequence=1, nonce=generate_nonce()
    )
    assert not res.unlocked and res.signed_envelope is None
    assert fabricated in seen
    assert "Patient/Proxy" not in seen and "Encounter/ED" not in seen

    # When the alphabetic ref IS verified out-of-band, it unlocks and stays verbatim while curated shorthand cleans.
    verified_seen = []

    async def verifying_reader(ref):
        verified_seen.append(ref)
        rt, rid = ref.split("/", 1)
        return {"resourceType": rt, "id": rid}

    traces2 = AgentTraceRecorder(None)
    gate2 = _make_gate(traces2, fhir_verifier=verifying_reader)
    res2 = await gate2.verify_and_sign(
        draft, thread_id=str(uuid4()), sender=sender, authn=authn, sequence=1, nonce=generate_nonce()
    )
    assert res2.unlocked and res2.signed_envelope is not None
    assert fabricated in verified_seen
    assert res2.signed_envelope["body"]["text"] == (
        f"Contact patient or proxy at Encounter ED; see {fabricated} and Patient/syn-patient-casea."
    )


async def test_truncation_normalized_across_providers_and_degraded_before_tools(monkeypatch):
    from hilum.llm.providers import google_provider, openai_compat
    from hilum.llm.types import ToolCall, ToolSpec

    # 1. OpenAI Responses API: incomplete max_output_tokens with partial tool_calls still reports "length".
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai,gemini")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-synthetic-trunc")
    monkeypatch.setenv("GEMINI_API_KEY", "gm-synthetic-trunc")
    monkeypatch.setenv("LLM_OPENAI_API_MODE", "responses")

    def openai_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "gpt-6.2-sol",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [
                    {"type": "function_call", "call_id": "call_1", "name": "lookup", "arguments": '{"id":"1"}'},
                ],
                "usage": {"total_tokens": 50},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(openai_handler)) as client:
        req = LLMRequest(
            [Message("user", "check")],
            tools=[ToolSpec("lookup", "lookup", {"type": "object", "properties": {"id": {"type": "string"}}})],
            provider="openai",
            model="gpt-6.2-sol",
        )
        res = await openai_compat.complete(client, req, 5.0)
        assert res.raw_finish_reason == "length" and len(res.tool_calls) == 1

    # 2. Google Gemini: uppercase MAX_TOKENS normalizes to lowercase "max_tokens".
    def gemini_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "modelVersion": "gemini-4-neon",
                "candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "Partial prose"}]}}],
                "usageMetadata": {"totalTokenCount": 42},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(gemini_handler)) as client:
        req = LLMRequest([Message("user", "check")], provider="gemini", model="gemini-4-neon")
        res = await google_provider.complete(client, req, 5.0)
        assert res.raw_finish_reason == "max_tokens" and res.text == "Partial prose"

    # 3. AgentRunner degrades both non-empty truncated prose and truncated tool calls with zero tool executions.
    executed = []
    registry = ToolRegistry()

    async def tool_fn(args):
        executed.append(args)
        return {"ok": True}

    registry.register(ToolSpec("lookup", "lookup", {"type": "object", "properties": {"id": {"type": "string"}}}), tool_fn)

    class TruncatingRouter:
        def __init__(self, reply):
            self._reply = reply

        async def complete(self, req):
            return self._reply

    for reply in (
        LLMResponse("Cut-off clinical sentence", [], "gemini", "gemini-4-neon", 50, {}, raw_finish_reason="MAX_TOKENS"),
        LLMResponse("", [ToolCall("c1", "lookup", {"id": "1"})], "openai", "gpt-6.2-sol", 50, {}, raw_finish_reason="length"),
    ):
        runner = AgentRunner(TruncatingRouter(reply), registry, AgentTraceRecorder(None))
        ctx = AgentTurnContext(str(uuid4()), str(uuid4()), "radiologist", "rad-1", "sys", "usr")
        draft = await runner.run_turn(ctx)
        assert draft.fallback is True
        assert draft.fallback_reason == "TRUNCATED_REPLY"
    assert executed == []

    # 4. Direct router.complete() clinical consumers (e.g., provider followup.generate) also reject truncated prose.
    from types import SimpleNamespace
    from hilum.agents.provider import followup
    from hilum.agents.provider.settings import ProviderError

    class TruncatingLiveRouter(TruncatingRouter):
        mode = "live"
        provider = "openai"

    async def _not_offline():
        return False

    fake_turn = SimpleNamespace(
        service=SimpleNamespace(
            traces=SimpleNamespace(is_chaos_offline=_not_offline),
            router=TruncatingLiveRouter(
                LLMResponse("Cut-off follow-up recommendation", [], "openai", "gpt-6.2-sol", 25, {}, raw_finish_reason="length")
            ),
        )
    )
    with pytest.raises(ProviderError) as exc_info:
        await followup.generate(fake_turn, "test_trunc", "system", "facts")
    assert exc_info.value.status == 503 and exc_info.value.code == "LLM_UNAVAILABLE"


@pytest.mark.parametrize("change", [{}, {"manifest_revision": 2}, {"withdrawn_at": "2026-12-01T00:01:00Z"}],
                         ids=["stable", "revision-advanced", "withdrawn"])
async def test_verbatim_destination_rechecked_after_fhir_read(change):
    from hilum_core.grounding import V1V9Context
    from hilum_core.jcs import subject_hash

    tid = str(uuid4())
    subject = {"board_ref_hash": "a" * 64, "appearance_ref_hash": "b" * 64}
    live = {"thread_id": tid, "thread_kind": "tb_case_appearance", "subject": subject, "manifest_revision": 1}
    pinned = {**subject, "manifest_revision": 1}
    ref = "Observation/synthetic"
    reads = []

    async def thread_reader(thread_id):
        reads.append(thread_id)
        return live.copy()

    async def fhir_reader(requested):
        reads.append(requested)
        await asyncio.sleep(0)
        live.update(change)
        return {"resourceType": "Observation", "id": "synthetic", "status": "final", "meta": {"versionId": "1"}}

    pair = Ed25519KeyPair.generate("destination-race")
    gate = ClinicalGroundingGate(
        pair.private_jwk(), pair.kid, verbatim_mode=True, contract_version="1.2.0",
        trace_recorder=AgentTraceRecorder(None), chaos_check=lambda: False,
        fhir_verifier=fhir_reader, thread_reader=thread_reader,
    )
    text = "Synthetic observation."
    schema = {
        "type": "object", "additionalProperties": False, "required": ["answered_by", "text", "context_items"],
        "properties": {
            "answered_by": {"const": "agent_proposed"}, "text": {"type": "string"},
            "context_items": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["fhir_refs"],
                "properties": {"fhir_refs": {"type": "array", "items": {"type": "string"}}},
            }},
        },
    }
    context = V1V9Context("confirmed", "confirmed", pinned, subject_hash(pinned), schema=schema, verified_text=text)
    body = {"answered_by": "agent_proposed", "text": text, "context_items": [{"fhir_refs": [ref]}]}
    draft = UnsignedTurnDraft("answer", body, {"scope": "clinical_only"}, [ref], [], [], None, [],
                              str(uuid4()), "synthetic", "synthetic", "native")
    result = await gate.verify_and_sign(
        draft, thread_id=tid, v1_v9_context=context, sequence=1, nonce=generate_nonce(),
        sender={"participant_id": "radiologist-agent", "actor_type": "agent", "role": "radiologist"},
        authn={"issuer": "hilum-relay", "subject_sha256": "0" * 64,
               "auth_time": "2026-12-01T00:00:00Z", "method": "dev_jwt"},
    )
    receipt, = await gate.traces.list_for_thread(tid)
    if change:
        assert reads == [tid, ref, tid]
        assert not result.unlocked and result.signed_envelope is None
        assert receipt.status == "REFUSED" and receipt.message_id is None
    else:
        assert reads == [tid, ref, tid, tid]
        assert result.unlocked and result.signed_envelope["body"] == body
        assert receipt.status == "UNLOCKED"
        assert receipt.manifest_revision == 1


async def test_chart_selector_propagates_live_budget_exceeded_instead_of_false_negative():
    from hilum.agents.radiologist.turns import ChartSelector

    class ExhaustedRouter:
        mode = "live"

        async def complete(self, req):
            raise LiveBudgetExceeded("synthetic budget exhausted")

    selector = ChartSelector(ExhaustedRouter(), "AllergyIntolerance/syn-allergy-penicillin")
    with pytest.raises(LiveBudgetExceeded):
        await selector.complete(LLMRequest([Message("user", "Penicillin allergy?")]))


async def test_grounding_gate_catches_tb_revision_change_during_final_chaos_check():
    from hilum_core.grounding import V1V9Context
    from hilum_core.jcs import subject_hash
    from hilum.sdk.py.crypto import Ed25519KeyPair, generate_nonce

    tid = str(uuid4())
    ref = "Observation/syn-obs-race2"
    board = "a" * 64
    appearance = "b" * 64
    pinned = {"board_ref_hash": board, "appearance_ref_hash": appearance, "manifest_revision": 1}
    live = {"thread_id": tid, "thread_kind": "tb_case_appearance",
            "subject": {"board_ref_hash": board, "appearance_ref_hash": appearance}, "manifest_revision": 1}
    chaos_calls = 0

    def chaos_check():
        nonlocal chaos_calls
        chaos_calls += 1
        if chaos_calls == 3:
            # Advance manifest revision during the final pre-sign chaos check inside signing_transaction.
            live["manifest_revision"] = 2
        return False

    async def fhir_reader(requested):
        return {"resourceType": "Observation", "id": "syn-obs-race2", "status": "final", "meta": {"versionId": "1"}}

    pair = Ed25519KeyPair.generate("final-chaos-race")
    gate = ClinicalGroundingGate(
        pair.private_jwk(), pair.kid, verbatim_mode=True, contract_version="1.2.0",
        trace_recorder=AgentTraceRecorder(None), chaos_check=chaos_check,
        fhir_verifier=fhir_reader, thread_reader=lambda _tid: dict(live),
    )
    text = "Synthetic observation."
    schema = {
        "type": "object", "additionalProperties": False, "required": ["answered_by", "text", "context_items"],
        "properties": {
            "answered_by": {"const": "agent_proposed"}, "text": {"type": "string"},
            "context_items": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["fhir_refs"],
                "properties": {"fhir_refs": {"type": "array", "items": {"type": "string"}}},
            }},
        },
    }
    context = V1V9Context("confirmed", "confirmed", pinned, subject_hash(pinned), schema=schema, verified_text=text)
    body = {"answered_by": "agent_proposed", "text": text, "context_items": [{"fhir_refs": [ref]}]}
    draft = UnsignedTurnDraft("answer", body, {"scope": "clinical_only"}, [ref], [], [], None, [],
                              str(uuid4()), "synthetic", "synthetic", "native")
    result = await gate.verify_and_sign(
        draft, thread_id=tid, v1_v9_context=context, sequence=1, nonce=generate_nonce(),
        sender={"participant_id": "radiologist-agent", "actor_type": "agent", "role": "radiologist"},
        authn={"issuer": "hilum-relay", "subject_sha256": "0" * 64,
               "auth_time": "2026-12-01T00:00:00Z", "method": "dev_jwt"},
    )
    assert not result.unlocked and result.signed_envelope is None
