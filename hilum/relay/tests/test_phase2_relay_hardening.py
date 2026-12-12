"""Phase-2 Stage-3 red-to-green hardening tests for hilum/relay (R1-R7)."""

from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.websockets import WebSocketDisconnect

from hilum.relay import audit, crypto, db
from hilum.relay.app import app
from hilum.relay.jcs import subject_hash
from hilum.relay.tests.test_relay_core import (
    AGENT,
    DOCTOR,
    PATIENT,
    RAD,
    action,
    create,
    error,
    login,
    ok,
    register,
    sessions,  # noqa: F401
    signed,
    tid,  # noqa: F401
    ws_auth,
)


ORDERING = DOCTOR
NAV_AGENT = {"participant_id": "navigator-agent", "role": "care_navigator", "actor_type": "agent"}
PROV_AGENT = {"participant_id": "provider-agent", "role": "ordering_provider", "actor_type": "agent"}


def _record_agent_trace(tid_val, msg_id, trigger_id, role, kid, tool_name="coord_tool"):
    digest = subject_hash({"tool": tool_name, "tid": str(tid_val), "msg": str(msg_id), "trigger": str(trigger_id)})
    gate_digest = subject_hash({"gate": "UNLOCKED", "tid": str(tid_val), "msg": str(msg_id), "trigger": str(trigger_id)})
    with db.connect() as c:
        for idx, (name, status, sha) in enumerate(
            [(tool_name, "OK", digest), ("grounding_gate", "UNLOCKED", gate_digest)]
        ):
            c.execute(
                """INSERT INTO agent_traces
                   (trace_id, thread_id, message_id, in_reply_to, role, kid, runtime, model,
                    tool_name, tool_result_sha256, duration_ms, cited_refs, status, created_at)
                   VALUES (%s,%s,%s,%s,%s,%s,'native','gpt-6.2-sol',%s,%s,12,'[]'::jsonb,%s,%s)""",
                (
                    f"tr-{idx}-{uuid4().hex[:8]}",
                    tid_val,
                    msg_id,
                    trigger_id,
                    role,
                    kid,
                    name,
                    sha,
                    status,
                    datetime(2026, 12, 1, 0, 0, idx, tzinfo=timezone.utc),
                ),
            )
    tr_hash = subject_hash([digest, gate_digest])[:32]
    return f"tr:{tr_hash}:{str(trigger_id)[:16]}"


def _signed_bound_agent_envelope(tid_val, sender, key_pair, *, kind, body, trigger_id, sequence=1):
    priv, kid = key_pair
    msg_id = str(uuid4())
    idem = _record_agent_trace(tid_val, msg_id, trigger_id, sender["role"], kid)
    return signed(
        tid_val,
        sender,
        (priv, kid),
        type=kind,
        body=body,
        sequence=sequence,
        message_id=msg_id,
        in_reply_to=trigger_id,
        idempotency_key=idem,
    )


