"""T5: trace-bound admission, immutable trace membership, and audit parity."""

from concurrent.futures import ThreadPoolExecutor
import secrets
from time import monotonic, sleep
from unittest.mock import AsyncMock
from uuid import uuid4

import psycopg
import pytest

from hilum.agents.runner import ClinicalGroundingGate
from hilum.agents.traces import AgentTraceRecorder
from hilum.llm import UnsignedTurnDraft
from hilum.relay import audit, crypto, db
from hilum.relay.app import app
from hilum.relay.engine import Engine
from hilum.relay.jcs import subject_hash
from hilum.relay.tests.test_relay_core import AGENT, action, error, ok, register, sessions, signed, tid


@pytest.fixture
def agent_turn(client, sessions, tid):
    trigger = ok(action(client, tid, sessions["ordering"], type="question", body={"text": "Review study?"}), 202)
    return trigger["message_id"], register(client, AGENT)


def _insert_trace(conn, envelope, digest, *, message_id, trigger):
    trace_id = str(uuid4())
    conn.execute(
        """INSERT INTO agent_traces
           (trace_id,thread_id,message_id,in_reply_to,role,kid,runtime,
            tool_name,tool_result_sha256,duration_ms,status)
           VALUES (%s,%s,%s,%s,%s,%s,'native','grounding_gate',%s,1,'UNLOCKED')""",
        (
            trace_id, envelope["thread_id"], message_id, trigger, AGENT["role"],
            envelope["signature"]["kid"], digest,
        ),
    )
    return trace_id


def _assert_auditable(client, tid):
    result = ok(client.get("/v1/audit/verify", params={"thread_id": tid}))
    assert result["ok"] is True and result["reason"] is None
    return result


@pytest.mark.parametrize(
    "case",
    [
        "direct", "a2a", "unbound", "null-trace-trigger",
        "missing-envelope-trigger", "wrong-trigger", "wrong-prefix",
    ],
)
def test_invalid_trace_binding_is_rejected_before_storage(client, tid, agent_turn, case):
    trigger, keys = agent_turn
    digest = subject_hash({"status": "UNLOCKED"})
    prefix = "0" * 16 if case == "wrong-prefix" else trigger[:16]
    fields = {} if case == "missing-envelope-trigger" else {"in_reply_to": trigger}
    trace_binding = f"tr:{subject_hash([digest])[:32]}:{prefix}"
    envelope = signed(tid, AGENT, keys, idempotency_key=trace_binding, **fields)
    mid = envelope["message_id"]
    if case not in {"direct", "a2a"}:
        trace_trigger = trigger
        if case == "null-trace-trigger":
            trace_trigger = None
        elif case == "wrong-trigger":
            # Equal prefixes still require a full trigger ID match.
            trace_trigger = trigger[:16] + str(uuid4())[16:]
        with db.connect() as conn:
            _insert_trace(conn, envelope, digest, message_id=None if case == "unbound" else mid, trigger=trace_trigger)

    before = _assert_auditable(client, tid)
    if case == "a2a":
        response = client.post(
            "/v1/a2a",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "message/send",
                "params": {"message": {"parts": [
                    {"mediaType": "application/vnd.hilum.thread-message+json", "data": envelope},
                ]}},
            },
        )
    else:
        response = client.post(f"/v1/threads/{tid}/messages", json=envelope)
    error(response, 422, "TRACE_HASH_MISMATCH")
    with db.connect() as conn:
        assert conn.execute("SELECT 1 FROM thread_messages WHERE message_id=%s", (mid,)).fetchone() is None
    assert _assert_auditable(client, tid) == before


@pytest.mark.parametrize(
    "thread_kind,actor_type,role,message_type,required",
    [
        ("tb_case_appearance", "agent", "tb_bridge", "manifest_update", False),
        ("actionable_finding", "agent", "tb_bridge", "manifest_update", True),
        ("tb_case_appearance", "agent", "radiologist", "manifest_update", True),
        ("tb_case_appearance", "agent", "tb_bridge", "question", True),
        ("actionable_finding", "human", "radiologist", "question", False),
        ("actionable_finding", "system", "relay", "status", False),
    ],
)
def test_only_mirror_manifest_agents_are_exempt(thread_kind, actor_type, role, message_type, required):
    envelope = {"sender": {"actor_type": actor_type, "role": role}, "type": message_type}
    assert audit.requires_agent_traces(thread_kind, envelope) is required


async def test_grounding_gate_commits_auditable_traces_before_post_and_retry(
    client, database, tid, agent_turn, monkeypatch,
):
    trigger, (key, kid) = agent_turn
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
    verified = _assert_auditable(client, tid)
    assert ok(client.post(path, json=envelope), 202) == {**accepted, "duplicate": True}
    assert _assert_auditable(client, tid) == verified


