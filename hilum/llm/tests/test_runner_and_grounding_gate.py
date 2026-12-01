import asyncio
import json
import math
import time
from copy import deepcopy
from dataclasses import fields, replace
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from hilum.agents.runner import (AgentRunner, ClinicalGroundingGate, DETERMINISTIC_FALLBACK,
                                 MAX_AUTONOMOUS_A2A_HOPS, ToolRegistry, count_autonomous_hops)
from hilum.agents.traces import AgentTraceRecorder, compute_tool_result_sha256, derive_trace_idempotency_key
from hilum.llm import AgentTurnContext, ImagePart, LLMResponse, ToolCall, ToolSpec, UnsignedTurnDraft
from hilum.llm.evidence import sanitize_agent_prose, validator, verify_resource
from hilum.llm.jcs import canonicalize, sha256_jcs
from hilum.llm.signatures import private_handle, sign_envelope, verify_envelope

VECTORS = json.loads((Path(__file__).resolve().parents[2] / "protocol/v1/test-vectors.json").read_bytes())["vectors"]
PEER = VECTORS[2]["signed_envelope"]
IMAGE = PEER["body"]["context_items"][0]["imaging_refs"][0]
TRIGGER = PEER["in_reply_to"]
FHIR = "Observation/syn-1"
RESULT = {"fhir_refs": [FHIR], "imaging_refs": [IMAGE], "value": 12}
SPEC = ToolSpec("read_chart", "Read synthetic chart", {"type": "object", "additionalProperties": False})


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("LLM_CHAOS_OFFLINE", raising=False)
    monkeypatch.delenv("HILUM_DB_URL", raising=False)


def ctx(**kwargs):
    return replace(AgentTurnContext(PEER["thread_id"], TRIGGER, "ordering_provider", "provider-agent",
                                   "Only cite verified evidence.", "Read chart."), **kwargs)


def reply(text="", calls=()):
    return LLMResponse(text, list(calls), "synthetic", "synthetic-model", 0, {})


class Router:
    def __init__(self, *responses):
        self.requests = []
        self.responses = responses

    async def complete(self, req):
        self.requests.append(req)
        return self.responses[min(len(self.requests), len(self.responses)) - 1]


def registry(handler=None, peer=False):
    tools = ToolRegistry()
    tools.register(SPEC, handler or AsyncMock(return_value=RESULT), peer=peer)
    return tools


def turn_draft(**kwargs):
    return replace(UnsignedTurnDraft("answer", {"answered_by": "agent_proposed", "text": "Synthetic chart result."},
                                    {"scope": "clinical_only"}, [FHIR], [IMAGE], [], None, [], TRIGGER,
                                    "synthetic-model", "synthetic", "native"), **kwargs)


def gate(recorder, **kwargs):
    defaults = dict(trace_recorder=recorder, fhir_verifier=lambda ref: {
        "resourceType": "Observation", "id": "syn-1", "status": "final"},
        imaging_verifier=lambda ref: ref == IMAGE, peer_answer_verifier=lambda envelope: VECTORS[2]["public_jwk"])
    key = VECTORS[1]["private_jwk"]
    return ClinicalGroundingGate(key, key["kid"], **(defaults | kwargs))


async def sign(g, draft, **kwargs):
    u = VECTORS[1]["unsigned_envelope"]
    params = {k: u[k] for k in ("thread_id", "authn", "sender", "sequence", "nonce", "created_at")}
    return await g.verify_and_sign(draft, **(params | kwargs))


@pytest.mark.parametrize("vector", VECTORS, ids=lambda v: v["id"])
def test_frozen_crypto_vectors(vector):
    unsigned = vector["unsigned_envelope"]
    if vector["valid"]:
        assert canonicalize(unsigned) == vector["canonical_jcs_utf8"].encode()
        assert sha256_jcs(unsigned) == vector["canonical_jcs_sha256"]
        kid = vector["public_jwk"]["kid"]
        assert sign_envelope(unsigned, private_handle(vector["private_jwk"], kid), kid) == vector["signed_envelope"]
    assert verify_envelope(vector["signed_envelope"], vector["public_jwk"]) is vector["valid"]
    if "trace_hashes" in vector:
        assert derive_trace_idempotency_key(vector["trace_hashes"], vector["trigger_id"]) == unsigned["idempotency_key"]