def test_r1_cat3_order_signed_holds_actioned_until_navigator_commits(client, sessions):
    nav_keys = register(client, NAV_AGENT)
    thread = ok(
        client.post(
            "/v1/threads",
            headers=sessions["reader"],
            json={
                "accession": "SYN-ACC-C001",
                "scenario_id": "followup.incidental",
                "patient_ref": "Patient/syn-patient-casec",
                "category": 3,
                "participants": [RAD, ORDERING, AGENT, NAV_AGENT],
            },
        ),
        201,
    )
    tid_val = thread["thread_id"]
    finding = ok(
        action(
            client,
            tid_val,
            sessions["reader"],
            type="finding",
            body={"category": 3, "summary": "Incidental adrenal nodule", "accession": "SYN-ACC-C001"},
        ),
        202,
    )
    ack = ok(action(client, tid_val, sessions["ordering"], "acknowledge"), 202)
    assert ack["thread_state"] == "ACKNOWLEDGED"

    # R1: order_signed transitions to ACTIONED (stops timers) and waits for navigator-agent.
    signed_order = ok(
        action(client, tid_val, sessions["ordering"], type="status", body={"code": "order_signed"}),
        202,
    )
    assert signed_order["thread_state"] == "ACTIONED"
    with db.connect() as c:
        assert not c.execute(
            "SELECT 1 FROM escalation_timers WHERE thread_id=%s AND status='ACTIVE'", (tid_val,)
        ).fetchone()

    # navigator-agent can now commit its signed scheduling_readiness card and close the Cat 3 thread.
    readiness = _signed_bound_agent_envelope(
        tid_val,
        NAV_AGENT,
        nav_keys,
        kind="proposal",
        body={
            "proposal_type": "scheduling_readiness",
            "summary": "Synthetic pre-offer prepared for staff review.",
            "details": {"prompt_kind": "scheduler_slot_preauth", "policy_preset": "ACR"},
        },
        trigger_id=finding["message_id"],
    )
    nav_receipt = ok(client.post(f"/v1/threads/{tid_val}/messages", json=readiness), 202)
    assert nav_receipt["thread_state"] == "CLOSED"
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid_val}))["ok"] is True

    # Negative control: Cat 3 thread WITHOUT care_navigator agent still closes immediately on order_signed.
    plain_tid = create(client, sessions, category=3)
    ok(
        action(
            client,
            plain_tid,
            sessions["reader"],
            type="finding",
            body={"category": 3, "summary": "Incidental finding", "accession": "SYN-ACC-A001"},
        ),
        202,
    )
    ok(action(client, plain_tid, sessions["ordering"], "acknowledge"), 202)
    plain_order = ok(
        action(client, plain_tid, sessions["ordering"], type="status", body={"code": "order_signed"}),
        202,
    )
    assert plain_order["thread_state"] == "CLOSED"


def test_r2_time_warp_dedupe_and_closed_thread_guard(client, sessions, tid, monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "demo")
    doctor = sessions["ordering"]

    first = ok(client.post("/v1/demo/time-warp", headers=doctor, json={"thread_id": tid, "milestone": "+10m"}))
    assert "duplicate" not in first
    dup = ok(client.post("/v1/demo/time-warp", headers=doctor, json={"thread_id": tid, "milestone": "+10m"}))
    assert dup["duplicate"] is True
    assert dup["reminder_message_id"] == first["reminder_message_id"]
    assert len(dup["milestones"]) == 1

    # Distinct outcome hints on +3h must still emit distinct reminders, while identical repeats dedupe.
    cb1 = ok(
        client.post(
            "/v1/demo/time-warp",
            headers=doctor,
            json={"thread_id": tid, "milestone": "+3h", "outcome_hint": "callback_window"},
        )
    )
    cb2 = ok(
        client.post(
            "/v1/demo/time-warp",
            headers=doctor,
            json={"thread_id": tid, "milestone": "+3h", "outcome_hint": "callback_window"},
        )
    )
    avail = ok(
        client.post(
            "/v1/demo/time-warp",
            headers=doctor,
            json={"thread_id": tid, "milestone": "+3h", "outcome_hint": "available_now"},
        )
    )
    assert cb2["duplicate"] is True and cb2["reminder_message_id"] == cb1["reminder_message_id"]
    assert "duplicate" not in avail and avail["reminder_message_id"] != cb1["reminder_message_id"]
    msgs = ok(client.get(f"/v1/threads/{tid}/messages", headers=doctor))["messages"]
    assert len(msgs) == 3

    # Closed thread rejects new time-warp reminders with 409 THREAD_CLOSED.
    ok(action(client, tid, doctor, "acknowledge"), 202)
    ok(action(client, tid, doctor, type="close", body={"reason": "policy_closes_on_ack"}), 202)
    error(
        client.post("/v1/demo/time-warp", headers=doctor, json={"thread_id": tid, "milestone": "+6h"}),
        409,
        "THREAD_CLOSED",
    )