@pytest.mark.parametrize("operation", ["insert", "attach"])
def test_waiting_trace_write_rechecks_acceptance_after_lock(client, tid, agent_turn, operation):
    trigger, keys = agent_turn
    digest = subject_hash({"status": "UNLOCKED"})
    mid = str(uuid4()).upper()
    envelope = signed(
        tid, AGENT, keys, message_id=mid, in_reply_to=trigger,
        idempotency_key=f"tr:{subject_hash([digest])[:32]}:{trigger[:16]}",
    )
    late_digest = subject_hash({"status": "UNLOCKED", "late": True})
    with db.connect() as setup:
        _insert_trace(setup, envelope, digest, message_id=mid, trigger=trigger)
        if operation == "attach":
            unbound = _insert_trace(setup, envelope, late_digest, message_id=None, trigger=trigger)

    def write_trace(conn):
        with conn.transaction():
            conn.execute("SET LOCAL statement_timeout = '5s'")
            if operation == "insert":
                _insert_trace(conn, envelope, late_digest, message_id=mid, trigger=trigger)
            else:
                conn.execute("UPDATE agent_traces SET message_id=%s WHERE trace_id=%s", (mid, unbound))

    with db.connect() as writer, ThreadPoolExecutor(max_workers=1) as pool, db.connect() as admission:
        accepted = Engine(admission, tid, app.state.signing).submit(envelope)
        assert accepted["message_id"] == mid
        pending = pool.submit(write_trace, writer)
        deadline = monotonic() + 3
        while not admission.execute(
            "SELECT %s = ANY(pg_blocking_pids(%s)) AS blocked", (admission.info.backend_pid, writer.info.backend_pid),
        ).fetchone()["blocked"]:
            assert not pending.done(), "Trace write finished before admission committed"
            assert monotonic() < deadline, "Trace write did not wait for admission's lock"
            sleep(0.01)
        admission.commit()
        with pytest.raises(psycopg.errors.RaiseException, match="agent_traces sealed for accepted message"):
            pending.result(timeout=5)
        with pytest.raises(psycopg.errors.RaiseException, match="agent_traces sealed for accepted message"):
            write_trace(writer)
    _assert_auditable(client, tid)


def test_writer_first_trace_commit_blocks_stale_admission_and_rejects_repeatable_read(client, sessions, tid):
    from hilum.relay.errors import RelayError

    keys = register(client, AGENT)
    trigger = ok(action(client, tid, sessions["ordering"], type="question", body={"text": "Review?"}), 202)[
        "message_id"
    ]
    mid = str(uuid4())
    digest = subject_hash({"status": "UNLOCKED", "case": "writer-first"})
    envelope = signed(
        tid,
        AGENT,
        keys,
        sequence=1,
        message_id=mid,
        in_reply_to=trigger,
        idempotency_key=f"tr:{subject_hash([digest])[:32]}:{trigger[:16]}",
    )
    extra_digest = subject_hash({"status": "UNLOCKED", "extra": True})
    with db.connect() as setup:
        _insert_trace(setup, envelope, digest, message_id=mid, trigger=trigger)

    # Non-READ COMMITTED admission must fail closed rather than risking a stale snapshot.
    with db.connect() as rr:
        rr.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        with pytest.raises(RelayError) as exc_info:
            Engine(rr, tid, app.state.signing).submit(envelope)
        assert exc_info.value.status == 422 and exc_info.value.error["code"] == "TRACE_HASH_MISMATCH"
        rr.rollback()

    # Writer-first: a trace writer holds the message_id lock and commits an extra row;
    # waiting READ COMMITTED admission must observe the extra row and reject with 422.
    def submit_waiting(conn):
        with conn.transaction():
            conn.execute("SET LOCAL statement_timeout = '5s'")
            Engine(conn, tid, app.state.signing).submit(envelope)

    with db.connect() as writer, ThreadPoolExecutor(max_workers=1) as pool, db.connect() as admission:
        _insert_trace(writer, envelope, extra_digest, message_id=mid, trigger=trigger)
        pending = pool.submit(submit_waiting, admission)
        deadline = monotonic() + 3
        while not writer.execute(
            "SELECT %s = ANY(pg_blocking_pids(%s)) AS blocked", (writer.info.backend_pid, admission.info.backend_pid),
        ).fetchone()["blocked"]:
            assert not pending.done(), "Admission finished before trace writer committed"
            assert monotonic() < deadline, "Admission did not wait for trace writer's lock"
            sleep(0.01)
        writer.commit()
        with pytest.raises(RelayError) as exc_info:
            pending.result(timeout=5)
        assert exc_info.value.status == 422 and exc_info.value.error["code"] == "TRACE_HASH_MISMATCH"
    _assert_auditable(client, tid)