def test_jcs_number_and_utf16_edges():
    assert canonicalize([1e-7, 1e-6, 1e20, 1e21, 333333333.33333329, 5e-324, -0.0]) == (
        b"[1e-7,0.000001,100000000000000000000,1e+21,333333333.3333333,5e-324,0]")
    assert canonicalize({"\ue000": 1, "😀": 2}).decode() == '{"😀":2,"\ue000":1}'
    for value in (math.nan, math.inf, 2**53, "\ud800", {1: 2}):
        with pytest.raises((ValueError, TypeError)):
            canonicalize(value)


async def test_runner_caps_deadlines_and_dedup():
    call = ToolCall("verbatim:1", SPEC.name, {})
    router = Router(reply(calls=[call]), reply("received"))
    recorder = AgentTraceRecorder(None)
    runner = AgentRunner(router, registry(), recorder)
    assert (runner.max_turns, runner.max_peer_hops, runner.per_call_timeout_s, runner.e2e_timeout_s) == (3, 1, 8, 14)
    assert not any("key" in k or "jwk" in k for k in (*vars(runner), *(f.name for f in fields(AgentTurnContext))))
    before = time.monotonic()
    draft = await runner.run_turn(ctx())
    assert before + 14 <= router.requests[0].deadline_monotonic <= time.monotonic() + 14
    assert router.requests[0].timeout_s == 8
    assert router.requests[1].deadline_monotonic == router.requests[0].deadline_monotonic
    m = router.requests[1].messages[-1]
    assert (m.role, m.tool_call_id, m.name) == ("tool", "verbatim:1", SPEC.name)
    assert json.loads(m.content) == RESULT
    assert not draft.fallback and draft.trace_hashes == [compute_tool_result_sha256(RESULT)]
    assert (await runner.run_turn(ctx())).fallback_reason == "DUPLICATE_TRIGGER"
    second = ctx(trigger_id=str(uuid4()), deadline_monotonic=time.monotonic() + 2)
    assert not (await runner.run_turn(second)).fallback
    assert len(router.requests) == 3 and router.requests[-1].deadline_monotonic == second.deadline_monotonic
    assert second.deadline_monotonic - time.monotonic() <= router.requests[-1].timeout_s <= 2
    assert not (await runner.run_turn(ctx(role="radiologist"))).fallback
    assert (await runner.run_turn(ctx(peer_hops_used=2, trigger_id=str(uuid4())))).fallback_reason == "PEER_HOP_LIMIT"


async def test_six_turn_pacs_budget_is_per_instance():
    calls = [reply(calls=[ToolCall(str(i), SPEC.name, {})]) for i in range(5)]
    router = Router(*calls, reply("C02"))
    runner = AgentRunner(router, registry(), AgentTraceRecorder(None), max_turns=6,
                         per_call_timeout_s=15.0, e2e_timeout_s=25.0)
    start = time.monotonic()
    draft = await runner.run_turn(ctx())
    assert not draft.fallback and draft.body["text"] == "C02"
    assert len(router.requests) == 6 and len(draft.trace_hashes) == 5
    assert all(req.timeout_s == 15 for req in router.requests)
    deadline = router.requests[0].deadline_monotonic
    assert start + 25 <= deadline <= time.monotonic() + 25
    assert all(req.deadline_monotonic == deadline for req in router.requests)
    assert (AgentRunner.max_turns, AgentRunner.max_peer_hops,
            AgentRunner.per_call_timeout_s, AgentRunner.e2e_timeout_s) == (3, 1, 8, 14)