def test_r3_snooze_auto_cancels_on_referrer_ack_answer_and_agent_response(client, sessions, monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "demo")
    doctor = sessions["ordering"]

    # Case A: human acknowledgment cancels pending +5m_snooze and blocks re-arming.
    tid_a = create(client, sessions, category=2)
    ok(client.post("/v1/demo/time-warp", headers=doctor, json={"thread_id": tid_a, "milestone": "+5m_snooze"}))
    assert len(ok(client.get(f"/v1/demo/time-warp/{tid_a}", headers=doctor))["milestones"]) == 1
    ok(action(client, tid_a, doctor, "acknowledge"), 202)
    assert ok(client.get(f"/v1/demo/time-warp/{tid_a}", headers=doctor))["milestones"] == []
    with db.connect() as c:
        row = c.execute(
            "SELECT cancelled_at, cancelled_by_message_id FROM demo_milestones WHERE thread_id=%s",
            (tid_a,),
        ).fetchone()
        assert row["cancelled_at"] is not None and row["cancelled_by_message_id"] is not None
        audit_row = c.execute(
            "SELECT 1 FROM relay_audit WHERE thread_id=%s AND event_type='timer_superseded' "
            "AND details->>'note'='demo_snooze_cancelled:+5m_snooze'",
            (tid_a,),
        ).fetchone()
        assert audit_row is not None
    error(
        client.post("/v1/demo/time-warp", headers=doctor, json={"thread_id": tid_a, "milestone": "+5m_snooze"}),
        409,
        "SNOOZE_CANCELLED",
    )
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid_a}))["ok"] is True

    # Case B: human ordering clinician answer cancels pending +5m_snooze.
    tid_b = create(client, sessions, category=2)
    ok(client.post("/v1/demo/time-warp", headers=doctor, json={"thread_id": tid_b, "milestone": "+5m_snooze"}))
    ok(action(client, tid_b, doctor, type="answer", body={"text": "Reviewing now, call me at 555-0198."}), 202)
    assert ok(client.get(f"/v1/demo/time-warp/{tid_b}", headers=doctor))["milestones"] == []
    error(
        client.post("/v1/demo/time-warp", headers=doctor, json={"thread_id": tid_b, "milestone": "+5m_snooze"}),
        409,
        "SNOOZE_CANCELLED",
    )

    # Case C: provider-agent referrer_response proposal cancels pending +5m_snooze.
    prov_keys = register(client, PROV_AGENT)
    tid_c = ok(
        client.post(
            "/v1/threads",
            headers=sessions["reader"],
            json={
                "accession": "SYN-ACC-D002",
                "scenario_id": "followup.incidental",
                "patient_ref": "Patient/syn-patient-cased",
                "category": 2,
                "participants": [RAD, ORDERING, AGENT, PROV_AGENT],
            },
        ),
        201,
    )["thread_id"]
    warp = ok(client.post("/v1/demo/time-warp", headers=doctor, json={"thread_id": tid_c, "milestone": "+5m_snooze"}))
    resp = _signed_bound_agent_envelope(
        tid_c,
        PROV_AGENT,
        prov_keys,
        kind="proposal",
        body={
            "proposal_type": "referrer_response",
            "summary": "Clinician is aware and available at 555-0198.",
            "details": {"prompt_kind": "referrer_response", "outcome": "available_now"},
        },
        trigger_id=warp["reminder_message_id"],
    )
    ok(client.post(f"/v1/threads/{tid_c}/messages", json=resp), 202)
    assert ok(client.get(f"/v1/demo/time-warp/{tid_c}", headers=doctor))["milestones"] == []
    error(
        client.post("/v1/demo/time-warp", headers=doctor, json={"thread_id": tid_c, "milestone": "+5m_snooze"}),
        409,
        "SNOOZE_CANCELLED",
    )
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid_c}))["ok"] is True


def test_r4_demo_mode_and_chaos_honor_env_flags(client, monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "demo")
    monkeypatch.setenv("DEMO_MODE", "live")
    monkeypatch.setenv("AGENT_RUNTIME", "native")
    assert ok(client.get("/v1/demo/mode")) == {
        "mode": "live",
        "demo_mode": "live",
        "agent_runtime": "native",
    }
    monkeypatch.setenv("AGENT_RUNTIME", "replay")
    assert ok(client.get("/v1/demo/mode")) == {
        "mode": "replay",
        "demo_mode": "replay",
        "agent_runtime": "replay",
    }
    monkeypatch.setenv("AGENT_RUNTIME", "native")
    monkeypatch.setenv("DEMO_MODE", "replay")
    assert ok(client.get("/v1/demo/mode")) == {
        "mode": "replay",
        "demo_mode": "replay",
        "agent_runtime": "native",
    }

    # LLM_CHAOS_OFFLINE=1 forces /v1/demo/chaos true even when DB flag is false.
    monkeypatch.setenv("LLM_CHAOS_OFFLINE", "0")
    assert ok(client.get("/v1/demo/chaos")) == {"llm_chaos_offline": False}
    monkeypatch.setenv("LLM_CHAOS_OFFLINE", "1")
    assert ok(client.get("/v1/demo/chaos")) == {"llm_chaos_offline": True}


