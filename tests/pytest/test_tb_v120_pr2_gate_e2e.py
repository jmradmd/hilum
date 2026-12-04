"""End-to-end PR-2 ClinicalGroundingGate -> Relay -> /v1/audit/verify parity test."""

import secrets
from unittest.mock import AsyncMock

from hilum.agents.runner import ClinicalGroundingGate
from hilum.agents.traces import AgentTraceRecorder
from hilum.llm import UnsignedTurnDraft
from hilum.relay import crypto, db
from hilum.relay.jcs import subject_hash
from hilum.relay.tests.conftest import client, database, postgres  # noqa: F401
from hilum.relay.tests.test_relay_core import AGENT, action, ok, register, sessions, tid  # noqa: F401


async def test_grounding_gate_commits_auditable_traces_before_post_and_retry(
    client, database, tid, sessions, monkeypatch,
):
    trigger = ok(action(client, tid, sessions["ordering"], type="question", body={"text": "Review study?"}), 202)[
        "message_id"
    ]
    key, kid = register(client, AGENT)
    monkeypatch.delenv("LLM_CHAOS_OFFLINE", raising=False)
    ref = "Observation/syn-1"
    recorder = AgentTraceRecorder(database[0])
    receipt = await recorder.record(
        thread_id=tid, in_reply_to=trigger, role=AGENT["role"], runtime="native",
        model="synthetic", tool_name="read_chart", result={"fhir_refs": [ref]}, cited_refs=[ref],
    )
    draft = UnsignedTurnDraft(
        message_type="answer",
        body={"answered_by": "agent_proposed", "text": "Synthetic review completed."},
        visibility={"scope": "clinical_only"},
        cited_fhir_refs=[ref],
        cited_imaging_refs=[],
        cited_guideline_refs=[],
        peer_answer_envelope=None,
        trace_hashes=[receipt.tool_result_sha256],
        trace_ids=[receipt.trace_id],
        trigger_id=trigger,
        model="synthetic",
        provider="synthetic",
        runtime="native",
    )
    fetch = AsyncMock(return_value={"resourceType": "Observation", "id": "syn-1", "status": "final"})
    gate = ClinicalGroundingGate(
        {**crypto.public_jwk(key, kid), "d": crypto.b64(key.private_bytes_raw())},
        kid, fhir_verifier=fetch, trace_recorder=recorder,
    )
    decision = await gate.verify_and_sign(
        draft, thread_id=tid, sender=AGENT, sequence=1, nonce=secrets.token_urlsafe(16),
        authn={
            "issuer": "synthetic",
            "auth_time": db.iso(db.now()),
            "method": "dev_jwt",
            "subject_sha256": subject_hash(AGENT),
        },
    )
    fetch.assert_awaited_once_with(ref)
    assert decision.unlocked is True
    envelope = decision.signed_envelope
    rows = await recorder.list_for_thread(tid)
    assert {row.trace_id for row in rows} == set(decision.trace_ids)
    assert {(row.tool_name, row.status) for row in rows} == {("read_chart", "OK"), ("grounding_gate", "UNLOCKED")}
    assert all((row.message_id, row.in_reply_to, row.kid) == (envelope["message_id"], trigger, kid) for row in rows)

    path = f"/v1/threads/{tid}/messages"
    accepted = ok(client.post(path, json=envelope), 202)
    assert accepted["message_id"] == envelope["message_id"] and accepted["duplicate"] is False
    verified = ok(client.get("/v1/audit/verify", params={"thread_id": tid}))
    assert verified["ok"] is True and verified["reason"] is None
    assert ok(client.post(path, json=envelope), 202) == {**accepted, "duplicate": True}
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid})) == verified