async def test_images_follow_all_tool_results_and_never_reach_receipts(monkeypatch):
    tiles = [ImagePart("image/png", "Y29hcnNl", {"candidate_id": "C01", "frame1": 8}),
             ImagePart("image/png", "ZGVuc2U=", {"candidate_id": "D02", "slice_index": 31})]
    outputs = [{"count": 1}, {"fhir_refs": [FHIR]}, {"count": 2}]
    handler = AsyncMock(side_effect=[outputs[0] | {"_images": tiles[:1]}, outputs[1],
                                     outputs[2] | {"_images": tiles[1:]}])
    calls = [ToolCall(str(i), SPEC.name, {}) for i in range(3)]
    router = Router(reply(calls=calls), reply("D02"))
    recorder = AgentTraceRecorder(None)
    record = AsyncMock(wraps=recorder.record)
    monkeypatch.setattr(recorder, "record", record)
    draft = await AgentRunner(router, registry(handler), recorder).run_turn(ctx())
    assert not draft.fallback and draft.cited_fhir_refs == [FHIR]
    messages = router.requests[1].messages
    assert [m.role for m in messages] == ["system", "user", "assistant", "tool", "tool", "tool", "user"]
    for msg, call, output in zip(messages[3:6], calls, outputs, strict=True):
        assert not msg.images and (msg.name, msg.tool_call_id) == (call.name, call.id)
        assert msg.content == canonicalize(output).decode()
    caption = messages[-1]
    assert caption.images == tiles
    assert caption.content.index("C01") < caption.content.index("D02")
    assert all(str(n) in caption.content for n in (8, 31))
    assert all(tile.data_b64 not in caption.content for tile in tiles)
    assert [call.kwargs["result"] for call in record.await_args_list] == outputs
    assert [r.tool_result_sha256 for r in await recorder.list_for_thread(ctx().thread_id)] == [
        compute_tool_result_sha256(output) for output in outputs]


async def test_invalid_images_do_not_expose_pixels_or_create_a_user_message():
    router = Router(reply(calls=[ToolCall("invalid", SPEC.name, {})]), reply("done"))
    recorder = AgentTraceRecorder(None)
    handler = AsyncMock(return_value={"_images": [{"data_b64": "dGlsZQ=="}]})
    await AgentRunner(router, registry(handler), recorder).run_turn(ctx())
    msg = router.requests[1].messages[-1]
    assert msg.role == "tool" and json.loads(msg.content) == {"error": "INVALID_TOOL_IMAGES"}
    row, = await recorder.list_for_thread(ctx().thread_id)
    assert row.status == "ERROR" and row.tool_result_sha256 == sha256_jcs({"error": "INVALID_TOOL_IMAGES"})


@pytest.mark.parametrize("reset_actor", ["human", "system"])
def test_autonomous_hops_follow_parents_until_a_reset(reset_actor):
    def message(id_, parent, actor="agent"):
        return {"message_id": id_, "in_reply_to": parent, "sender": {"actor_type": actor}}

    messages = [message("a0", "previous", reset_actor), message("previous", None)]
    messages.extend(message(f"a{i}", f"a{i-1}") for i in range(7, 0, -1))
    messages.append(message("sibling", "a2"))
    assert count_autonomous_hops(messages, None) == count_autonomous_hops(messages, "a0") == 0
    assert count_autonomous_hops(messages, "sibling") == 3
    assert count_autonomous_hops(messages, "a6") == MAX_AUTONOMOUS_A2A_HOPS == 6
    assert count_autonomous_hops(messages, "a7") == 7


@pytest.mark.parametrize("parent", ["missing", "self"])
def test_incomplete_or_cyclic_ancestry_is_not_a_reset(parent):
    with pytest.raises(ValueError, match="missing reply ancestor|cyclic reply ancestry"):
        count_autonomous_hops([{"message_id": "self", "sender": {"actor_type": "agent"}, "in_reply_to": parent}], "self")