def test_r5_all_relay_pydantic_models_forbid_extra_fields(client, sessions, tid, monkeypatch):
    doctor = sessions["ordering"]
    admin = login(client, {**DOCTOR, "role": "admin"})
    # 1. Login
    assert client.post("/v1/dev/login", json={**DOCTOR, "bogus": 1}).status_code == 422
    # 2. Registration
    assert client.post("/v1/directory/agents", headers=admin, json={"bogus": 1}).status_code == 422
    # 3. ThreadInput (specifically rejects study_instance_uid)
    assert (
        client.post(
            "/v1/threads",
            headers=doctor,
            json={
                "accession": "SYN-ACC-A001",
                "scenario_id": "hero.dvt-pe",
                "patient_ref": "Patient/syn-patient-casea",
                "category": 2,
                "study_instance_uid": "1.2.3.4",
                "participants": [RAD, ORDERING],
            },
        ).status_code
        == 422
    )
    # 4. Action
    assert (
        client.post(
            "/v1/human/actions",
            headers=doctor,
            json={"thread_id": tid, "action": "acknowledge", "rogue": True},
        ).status_code
        == 422
    )
    # 5. Advance (test profile)
    assert (
        client.post("/v1/test/advance-clock", json={"thread_id": tid, "seconds": 0, "rogue": 1}).status_code
        == 422
    )
    # 6-8. Enrollment, Redemption, Consent
    assert (
        client.post(
            "/v1/enrollments",
            headers=doctor,
            json={"thread_id": tid, "party_id": PATIENT["participant_id"], "dob": "1980-01-01", "extra": 1},
        ).status_code
        == 422
    )
    assert (
        client.post("/v1/enrollments/session", json={"token": "x", "dob": "1980-01-01", "extra": 1}).status_code
        == 422
    )
    assert (
        client.put(
            f"/v1/consents/{PATIENT['participant_id']}",
            headers=doctor,
            json={"thread_id": tid, "scope": [], "extra": 1},
        ).status_code
        == 422
    )
    # 9-10. TimeWarp, NearMiss (demo profile)
    monkeypatch.setenv("APP_PROFILE", "demo")
    assert (
        client.post(
            "/v1/demo/time-warp",
            headers=doctor,
            json={"thread_id": tid, "milestone": "+10m", "extra": "nope"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/demo/near-misses",
            headers=doctor,
            json={"kind": "human_override", "actor_role": "radiologist", "summary": "x", "extra": 1},
        ).status_code
        == 422
    )


def test_r6_ws_subscribe_timeout_and_benign_client_frame(client, sessions, tid, monkeypatch):
    monkeypatch.setenv("WS_AUTH_TIMEOUT_SECONDS", "0.05")
    with client.websocket_connect("/v1/ws") as ws:
        ws_auth(ws, sessions["ordering"])
        with pytest.raises(WebSocketDisconnect) as err:
            ws.receive_json()
        assert err.value.code == 4400

    monkeypatch.setenv("WS_AUTH_TIMEOUT_SECONDS", "2.0")
    with client.websocket_connect("/v1/ws") as ws:
        ws_auth(ws, sessions["ordering"])
        ws.send_json({"type": "subscribe", "thread_id": tid, "after": 0})
        # Benign post-subscribe client frame must NOT close the stream.
        ws.send_json({"type": "ping"})
        posted = ok(action(client, tid, sessions["ordering"], type="question", body={"text": "Still open?"}), 202)
        event = ws.receive_json()
        assert event["type"] == "message"
        assert event["envelope"]["message_id"] == posted["message_id"]


def test_r7_audit_verify_bulk_prefetch_b9_negatives_and_query_count(client, sessions, tid, database):
    agent_keys = register(client, AGENT)
    first_msg = ok(action(client, tid, sessions["ordering"], type="question", body={"text": "Initial"}), 202)
    for seq in range(1, 9):
        env = _signed_bound_agent_envelope(
            tid,
            AGENT,
            agent_keys,
            kind="answer",
            body={"answered_by": "agent_proposed", "text": f"Grounded reply {seq}"},
            trigger_id=first_msg["message_id"],
            sequence=seq,
        )
        ok(client.post(f"/v1/threads/{tid}/messages", json=env), 202)

    # Verify O(1) SQL queries inside verify_chain (no N+1 per-message lookups).
    with db.connect() as c:
        queries = []

        class CountingConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql_text, params=None):
                queries.append(sql_text)
                return self._inner.execute(sql_text, params)

        res = audit.verify_chain(CountingConn(c), app.state.signing[1], UUID(tid))
        assert res["ok"] is True
        assert res["length"] >= 10
        assert len(queries) <= 6, f"Expected O(1) bulk queries in verify_chain, saw {len(queries)}"

    # B9 Negative 1: tampered message hash -> MESSAGE_HASH_MISMATCH
    with db.connect() as c:
        target = c.execute(
            "SELECT message_id, message_sha256 FROM thread_messages WHERE thread_id=%s ORDER BY thread_relay_seq LIMIT 1",
            (tid,),
        ).fetchone()
        orig_sha = target["message_sha256"]
        bad_sha = ("0" if orig_sha[0] != "0" else "1") + orig_sha[1:]
        c.execute("UPDATE thread_messages SET message_sha256=%s WHERE message_id=%s", (bad_sha, target["message_id"]))
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid}))["reason"] == "MESSAGE_HASH_MISMATCH"
    with db.connect() as c:
        c.execute("UPDATE thread_messages SET message_sha256=%s WHERE message_id=%s", (orig_sha, target["message_id"]))

    # B9 Negative 2: tampered Ed25519 signature -> BAD_SIGNATURE
    with db.connect() as c:
        orig_jwk = c.execute("SELECT jwk_json FROM agent_directory WHERE kid=%s", (agent_keys[1],)).fetchone()[
            "jwk_json"
        ]
        other_jwk = crypto.public_jwk(Ed25519PrivateKey.generate(), agent_keys[1])
        c.execute("UPDATE agent_directory SET jwk_json=%s WHERE kid=%s", (db.Jsonb(other_jwk), agent_keys[1]))
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid}))["reason"] == "BAD_SIGNATURE"
    with db.connect() as c:
        c.execute("UPDATE agent_directory SET jwk_json=%s WHERE kid=%s", (db.Jsonb(orig_jwk), agent_keys[1]))

    # B9 Negative 3: tampered agent_traces tool_result_sha256 (tr: mismatch) -> TRACE_HASH_MISMATCH
    import psycopg

    with db.connect() as c:
        tr = c.execute(
            "SELECT trace_id, tool_result_sha256 FROM agent_traces WHERE thread_id=%s LIMIT 1",
            (tid,),
        ).fetchone()
        orig_tr_sha = tr["tool_result_sha256"]
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        with db.connect() as c:
            c.execute(
                "UPDATE agent_traces SET tool_result_sha256=%s WHERE trace_id=%s",
                ("f" * 64, tr["trace_id"]),
            )
    with psycopg.connect(database[1]) as c:
        c.execute("SET LOCAL session_replication_role = replica")
        c.execute(
            "UPDATE agent_traces SET tool_result_sha256=%s WHERE trace_id=%s",
            ("f" * 64, tr["trace_id"]),
        )
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid}))["reason"] == "TRACE_HASH_MISMATCH"
    with psycopg.connect(database[1]) as c:
        c.execute("SET LOCAL session_replication_role = replica")
        c.execute(
            "UPDATE agent_traces SET tool_result_sha256=%s WHERE trace_id=%s",
            (orig_tr_sha, tr["trace_id"]),
        )
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid}))["ok"] is True