async def test_inflight_duplicate_and_timeout():
    entered = asyncio.Event()

    async def slow(_):
        entered.set()
        await asyncio.sleep(2)

    router = Router()
    router.complete = slow
    runner = AgentRunner(router, registry(), AgentTraceRecorder(None))
    runner.per_call_timeout_s = .05
    pending = asyncio.create_task(runner.run_turn(ctx()))
    await entered.wait()
    assert (await runner.run_turn(ctx())).fallback_reason == "DUPLICATE_TRIGGER"
    assert (await pending).fallback_reason == "TIMEOUT"


async def test_denied_peer_scope_and_turn_exhaustion():
    router = Router(reply(calls=[ToolCall("a", SPEC.name, {}), ToolCall("b", SPEC.name, {}),
                                 ToolCall("c", "elsewhere", {})]), reply("done"))
    recorder, handler = AgentTraceRecorder(None), AsyncMock(return_value=RESULT)
    runner = AgentRunner(router, registry(handler, peer=True), recorder)
    await runner.run_turn(ctx())
    rows = await recorder.list_for_thread(ctx().thread_id)
    assert [row.status for row in rows] == ["OK", "DENIED", "DENIED"]
    for row, msg in zip(rows[1:], router.requests[-1].messages[-2:]):
        assert row.tool_result_sha256 == sha256_jcs({"error": "TOOL_NOT_PERMITTED"})
        assert json.loads(msg.content) == {"error": "TOOL_NOT_PERMITTED"}
    assert handler.await_count == 1
    router = Router(reply(calls=[ToolCall("x", SPEC.name, {})]))
    draft = await AgentRunner(router, registry(), recorder).run_turn(ctx(trigger_id=str(uuid4())))
    assert draft.fallback_reason == "TURN_LIMIT" and len(router.requests) == len(draft.trace_hashes) == 3


async def test_chaos_and_end_to_end_timeout(monkeypatch):
    router, recorder = Router(reply("done")), AgentTraceRecorder(None)
    runner = AgentRunner(router, registry(), recorder)
    monkeypatch.setenv("LLM_CHAOS_OFFLINE", "1")
    draft = await runner.run_turn(ctx())
    assert draft.fallback_reason == "LLM_CHAOS_OFFLINE" and draft.body["text"] == DETERMINISTIC_FALLBACK
    assert not router.requests
    monkeypatch.delenv("LLM_CHAOS_OFFLINE")

    async def flip(req):
        await recorder.set_chaos_offline(True)
        return reply("live response")

    router.complete = flip
    draft = await runner.run_turn(ctx(trigger_id=str(uuid4())))
    assert draft.fallback_reason == "LLM_CHAOS_OFFLINE" and draft.body["text"] == DETERMINISTIC_FALLBACK
    await recorder.set_chaos_offline(False)
    slow = Router(reply(calls=[ToolCall("x", SPEC.name, {})]))
    runner = AgentRunner(slow, registry(lambda _: asyncio.sleep(2)), recorder)
    draft = await runner.run_turn(ctx(deadline_monotonic=time.monotonic() + .04))
    assert draft.fallback_reason == "TIMEOUT" and len(slow.requests) == 1


@pytest.mark.parametrize("use_peer", [True, False])
async def test_gate_signs_real_executor_receipts_and_schema(use_peer):
    recorder = AgentTraceRecorder(None)
    router = Router(reply(calls=[ToolCall("opaque", SPEC.name, {})]), reply("Synthetic chart result."))
    draft = await AgentRunner(router, registry(), recorder).run_turn(ctx())
    if use_peer:
        draft.peer_answer_envelope = deepcopy(PEER)
    g = gate(recorder, imaging_verifier=None if use_peer else lambda ref: ref == IMAGE)
    result = await sign(g, draft)
    assert result.unlocked
    envelope = result.signed_envelope
    validator().validate(envelope)
    assert verify_envelope(envelope, VECTORS[1]["public_jwk"])
    assert not {"draft_provenance", "provenance"} & envelope.keys()
    assert envelope["body"]["context_items"] == [{"fhir_refs": [FHIR], "imaging_refs": [IMAGE]}]
    rows = await recorder.list_for_thread(ctx().thread_id)
    assert [r.trace_id for r in rows] == result.trace_ids
    assert rows[-1].tool_name == "grounding_gate" and rows[-1].status == "UNLOCKED"
    assert all(r.message_id == envelope["message_id"] and r.kid == g.kid for r in rows)
    assert envelope["idempotency_key"] == derive_trace_idempotency_key([r.tool_result_sha256 for r in rows], TRIGGER)


def test_prose_cleanup_preserves_real_fhir_ids_and_versions():
    assert sanitize_agent_prose("Patient/Proxy \u2014 see Patient/syn-patient-casea and Appointment/slot.") == (
        "patient or proxy, see Patient/syn-patient-casea and appointment slot.")
    assert sanitize_agent_prose("Task/reminder-1/_history/2") == "Task/reminder-1/_history/2"


@pytest.mark.parametrize(("kind", "field", "extra"), [
    ("answer", "text", {"answered_by": "agent_proposed"}),
    ("proposal", "summary", {"proposal_type": "followup", "details": {}}),
    ("status", "note", {"code": "reminder"}),
])
async def test_gate_refetches_real_ref_and_signs_only_cleaned_prose(kind, field, extra):
    ref = "Patient/syn-patient-casea"
    text = f"Contact Patient/Proxy \u2014 see {ref}."
    reader = AsyncMock(return_value={"resourceType": "Patient", "id": "syn-patient-casea"})
    draft = turn_draft(message_type=kind, body={field: text, **extra}, cited_fhir_refs=[], cited_imaging_refs=[])
    result = await sign(gate(AgentTraceRecorder(None), fhir_verifier=reader), draft)
    reader.assert_awaited_once_with(ref)
    assert draft.body[field] == text
    assert result.unlocked and verify_envelope(result.signed_envelope, VECTORS[1]["public_jwk"])
    assert result.signed_envelope["body"][field] == f"Contact patient or proxy, see {ref}."


async def test_gate_cleans_narratives_but_preserves_declared_alphabetic_ids():
    draft = turn_draft(cited_fhir_refs=["Patient/Proxy"], cited_imaging_refs=[], body={
        "answered_by": "agent_proposed", "text": "Encounter/ED for Procedure/MRI. See Patient/Proxy.",
        "context_items": [{"text": "Location/bay. See Task/reminder.", "fhir_refs": ["Task/reminder"]}],
    })
    def resource(ref):
        kind, identifier = ref.split("/")
        return {"resourceType": kind, "id": identifier}

    reader = AsyncMock(side_effect=resource)
    result = await sign(gate(AgentTraceRecorder(None), fhir_verifier=reader), draft)
    assert result.unlocked and verify_envelope(result.signed_envelope, VECTORS[1]["public_jwk"])
    body = result.signed_envelope["body"]
    assert body["text"] == "Encounter ED for Procedure MRI. See Patient/Proxy."
    assert body["context_items"][0] == {"text": "Location bay. See Task/reminder.", "fhir_refs": ["Task/reminder"]}
    assert [call.args[0] for call in reader.await_args_list] == ["Task/reminder", "Patient/Proxy"]


@pytest.mark.parametrize("ref", ["Observation/999", "Patient/syn-patient-caseb", "ServiceRequest/1350/_history/1"])
async def test_gate_refuses_unverified_id_in_context_prose(ref):
    draft = turn_draft()
    draft.body["context_items"] = [{"text": f"Procedure/MRI per {ref}.", "fhir_refs": []}]
    reader = AsyncMock(side_effect=lambda r: {"resourceType": "Observation", "id": "syn-1"} if r == FHIR else None)
    result = await sign(gate(AgentTraceRecorder(None), fhir_verifier=reader), draft)
    assert not result.unlocked and result.signed_envelope is None
    reader.assert_any_await(ref)