def test_o1a_agent_traces_append_only_triggers_and_one_time_attach(client, sessions, tid):
    import psycopg

    trace_id = f"tr-o1a-{uuid4().hex[:8]}"
    trigger_id = str(uuid4())
    msg_id = str(uuid4())
    other_msg_id = str(uuid4())
    digest = subject_hash({"step": "tool"})
    with db.connect() as c:
        c.execute(
            """INSERT INTO agent_traces
               (trace_id, thread_id, message_id, in_reply_to, role, kid, runtime, tool_name,
                tool_result_sha256, duration_ms, status)
               VALUES (%s,%s,NULL,%s,'radiologist',NULL,'native','read_chart',%s,5,'OK')""",
            (trace_id, tid, trigger_id, digest),
        )
    # 1. One-time message_id + kid attachment from NULL -> bound succeeds.
    with db.connect() as c:
        assert (
            c.execute(
                "UPDATE agent_traces SET message_id=%s, kid=%s WHERE trace_id=%s AND message_id IS NULL",
                (msg_id, "kid-rad-1", trace_id),
            ).rowcount
            == 1
        )
    # 2. Idempotent re-attach with identical (message_id, kid) succeeds.
    with db.connect() as c:
        assert (
            c.execute(
                "UPDATE agent_traces SET message_id=%s, kid=%s WHERE trace_id=%s",
                (msg_id, "kid-rad-1", trace_id),
            ).rowcount
            == 1
        )
    # 3. Rebinding message_id, changing kid, mutating hash/status, DELETE, and TRUNCATE all fail.
    for sql_stmt, params in [
        ("UPDATE agent_traces SET message_id=%s WHERE trace_id=%s", (other_msg_id, trace_id)),
        ("UPDATE agent_traces SET message_id=NULL WHERE trace_id=%s", (trace_id,)),
        ("UPDATE agent_traces SET kid=%s WHERE trace_id=%s", ("kid-other", trace_id)),
        ("UPDATE agent_traces SET tool_result_sha256=%s WHERE trace_id=%s", ("0" * 64, trace_id)),
        ("UPDATE agent_traces SET status='REFUSED' WHERE trace_id=%s", (trace_id,)),
        ("DELETE FROM agent_traces WHERE trace_id=%s", (trace_id,)),
        ("TRUNCATE agent_traces", None),
    ]:
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            with db.connect() as c:
                c.execute(sql_stmt, params)