@pytest.mark.parametrize("failure", [
    "missing", "wrong_id", "entered-in-error", "imaging", "forged_peer", "untrusted_kid",
    "wrong_thread", "wrong_trigger", "wrong_frame", "body_only", "trace_spoof", "no_evidence",
    "human_approval", "patient_audience", "schema", "unknown_guideline", "verifier_down",
])
async def test_gate_physically_refuses(failure):
    recorder = AgentTraceRecorder(None)
    draft, options = turn_draft(), {}
    if failure in ("missing", "wrong_id", "entered-in-error"):
        options["fhir_verifier"] = lambda ref: None if failure == "missing" else {
            "resourceType": "Observation", "id": "wrong" if failure == "wrong_id" else "syn-1", "status": failure}
    elif failure == "imaging":
        options["imaging_verifier"] = lambda ref: False
    elif failure in ("forged_peer", "untrusted_kid", "wrong_thread", "wrong_trigger", "wrong_frame"):
        draft.peer_answer_envelope = deepcopy(PEER)
        options["imaging_verifier"] = None
        if failure == "forged_peer":
            draft.peer_answer_envelope["body"]["text"] = "changed"
        if failure == "untrusted_kid":
            options["peer_answer_verifier"] = lambda envelope: VECTORS[0]["public_jwk"]
        if failure == "wrong_thread":
            draft.peer_answer_envelope["thread_id"] = str(uuid4())
        if failure == "wrong_trigger":
            draft.trigger_id = str(uuid4())
        if failure == "wrong_frame":
            draft.cited_imaging_refs = [IMAGE | {"frame": 99}]
    elif failure == "body_only":
        draft.body["context_items"] = [{"fhir_refs": ["Observation/forged"]}]
    elif failure == "trace_spoof":
        draft.trace_hashes = ["a" * 64]
    elif failure == "no_evidence":
        draft.cited_fhir_refs = draft.cited_imaging_refs = []
    elif failure == "human_approval":
        draft.message_type = "approval"
    elif failure == "patient_audience":
        draft.visibility = {"scope": "all_participants"}
    elif failure == "schema":
        draft.body["unrecognized"] = True
    elif failure == "unknown_guideline":
        draft.cited_guideline_refs = ["invented"]
    else:
        options["fhir_verifier"] = AsyncMock(side_effect=ConnectionError)
    result = await sign(gate(recorder, **options), draft)
    assert not result.unlocked and result.signed_envelope is None and result.fallback_text == "not found"
    rows = await recorder.list_for_thread(ctx().thread_id)
    assert [(r.tool_name, r.status, r.message_id) for r in rows] == [("grounding_gate", "REFUSED", None)]


async def test_gate_rechecks_chaos_after_refetch():
    recorder = AgentTraceRecorder(None)

    async def flip(ref):
        await recorder.set_chaos_offline(True)
        return True

    result = await sign(gate(recorder, imaging_verifier=flip), turn_draft())
    assert result.signed_envelope is None and result.fallback_text == DETERMINISTIC_FALLBACK
    assert [r.status for r in await recorder.list_for_thread(ctx().thread_id)] == ["REFUSED"]


def test_medication_and_laterality_guards():
    med = {"resourceType": "MedicationRequest", "id": "x", "status": "active",
           "medicationCodeableConcept": {"coding": [
               {"system": "http://www.nlm.nih.gov/research/umls/rxnorm", "code": "854228"}]}}
    def check(res, **checks):
        verify_resource("MedicationRequest/x", {"resource": res, "checks": checks})
    check(med, active_anticoagulant=True)
    check(med | {"status": "stopped"}, status="stopped")
    with pytest.raises(ValueError):
        check(med | {"status": "stopped"}, active_anticoagulant=True)
    med["medicationCodeableConcept"]["coding"][0]["code"] = "69528"
    with pytest.raises(ValueError):
        check(med, active_anticoagulant=True)
    with pytest.raises(ValueError):
        check(med | {"laterality": "left"}, laterality="right")