@pytest.mark.parametrize("bad_status", ["REFUSED", "DENIED", "LOCKED"])
def test_o1a_engine_submit_rejects_ungrounded_or_mismatched_agent_traces(client, sessions, tid, bad_status):
    agent_keys = register(client, AGENT)
    trigger = ok(action(client, tid, sessions["ordering"], type="question", body={"text": "Review?"}), 202)[
        "message_id"
    ]
    digest = subject_hash({"status": bad_status})

    # 1. Bound grounding_gate row with REFUSED/DENIED/LOCKED is rejected at ingest before storage.
    env_bad_status = signed(
        tid,
        AGENT,
        agent_keys,
        in_reply_to=trigger,
        idempotency_key=f"tr:{subject_hash([digest])[:32]}:{trigger[:16]}",
        sequence=1,
    )
    with db.connect() as c:
        c.execute(
            """INSERT INTO agent_traces
               (trace_id, thread_id, message_id, in_reply_to, role, kid, runtime, tool_name,
                tool_result_sha256, duration_ms, status)
               VALUES (%s,%s,%s,%s,%s,%s,'native','grounding_gate',%s,2,%s)""",
            (f"tr-bad-{uuid4().hex[:8]}", tid, env_bad_status["message_id"], trigger, AGENT["role"], agent_keys[1], digest, bad_status),
        )
    error(client.post(f"/v1/threads/{tid}/messages", json=env_bad_status), 422, "TRACE_HASH_MISMATCH")
    with db.connect() as c:
        assert not c.execute(
            "SELECT 1 FROM thread_messages WHERE message_id=%s", (env_bad_status["message_id"],)
        ).fetchone()

    # 2. Bound UNLOCKED row whose hash does NOT match tr:<hash32>:<trig16> is rejected at ingest.
    env_bad_hash = signed(
        tid,
        AGENT,
        agent_keys,
        in_reply_to=trigger,
        idempotency_key=f"tr:{'a' * 32}:{trigger[:16]}",
        sequence=1,
    )
    with db.connect() as c:
        c.execute(
            """INSERT INTO agent_traces
               (trace_id, thread_id, message_id, in_reply_to, role, kid, runtime, tool_name,
                tool_result_sha256, duration_ms, status)
               VALUES (%s,%s,%s,%s,%s,%s,'native','grounding_gate',%s,2,'UNLOCKED')""",
            (f"tr-hash-{uuid4().hex[:8]}", tid, env_bad_hash["message_id"], trigger, AGENT["role"], agent_keys[1], digest),
        )
    error(client.post(f"/v1/threads/{tid}/messages", json=env_bad_hash), 422, "TRACE_HASH_MISMATCH")

    # 3. Unbound REFUSED row for (thread_id, trigger, role) blocks a forged envelope with a fresh message_id.
    trigger_unbound = ok(action(client, tid, sessions["ordering"], type="question", body={"text": "Review 2?"}), 202)[
        "message_id"
    ]
    with db.connect() as c:
        c.execute(
            """INSERT INTO agent_traces
               (trace_id, thread_id, message_id, in_reply_to, role, kid, runtime, tool_name,
                tool_result_sha256, duration_ms, status)
               VALUES (%s,%s,NULL,%s,%s,%s,'native','grounding_gate',%s,2,%s)""",
            (f"tr-unb-{uuid4().hex[:8]}", tid, trigger_unbound, AGENT["role"], agent_keys[1], digest, bad_status),
        )
    env_forged = signed(
        tid,
        AGENT,
        agent_keys,
        in_reply_to=trigger_unbound,
        idempotency_key=f"tr:{subject_hash([digest])[:32]}:{trigger_unbound[:16]}",
        sequence=1,
    )
    error(client.post(f"/v1/threads/{tid}/messages", json=env_forged), 422, "TRACE_HASH_MISMATCH")


def test_o1a_canonical_role_trace_verification_and_threaded_digest_cache(client, sessions, tid):
    from concurrent.futures import ThreadPoolExecutor

    prov_canonical = {"participant_id": "provider-agent-alias", "actor_type": "agent", "role": "ordering_provider"}
    prov_keys = register(client, prov_canonical)
    prov_alias = {**prov_canonical, "role": "provider"}
    trigger = ok(action(client, tid, sessions["reader"], type="question", body={"text": "Protocol?"}), 202)[
        "message_id"
    ]
    digest = subject_hash({"status": "UNLOCKED", "alias": True})
    env = signed(
        tid,
        prov_alias,
        prov_keys,
        in_reply_to=trigger,
        idempotency_key=f"tr:{subject_hash([digest])[:32]}:{trigger[:16]}",
        sequence=1,
    )
    # Trace recorded under canonical role 'ordering_provider' must verify against deprecated alias 'provider'.
    with db.connect() as c:
        c.execute(
            """INSERT INTO agent_traces
               (trace_id, thread_id, message_id, in_reply_to, role, kid, runtime, tool_name,
                tool_result_sha256, duration_ms, status)
               VALUES (%s,%s,%s,%s,'ordering_provider',%s,'native','grounding_gate',%s,3,'UNLOCKED')""",
            (f"tr-alias-{uuid4().hex[:8]}", tid, env["message_id"], trigger, prov_keys[1], digest),
        )
    ok(client.post(f"/v1/threads/{tid}/messages", json=env), 202)
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid}))["ok"] is True

    # Concurrent _validate_cached calls must remain thread-safe under _VALID_CACHE_LOCK.
    cache_set = set()
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [
            pool.submit(audit._validate_cached, "thread-message", env, f"k-{i % 4}", cache_set)
            for i in range(40)
        ]
        for fut in futs:
            fut.result()
    assert cache_set == {"k-0", "k-1", "k-2", "k-3"}


def test_ws_adaptive_backoff_and_in_process_commit_wakeup(client, sessions, tid, monkeypatch):
    import time
    from hilum.relay import ws as relay_ws

    calls = []
    orig_thread_page = relay_ws.thread_page

    def counted_thread_page(*args, **kwargs):
        calls.append(time.monotonic())
        return orig_thread_page(*args, **kwargs)

    monkeypatch.setattr(relay_ws, "thread_page", counted_thread_page)
    monkeypatch.setenv("WS_MAX_POLL_SECONDS", "0.8")

    with client.websocket_connect("/v1/ws") as sock:
        ws_auth(sock, sessions["ordering"])
        sock.send_json({"type": "subscribe", "thread_id": tid, "after": 0})
        # Let socket sit idle for 1.1s: adaptive backoff (0.1 -> 0.2 -> 0.4 -> 0.8)
        # should issue <= 5 DB polls instead of 11+ at fixed 0.1s.
        time.sleep(1.1)
        idle_polls = len(calls)
        assert idle_polls <= 5, f"Expected adaptive backoff to cut idle DB polls, saw {idle_polls}"

        # Now while backed off near 0.8s, an in-process HTTP commit must wake the socket immediately.
        started = time.monotonic()
        posted = ok(
            action(client, tid, sessions["ordering"], type="question", body={"text": "Wakeup test"}),
            202,
        )
        event = sock.receive_json()
        latency = time.monotonic() - started
        assert event["type"] == "message"
        assert event["envelope"]["message_id"] == posted["message_id"]
        assert latency < 0.25, f"Expected fast in-process commit wakeup, took {latency:.3f}s"