async def test_thread_stream_and_attachment_integrity():
    rec = AgentTraceRecorder(None)
    stream = rec.subscribe("one")
    task = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    async def write(thread):
        return await rec.record(thread_id=thread, in_reply_to="trigger", role="radiologist", runtime="native",
                                model="synthetic", tool_name="chart", result={"value": 1})
    await write("two")
    first = await write("one")
    delivered = await asyncio.wait_for(task, 1)
    assert delivered == first
    await rec.attach_message_id([first.trace_id], "message", "kid")
    assert (await anext(stream)).message_id == "message"
    await stream.aclose()
    with pytest.raises(ValueError):
        await rec.attach_message_id([first.trace_id], "other", "kid")


async def test_last_moment_chaos_rolls_back_unlock_and_trace_bindings():
    recorder = AgentTraceRecorder(None)
    router = Router(reply(calls=[ToolCall("opaque", SPEC.name, {})]), reply("Synthetic result."))
    draft = await AgentRunner(router, registry(), recorder).run_turn(ctx())
    decisions = iter([False, False, True])
    refused = await sign(gate(recorder, chaos_check=lambda: next(decisions)), draft)
    assert not refused.unlocked and refused.signed_envelope is None
    rows = await recorder.list_for_thread(ctx().thread_id)
    assert [r.status for r in rows] == ["OK", "REFUSED"] and all(r.message_id is None for r in rows)
    assert (await sign(gate(recorder), draft)).unlocked


async def test_concurrent_signatures_only_bind_once():
    recorder = AgentTraceRecorder(None)
    signer = gate(recorder)
    results = await asyncio.gather(sign(signer, turn_draft()), sign(signer, turn_draft()))
    assert sum(r.unlocked for r in results) == 1
    rows = await recorder.list_for_thread(ctx().thread_id)
    assert sorted(r.status for r in rows) == ["REFUSED", "UNLOCKED"]


async def test_narrative_reference_and_version_must_match():
    recorder = AgentTraceRecorder(None)
    draft = turn_draft()
    draft.body["text"] = "See clip 2.25.10001001, frame 7."
    assert not (await sign(gate(recorder), draft)).unlocked
    draft.body["text"] = "See clip 2.25.10001001, frame 1."
    assert (await sign(gate(recorder), draft)).unlocked
    with pytest.raises(ValueError, match="version mismatch"):
        verify_resource("Observation/syn-1/_history/10", {"resourceType": "Observation", "id": "syn-1",
                                                         "meta": {"versionId": "11"}})


async def test_relay_verified_text_only_peer_requires_bound_clip_receipt():
    recorder = AgentTraceRecorder(None)
    peer = deepcopy(VECTORS[2]["unsigned_envelope"])
    del peer["body"]["context_items"]
    booking = dict(thread_id=peer["thread_id"], in_reply_to=TRIGGER, role="radiologist",
                   runtime="native", model="synthetic", tool_name="read_clip", result={"imaging_refs": [IMAGE]})
    row = await recorder.record(**booking, cited_refs=[IMAGE])
    peer["idempotency_key"] = derive_trace_idempotency_key([row.tool_result_sha256], TRIGGER)
    kid = VECTORS[2]["public_jwk"]["kid"]
    peer = sign_envelope(peer, private_handle(VECTORS[2]["private_jwk"], kid), kid)
    draft = turn_draft(peer_answer_envelope=peer)
    check = gate(recorder, imaging_verifier=None)
    assert not (await sign(check, draft)).unlocked
    await recorder.attach_message_id([row.trace_id], peer["message_id"], kid)
    assert (await sign(check, draft)).unlocked