def test_ws_send_timeout_closes_stalled_client(client, sessions, tid, monkeypatch):
    import asyncio
    from hilum.relay import ws as relay_ws

    monkeypatch.setenv("WS_SEND_TIMEOUT_SECONDS", "0.05")
    token = sessions["ordering"]["Authorization"].split()[1]

    class StalledWS:
        def __init__(self, stall_on_auth: bool):
            self.app = app
            self.query_params = {}
            self.stall_on_auth = stall_on_auth
            self.closed_codes = []
            self.sent = []
            self._incoming = [
                {"type": "auth", "token": token},
                {"type": "subscribe", "thread_id": tid, "after": 0},
            ]

        async def accept(self):
            return None

        async def receive_json(self):
            return self._incoming.pop(0)

        async def receive(self):
            await asyncio.sleep(10)
            return {"type": "websocket.disconnect"}

        async def send_json(self, payload):
            if self.stall_on_auth or payload.get("type") != "authenticated":
                await asyncio.sleep(5)
            self.sent.append(payload)

        async def close(self, code=1000):
            self.closed_codes.append(code)

    # 1. Stalled on authenticated frame closes cleanly with 4408.
    stalled_auth = StalledWS(stall_on_auth=True)
    asyncio.run(relay_ws.stream(stalled_auth, False))
    assert stalled_auth.closed_codes == [4408]

    # 2. Stalled on event frame closes cleanly with 4408 and cleans up waiters.
    ok(action(client, tid, sessions["ordering"], type="question", body={"text": "Event to stall"}), 202)
    stalled_event = StalledWS(stall_on_auth=False)
    asyncio.run(relay_ws.stream(stalled_event, False))
    assert stalled_event.closed_codes == [4408]
    assert len(relay_ws._WAITERS) == 0


def test_wait_for_order_activation_uses_single_db_connection(client, database, monkeypatch):
    import threading
    import time
    import psycopg
    from hilum.relay import app as relay_app

    admin = login(client, {**DOCTOR, "role": "admin"})
    key = Ed25519PrivateKey.generate()
    ok(
        client.post(
            "/v1/directory/agents",
            headers=admin,
            json={
                "agent_id": "provider-single-conn",
                "participant_id": "provider-single-conn",
                "role": "ordering_provider",
                "actor_type": "agent",
                "public_jwk": crypto.public_jwk(key, f"prov-sc-{uuid4().hex[:8]}"),
            },
        ),
        201,
    )
    with psycopg.connect(database[0]) as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS provider_order_activations (
                thread_id uuid NOT NULL,
                approval_id uuid NOT NULL,
                target_id text NOT NULL,
                subject_hash text NOT NULL,
                hapi_order_version_ref text NOT NULL,
                PRIMARY KEY (thread_id, approval_id, subject_hash)
            )"""
        )

    tid_val = str(uuid4())
    digest = subject_hash({"order": "single-conn-check"})
    msg_id = str(uuid4())
    expected_ref = "ServiceRequest/single-conn/_history/1"

    def writer():
        time.sleep(0.18)
        with psycopg.connect(database[0]) as c:
            c.execute(
                "INSERT INTO provider_order_activations VALUES (%s,%s,%s,%s,%s)",
                (tid_val, str(uuid4()), "cta_pe", digest, expected_ref),
            )

    connect_count = 0
    orig_connect = db.connect

    def counting_connect():
        nonlocal connect_count
        connect_count += 1
        return orig_connect()

    monkeypatch.setattr(db, "connect", counting_connect)
    t = threading.Thread(target=writer, daemon=True)
    t.start()
    ref = relay_app.wait_for_order_activation(tid_val, "cta_pe", digest, msg_id)
    t.join(timeout=2)
    assert ref == expected_ref
    assert connect_count == 1, f"Expected single DB connection across wait loop, opened {connect_count}"

