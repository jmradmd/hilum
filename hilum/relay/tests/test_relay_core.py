from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4
import secrets

import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from hilum.relay import crypto, db, policy
from hilum.relay.app import app
from hilum.relay.errors import RelayError
from hilum.relay.jcs import subject_hash
from hilum.relay.validator import LIBRARY, MATRIX, ROLES, validate

DOCTOR = {"participant_id": "ordering", "role": "ordering_provider", "actor_type": "human"}
RAD = {"participant_id": "reader", "role": "radiologist", "actor_type": "human"}
NAV = {"participant_id": "navigator", "role": "care_navigator", "actor_type": "human"}
PATIENT = {"participant_id": "patient-1", "role": "patient", "actor_type": "human"}
AGENT = {"participant_id": "reader-agent", "role": "radiologist", "actor_type": "agent"}


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def error(response, status, code):
    assert response.status_code == status, response.text
    obj = response.json()["error"]
    assert obj["code"] == code
    return obj


def login(client, who, **fields):
    token = ok(client.post("/v1/dev/login", json={**who, **fields}))["token"]
    return {"Authorization": "Bearer " + token}


@pytest.fixture
def sessions(client):
    return {
        p["participant_id"]: login(client, p, actor_display="Synthetic Clinician", actor_credential="MD")
        for p in [DOCTOR, RAD, PATIENT, AGENT, NAV]
    }


def create(client, sessions, category=2):
    response = client.post(
        "/v1/threads",
        json={
            "accession": "SYN-ACC-A001",
            "scenario_id": "hero.dvt-pe",
            "patient_ref": "synthetic-A",
            "category": category,
            "participants": [DOCTOR, RAD, PATIENT, AGENT, NAV],
        },
        headers=sessions["ordering"],
    )
    thread = ok(response, 201)
    validate("thread", thread)
    return thread["thread_id"]


@pytest.fixture
def tid(client, sessions):
    return create(client, sessions)


def action(client, tid, token, cmd="post", **fields):
    return client.post("/v1/human/actions", headers=token, json={"thread_id": tid, "action": cmd, **fields})


def register(client, who):
    key = Ed25519PrivateKey.generate()
    kid = str(uuid4())
    admin = login(client, {**DOCTOR, "role": "admin"})
    ok(
        client.post(
            "/v1/directory/agents",
            headers=admin,
            json={
                **who,
                "agent_id": kid,
                "agent_card": {"name": "Synthetic harness"},
                "public_jwk": crypto.public_jwk(key, kid),
            },
        ),
        201,
    )
    return key, kid


def signed(tid, who, keys, sequence=1, **fields):
    stamp = db.iso(db.now())
    obj = {
        "contract_version": "1.1.0",
        "message_id": str(uuid4()),
        "thread_id": tid,
        "type": "question",
        "sender": who,
        "body": {"text": "Synthetic question"},
        "visibility": {"scope": "clinical_only"},
        "sequence": sequence,
        "nonce": secrets.token_urlsafe(16),
        "idempotency_key": str(uuid4()),
        "created_at": stamp,
        "authn": {
            "issuer": "synthetic",
            "auth_time": stamp,
            "method": "dev_jwt",
            "subject_sha256": subject_hash(who),
        },
        **fields,
    }
    return crypto.sign(obj, *keys)


def _signed_trace_bound_question(tid, keys, trigger, sequence=1, **fields):
    message_id = str(uuid4())
    digest = subject_hash({"status": "UNLOCKED", "message_id": message_id})
    with db.connect() as c:
        c.execute(
            """INSERT INTO agent_traces
               (trace_id,thread_id,message_id,in_reply_to,role,kid,runtime,
                tool_name,tool_result_sha256,duration_ms,status)
               VALUES (%s,%s,%s,%s,%s,%s,'native','grounding_gate',%s,2,'UNLOCKED')""",
            (str(uuid4()), tid, message_id, trigger, AGENT["role"], keys[1], digest),
        )
    return signed(
        tid, AGENT, keys, sequence, message_id=message_id, in_reply_to=trigger,
        idempotency_key=f"tr:{subject_hash([digest])[:32]}:{trigger[:16]}", **fields,
    )


def test_signed_pipeline_order(client, sessions, tid, monkeypatch):
    url = f"/v1/threads/{tid}/messages"
    keys = register(client, AGENT)
    clock = db.now()
    monkeypatch.setattr(db, "now", lambda: clock)
    trigger = ok(action(client, tid, sessions["reader"], type="question", body={"text": "Review?"}), 202)[
        "message_id"
    ]
    first = _signed_trace_bound_question(tid, keys, trigger, created_at=db.iso(clock - timedelta(seconds=300)))
    receipt = ok(client.post(url, json=first), 202)
    assert ok(client.post(url, json=first), 202) == {**receipt, "duplicate": True}
    bogus = {**first, "body": {"text": "changed"}}
    error(client.post(url, json=bogus), 401, "BAD_SIGNATURE")
    error(client.post(url, json=crypto.sign(crypto.unsigned(bogus), *keys)), 409, "IDEMPOTENCY_CONFLICT")
    for skew in [-301, 301]:
        msg = signed(tid, AGENT, keys, 2, created_at=db.iso(clock + timedelta(seconds=skew)))
        error(client.post(url, json=msg), 401, "CLOCK_SKEW")
    gap = signed(tid, AGENT, keys, 3, nonce=first["nonce"])
    err = error(client.post(url, json=gap), 409, "REPLAY")
    assert (err["reason"], err["expected_sequence"]) == ("sequence_gap", 2)
    assert (
        error(client.post(url, json=signed(tid, AGENT, keys, 2, nonce=first["nonce"])), 409, "REPLAY")[
            "reason"
        ]
        == "nonce_reused"
    )
    second = _signed_trace_bound_question(tid, keys, trigger, 2, created_at=db.iso(clock + timedelta(seconds=300)))
    third = _signed_trace_bound_question(tid, keys, trigger, 3)
    assert error(client.post(url, json=third), 409, "REPLAY")["reason"] == "sequence_gap"
    rpc = {
        "jsonrpc": "2.0",
        "id": 8,
        "method": "message/send",
        "params": {
            "message": {"parts": [{"mediaType": "application/vnd.hilum.thread-message+json", "data": second}]}
        },
    }
    result = ok(client.post("/v1/a2a", json=rpc))
    assert result["id"] == 8 and result["result"]["message_id"] == second["message_id"]
    ok(client.post(url, json=third), 202)
    assert (
        error(client.post(url, json=signed(tid, AGENT, keys, 2)), 409, "REPLAY")["reason"]
        == "sequence_replay"
    )
    error(client.post(url, json={**third, "contract_version": "1.0.0"}), 422, "SCHEMA_INVALID")
    error(
        client.post(
            url,
            json=signed(
                tid,
                AGENT,
                keys,
                4,
                type="finding",
                body={"category": 2, "summary": "Synthetic", "accession": "SYN-ACC-A001"},
            ),
        ),
        403,
        "NOT_PERMITTED",
    )
    error(
        action(client, tid, sessions["reader-agent"], type="status", body={"code": "reminder"}),
        403,
        "NOT_PERMITTED",
    )
    audit_res = ok(client.get("/v1/audit/verify", params={"thread_id": tid}))
    assert audit_res["ok"] is True and audit_res["reason"] is None


@pytest.mark.parametrize("rule", MATRIX["rules"])
def test_default_deny_matrix(rule):
    # Exercise both visibilities and every principal for every frozen variant.
    for label, role, actor in [
        ("relay", "relay", "system"),
        ("clinical_human", "radiologist", "human"),
        ("clinical_agent", "radiologist", "agent"),
        ("patient_human", "patient", "human"),
        ("patient_agent", "patient", "agent"),
    ]:
        if rule == "status.acknowledged" and label == "clinical_human":
            role = "ordering_provider"
        definition = next(r.copy() for r in ROLES["roles"] if r["role"] == role)
        if label == "patient_agent":
            definition["agent_actor_allowed"] = True
        kind = rule.split(".")[0]
        body = {}
        if kind == "status":
            body = {"code": rule.split(".")[1], "actor_display": "Test Clinician", "actor_credential": "NP"}
        elif rule == "question.patient_directed":
            body = policy.question_body("pe.symptom_check")
        elif rule == "answer.agent_proposed":
            body = {"answered_by": "agent_proposed", "text": "Draft"}
        elif kind == "patient_instruction":
            slots = {
                "nearest_er_name": "Lakeside Memorial Emergency Department",
                "nearest_er_address": "100 Synthetic Medical Plaza, Chicago, IL 60699",
            }
            item = "instr.go_to_ed_now"
            body = {
                "item_id": item,
                "slots": slots,
                "rendered_text": policy.ITEMS[item]["instruction"].format(**slots),
                "discloses_result": False,
            }
        elif kind == "approval":
            body = {"gate_type": "patient_instruction"}
        elif kind == "close":
            body = {"reason": "policy_closes_on_ack"}
        for scope in ("all_participants", "clinical_only"):
            obj = {
                "sender": {"role": role, "actor_type": actor},
                "visibility": {"scope": scope},
                "type": kind,
                "body": body,
            }
            allowed = scope in MATRIX["rules"][rule]["allow"].get(label, [])
            if allowed:
                assert policy.authorize(obj, definition) == label
            else:
                with pytest.raises(RelayError) as exc:
                    policy.authorize(obj, definition)
                assert exc.value.status == 403


@pytest.mark.parametrize("term", LIBRARY["free_text_screen"]["terms"])
def test_screen_normalization(term):
    assert term in policy.screen("No " + term.upper().replace(" ", "-").replace("'", "’") + ".")


def test_library_and_versioned_gates(client, tid, sessions):
    provider = sessions["ordering"]
    q = policy.question_body("pe.symptom_check")
    error(
        action(client, tid, provider, type="question", body={**q, "prompt": "Other"}), 422, "LIBRARY_MISMATCH"
    )
    error(
        action(
            client,
            tid,
            sessions["patient-1"],
            type="answer",
            body={"item_id": "pe.symptom_check", "selected_option_id": "other"},
        ),
        422,
        "LIBRARY_MISMATCH",
    )
    ok(action(client, tid, provider, type="question", body=q), 202)
    body = {
        "order_key": "scan",
        "resource_type": "ServiceRequest",
        "code": "test",
        "system": "urn:synthetic",
        "display": "Synthetic scan",
        "priority": "routine",
        "intent": "proposal",
        "status": "draft",
        "cautions": [],
        "fhir_draft_ref": "ServiceRequest/test/_history/1",
    }
    bind = {"gate_type": "order_draft", "target_id": "scan", "subject_hash": subject_hash(body)}
    ok(action(client, tid, provider, type="order_draft", body=body), 202)
    changed = {**body, "fhir_draft_ref": "ServiceRequest/test/_history/2"}
    ok(action(client, tid, provider, type="order_draft", body=changed), 202)
    error(action(client, tid, provider, "approve", **bind), 409, "SUBJECT_CHANGED")
    ok(action(client, tid, provider, "approve", **{**bind, "subject_hash": subject_hash(changed)}), 202)
    slots = {"location": "Synthetic Clinic", "arrive_by": "noon"}
    item = "instr.go_for_imaging_now"
    instruction = {
        "item_id": item,
        "slots": slots,
        "locale": "en",
        "discloses_result": False,
        "rendered_text": policy.ITEMS[item]["instruction"].format(**slots),
    }
    digest = subject_hash(instruction)
    instruction["subject_hash"] = digest
    error(action(client, tid, provider, type="patient_instruction", body=instruction), 403, "NOT_PERMITTED")
    binding = {"gate_type": "patient_instruction", "target_id": item, "subject_hash": digest}
    ok(action(client, tid, provider, type="approval_request", body={**binding, "summary": "Review"}), 202)
    ok(action(client, tid, provider, "approve", **binding), 202)
    ok(action(client, tid, provider, type="patient_instruction", body=instruction), 202)
    error(
        action(
            client, tid, provider, type="patient_instruction", body={**instruction, "rendered_text": "Other"}
        ),
        422,
        "LIBRARY_MISMATCH",
    )
    error(
        action(
            client, tid, provider, type="patient_instruction", body={**instruction, "discloses_result": True}
        ),
        422,
        "LIBRARY_MISMATCH",
    )


def answer(client, tid, patient, option, **fields):
    return action(
        client,
        tid,
        patient,
        type="answer",
        body={"item_id": "pe.symptom_check", "selected_option_id": option},
        **fields,
    )


@pytest.mark.parametrize("prior_ack", [False, True])
def test_atomic_red_flag_and_receipt(client, sessions, tid, prior_ack):
    doctor, patient = sessions["ordering"], sessions["patient-1"]
    if prior_ack:
        old = ok(action(client, tid, doctor, "acknowledge"), 202)
    first = ok(answer(client, tid, patient, "chest_pain"), 202)
    second = ok(answer(client, tid, patient, "difficulty_breathing"), 202)
    assert second["relay_seq"] == first["relay_seq"] + 2
    with db.connect() as c:
        rows = c.execute(
            """SELECT xmin::text AS xid,thread_relay_seq,type,message_id FROM thread_messages
                 WHERE thread_id=%s AND (type='safety_net' OR message_id=%s) ORDER BY thread_relay_seq""",
            (tid, first["message_id"]),
        ).fetchall()
        assert [r["type"] for r in rows] == ["answer", "safety_net"]
        assert rows[1]["thread_relay_seq"] == rows[0]["thread_relay_seq"] + 1
        logs = c.execute(
            """SELECT xmin::text AS xid,event_type FROM relay_audit
                            WHERE details->>'message_id'=ANY(%s) ORDER BY seq""",
            ([str(r["message_id"]) for r in rows],),
        ).fetchall()
        assert [r["event_type"] for r in logs] == ["message_accepted", "message_emitted"]
        assert len({r["xid"] for r in rows + logs}) == 1
        gates = c.execute(
            "SELECT * FROM open_gates WHERE thread_id=%s AND gate_type='safety_net_ack'", (tid,)
        ).fetchall()
        assert len(gates) == 1 and gates[0]["status"] == "OPEN"
        timers = c.execute(
            "SELECT status,category FROM escalation_timers WHERE thread_id=%s", (tid,)
        ).fetchall()
        assert {t["status"] for t in timers if t["category"] == 2} == {"SUPERSEDED"}
        assert sum(t == {"status": "ACTIVE", "category": 1} for t in timers) == 2
        t = db.thread(c, tid)
        assert t["cat1_gate_open"] and t["circuit_breaker_open"] and t["cat1_ack_id"] is None
        assert t["cat2_ack_id"] == (old["ack_id"] if prior_ack else None)
    ok(
        action(
            client,
            tid,
            sessions["reader"],
            type="status",
            body={"code": "result_communicated", "note": "rad_noted: called"},
        ),
        202,
    )
    for token in [
        sessions["reader"],
        sessions["navigator"],
        login(client, DOCTOR, actor_display="Person", actor_credential="RN"),
    ]:
        error(action(client, tid, token, "acknowledge"), 403, "NOT_PERMITTED")
    with db.connect() as c:
        assert db.thread(c, tid)["cat1_gate_open"]
    ack = ok(action(client, tid, doctor, "acknowledge"), 202)
    assert ack["thread_state"] == "ACKNOWLEDGED"
    proof = ok(
        client.get(f"/ext/openpacs/v1/threads/{tid}/acknowledgment-identity/{ack['ack_id']}", headers=doctor)
    )
    crypto.verify(proof, ok(client.get("/v1/jwks"))["keys"][0])
    assert (
        proof["category"] == 1
        and proof["actor_role"] == "ordering_provider"
        and proof["actor_credential"] == "MD"
    )
    assert ack["ack_id"] in proof["report_statement"] and "Synthetic Clinician" in proof["report_statement"]
    messages = ok(client.get(f"/v1/threads/{tid}/messages", headers=patient))["messages"]
    assert [m["relay_seq"] for m in messages] == list(range(1, len(messages) + 1))
    assert all(
        m["envelope"]["visibility"]["scope"] == "all_participants" and "audit_hash" not in m for m in messages
    )
    assert all(m["envelope"]["type"] in {"answer", "safety_net"} for m in messages)
    ok(action(client, tid, doctor, type="close", body={"reason": "policy_closes_on_ack"}), 202)
    error(answer(client, tid, patient, "none"), 409, "THREAD_CLOSED")


def test_free_text_and_timer_isolation(client, tid, sessions, monkeypatch):
    other = create(client, sessions, category=1)
    patient = sessions["patient-1"]
    msg = ok(action(client, tid, patient, type="symptom_report", body={"text": "Need a ride"}), 202)
    ok(action(client, tid, patient, type="symptom_report", body={"text": "I feel faint"}), 202)
    ok(
        action(
            client,
            tid,
            patient,
            type="answer",
            body={"item_id": "pe.symptom_confirm", "selected_option_id": "no"},
        ),
        202,
    )
    with db.connect() as c:
        assert (
            len(
                c.execute(
                    """SELECT 1 FROM open_gates WHERE thread_id=%s AND gate_type='symptom_ack'
                                 AND status='OPEN'""",
                    (tid,),
                ).fetchall()
            )
            == 2
        )
    ok(action(client, tid, sessions["ordering"], "acknowledge", target_message_id=msg["message_id"]), 202)
    advance = "/v1/test/advance-clock"
    fired = ok(client.post(advance, json={"thread_id": other, "seconds": 60}))
    assert fired["thread_state"] == "ESCALATED" and len(fired["fired_timers"]) == 2
    fired = ok(client.post(advance, json={"thread_id": other, "seconds": 120}))
    assert fired["thread_state"] == "EXPIRED"
    with db.connect() as c:
        assert db.thread(c, tid)["clock_offset_seconds"] == 0
        assert c.execute(
            "SELECT 1 FROM escalation_timers WHERE thread_id=%s AND timer_kind='repeat' AND status='ACTIVE'",
            (other,),
        ).fetchone()
    ok(client.post(advance, json={"thread_id": other, "seconds": 620}))
    assert (
        ok(action(client, other, sessions["ordering"], "acknowledge"), 202)["thread_state"] == "ACKNOWLEDGED"
    )
    for profile in ["demo", "prod"]:
        monkeypatch.setenv("APP_PROFILE", profile)
        assert client.post(advance, json={"thread_id": other, "seconds": 1}).status_code == 404
    for path in ("/v1/demo/mode", "/v1/demo/chaos"):
        assert client.get(path).status_code == 404
    assert client.post("/v1/dev/login", json=DOCTOR).status_code == 404


@pytest.mark.parametrize("path", ["/v1/ws", "/v1/ws/role"])
def test_ws_auth_timeout(path, monkeypatch):
    monkeypatch.setenv("WS_AUTH_TIMEOUT_SECONDS", "0.02")
    with TestClient(app).websocket_connect(path) as ws:
        with pytest.raises(WebSocketDisconnect) as err:
            ws.receive_json()
        assert err.value.code == 4401


def ws_auth(ws, headers):
    ws.send_json({"type": "auth", "token": headers["Authorization"].split()[1]})
    assert ws.receive_json()["type"] == "authenticated"


def test_ws_role_live_and_patient_replay(client, sessions):
    with client.websocket_connect("/v1/ws/role") as role:
        ws_auth(role, sessions["reader-agent"])
        tid = create(client, sessions)
        assert role.receive_json() == {
            "type": "thread_created",
            "thread_id": tid,
            "accession": "SYN-ACC-A001",
        }
        private = ok(action(client, tid, sessions["reader"], type="question", body={"text": "Private"}), 202)
        assert role.receive_json()["envelope"]["message_id"] == private["message_id"]
        one = ok(answer(client, tid, sessions["patient-1"], "none"), 202)
        with client.websocket_connect("/v1/ws") as patient:
            ws_auth(patient, sessions["patient-1"])
            patient.send_json({"type": "subscribe", "accession": "SYN-ACC-A001", "after": 0})
            event = patient.receive_json()
            assert (event["relay_seq"], event["envelope"]["message_id"]) == (1, one["message_id"])
            assert "audit_hash" not in event
            ok(
                action(client, tid, sessions["ordering"], type="question", body={"text": "Private again"}),
                202,
            )
            two = ok(answer(client, tid, sessions["patient-1"], "chest_pain"), 202)
            live = patient.receive_json()
            assert (live["relay_seq"], live["envelope"]["message_id"]) == (2, two["message_id"])
            assert "audit_hash" not in live
            assert patient.receive_json()["envelope"]["type"] == "safety_net"


def test_audit_chain_concurrency_immutability_and_checkpoint(client, tid, sessions, database):
    checkpoint = ok(client.get("/v1/audit/verify"))
    with ThreadPoolExecutor(max_workers=6) as pool:
        threads = list(pool.map(lambda _: create(client, sessions), range(6)))
    assert len(set(threads)) == 6
    params = {"checkpoint_length": checkpoint["length"], "checkpoint_head_hash": checkpoint["head_hash"]}
    result = ok(client.get("/v1/audit/verify", params=params))
    assert result["ok"] and result["length"] > checkpoint["length"]
    assert (
        ok(client.get("/v1/audit/verify", params={**params, "checkpoint_head_hash": "a" * 64}))["reason"]
        == "CHECKPOINT_MISMATCH"
    )
    for statement in ("UPDATE relay_audit SET hash=hash WHERE seq=1", "DELETE FROM relay_audit WHERE seq=1"):
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"), db.connect() as c:
            c.execute(statement)
    with psycopg.connect(database[1]) as c:
        c.execute("SET LOCAL session_replication_role = replica")
        c.execute("DELETE FROM relay_audit WHERE seq>%s", (checkpoint["length"],))
    params = {"checkpoint_length": result["length"], "checkpoint_head_hash": result["head_hash"]}
    assert ok(client.get("/v1/audit/verify", params=params))["reason"] == "CHECKPOINT_TRUNCATED"
    with psycopg.connect(database[1]) as c:
        c.execute("SET LOCAL session_replication_role = replica")
        c.execute("UPDATE relay_audit SET event_json=jsonb_set(event_json,'{details}','{}') WHERE seq=1")
    broken = ok(client.get("/v1/audit/verify"))
    assert broken["ok"] is False and broken["first_broken_index"] == 1


def test_trace_binding_and_historical_revocation(client, sessions, tid, database):
    keys = register(client, AGENT)
    trigger = ok(action(client, tid, sessions["reader"], type="question", body={"text": "Review?"}), 202)[
        "message_id"
    ]
    hashes = [subject_hash("first"), subject_hash("second")]
    msg = signed(
        tid,
        AGENT,
        keys,
        in_reply_to=trigger,
        idempotency_key="tr:" + subject_hash(hashes)[:32] + ":" + trigger[:16],
    )
    url = f"/v1/threads/{tid}/messages"
    error(client.post(url, json=msg), 422, "TRACE_HASH_MISMATCH")
    verify = "/v1/audit/verify?thread_id=" + tid
    with db.connect() as c:
        for i, digest in enumerate(hashes):
            c.execute(
                """INSERT INTO agent_traces(trace_id,thread_id,message_id,in_reply_to,role,kid,runtime,
                      tool_name,tool_result_sha256,duration_ms,status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    str(i),
                    tid,
                    msg["message_id"],
                    trigger,
                    AGENT["role"],
                    keys[1],
                    "native",
                    "grounding_gate" if i == 1 else "test",
                    digest,
                    2,
                    "UNLOCKED" if i == 1 else "ok",
                ),
            )
    ok(client.post(url, json=msg), 202)
    assert ok(client.get(verify))["ok"] is True
    with db.connect() as c:
        c.execute("UPDATE agent_directory SET revoked_at=now() WHERE kid=%s", (keys[1],))
    assert ok(client.get(verify))["ok"] is True
    error(client.post(url, json=msg), 401, "BAD_SIGNATURE")
    assert keys[1] not in [j["kid"] for j in ok(client.get("/v1/jwks"))["keys"]]
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        with db.connect() as c:
            c.execute(
                "UPDATE agent_traces SET tool_result_sha256=%s WHERE trace_id='0'", (subject_hash("changed"),)
            )
    with psycopg.connect(database[1]) as c:
        c.execute("SET LOCAL session_replication_role = replica")
        c.execute(
            "UPDATE agent_traces SET tool_result_sha256=%s WHERE trace_id='0'", (subject_hash("changed"),)
        )
    assert ok(client.get(verify))["reason"] == "TRACE_HASH_MISMATCH"


def test_enrollment_consent_and_exports(client, sessions, tid):
    patient = sessions["patient-1"]
    doctor = sessions["ordering"]
    body = {"thread_id": tid, "party_id": "patient-1", "dob": "1958-03-14"}

    def enroll():
        return ok(client.post("/v1/enrollments", headers=doctor, json=body), 201)["token"]

    token = enroll()
    for attempt in range(5):
        assert client.post(
            "/v1/enrollments/session", json={"token": token, "dob": "2000-01-01"}
        ).status_code == (423 if attempt == 4 else 401)
    assert (
        client.post("/v1/enrollments/session", json={"token": token, "dob": body["dob"]}).status_code == 423
    )
    token = enroll()
    session = ok(client.post("/v1/enrollments/session", json={"token": token, "dob": body["dob"]}))
    header = {"Authorization": "Bearer " + session["token"]}
    ok(answer(client, tid, header, "none"), 202)
    path = "/v1/consents/patient-1"
    ok(client.put(path, headers=doctor, json={"thread_id": tid, "scope": ["answer"]}))
    assert ok(client.get(path, headers=patient))["status"] == "active"
    ok(client.post(path + "/revoke", headers=patient))
    assert ok(client.get(path, headers=doctor))["status"] == "revoked"
    error(client.get(f"/v1/threads/{tid}/messages", headers=header), 403, "NOT_PERMITTED")
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid}))["ok"]
    path = "/v1/audit/export"
    for person in [patient, sessions["reader-agent"]]:
        error(client.get(path, headers=person), 403, "NOT_PERMITTED")
        error(
            client.post("/v1/demo/chaos", headers=person, json={"llm_chaos_offline": True}),
            403,
            "NOT_PERMITTED",
        )
    fhir = ok(client.get(path, headers=doctor))
    assert fhir["resourceType"] == "Bundle" and all(
        r["resource"]["resourceType"] == "AuditEvent" for r in fhir["entry"]
    )
    assert ok(client.get(path + "?format=atna", headers=doctor))["events"]
    ok(client.post("/v1/demo/chaos", headers=doctor, json={"llm_chaos_offline": True}))
    assert ok(client.get("/v1/demo/chaos"))["llm_chaos_offline"] is True


def test_directory_invariants_and_persisted_metadata(client, sessions, tid):
    before = ok(client.get("/.well-known/agent-card.json"))["role_registry_hash"]
    admin = login(client, {**DOCTOR, "role": "admin"})
    role = {**next(r for r in ROLES["roles"] if r["role"] == "patient"), "role": "family_proxy"}
    path = "/v1/directory/agents"
    error(
        client.post(path, headers=admin, json={"role_definition": {**role, "may_acknowledge": True}}),
        403,
        "NOT_PERMITTED",
    )
    ok(client.post(path, headers=admin, json={"role_definition": role}), 201)
    error(
        client.post(path, headers=sessions["patient-1"], json={"role_definition": role}), 403, "NOT_PERMITTED"
    )
    _, restarted = db.ensure_schema()
    assert restarted == ok(client.get("/v1/jwks"))["keys"][0]
    with db.connect() as c:
        assert db.thread(c, tid)["role_registry_hash"] == before != db.meta(c, "role_registry_hash")
    response = ok(client.get(f"/v1/threads/{tid}", headers=sessions["ordering"]))
    validate("thread", response)
    assert "role_registry_hash" not in response
    threads = ok(
        client.get(
            "/v1/threads",
            params={"accession": "SYN-ACC-A001", "participant_id": "ordering", "state": "CREATED"},
            headers=sessions["ordering"],
        )
    )["threads"]
    assert [t["thread_id"] for t in threads] == [tid]


def test_red_flag_rollback_then_concurrent_retry(client, sessions, tid, monkeypatch):
    from hilum.relay import audit

    original = audit.insert
    key = str(uuid4())

    def stop_after_safety_message(c, event):
        if event["event_type"] == "message_emitted":
            raise RuntimeError("synthetic audit outage")
        return original(c, event)

    with monkeypatch.context() as patch:
        patch.setattr(audit, "insert", stop_after_safety_message)
        with pytest.raises(RuntimeError, match="synthetic audit outage"):
            answer(client, tid, sessions["patient-1"], "chest_pain", idempotency_key=key)
    with db.connect() as c:
        for table in ("thread_messages", "message_nonces", "message_sequences"):
            assert c.execute("SELECT count(*) AS n FROM " + table).fetchone()["n"] == 0
        assert db.thread(c, tid)["category"] == 2
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(
                lambda _: ok(
                    answer(client, tid, sessions["patient-1"], "chest_pain", idempotency_key=key), 202
                ),
                range(2),
            )
        )
    assert responses[0]["message_id"] == responses[1]["message_id"]
    assert sorted(r["duplicate"] for r in responses) == [False, True]
    assert ok(client.get("/v1/audit/verify"))["ok"]


def test_projection_cross_thread_and_role_filter(client, sessions, tid):
    private = {"scope": "all_participants", "roles": ["ordering_provider"]}
    ok(
        action(client, tid, sessions["reader"], type="status", body={"code": "arrived"}, visibility=private),
        202,
    )
    ok(answer(client, tid, sessions["patient-1"], "none"), 202)
    path = f"/v1/threads/{tid}/messages"
    messages = ok(client.get(path + "?after=0&view=clinical", headers=sessions["patient-1"]))["messages"]
    assert (
        len(messages) == 1 and messages[0]["relay_seq"] == 1 and messages[0]["envelope"]["type"] == "answer"
    )
    assert ok(client.get(path + "?after=1", headers=sessions["patient-1"]))["messages"] == []
    outsider = login(client, {**PATIENT, "participant_id": "unrelated"})
    error(client.get(path, headers=outsider), 403, "NOT_PERMITTED")
    error(client.get(path), 401, "UNAUTHENTICATED")
    keys = register(client, AGENT)
    disguised = signed(
        tid, RAD, keys, type="finding", body={"category": 2, "summary": "Test", "accession": "SYN-ACC-A001"}
    )
    error(client.post(path, json=disguised), 401, "BAD_SIGNATURE")


def test_cat3_transitions(client, sessions):
    tid = create(client, sessions, category=3)
    ok(
        action(
            client,
            tid,
            sessions["reader"],
            type="finding",
            body={"category": 3, "summary": "Synthetic", "accession": "SYN-ACC-A001"},
        ),
        202,
    )
    assert ok(client.get("/v1/threads/" + tid, headers=sessions["ordering"]))["state"] == "OPENED"
    assert ok(action(client, tid, sessions["ordering"], "acknowledge"), 202)["thread_state"] == "ACKNOWLEDGED"
    result = ok(
        action(client, tid, sessions["ordering"], type="status", body={"code": "appointment_booked"}), 202
    )
    assert result["thread_state"] == "CLOSED"
    with db.connect() as c:
        assert not c.execute(
            "SELECT 1 FROM escalation_timers WHERE thread_id=%s AND status='ACTIVE'", (tid,)
        ).fetchone()


@pytest.mark.parametrize("profile", ["demo", "prod"])
def test_profile_guards_without_database(profile, monkeypatch):
    monkeypatch.setenv("APP_PROFILE", profile)
    client = TestClient(app)
    assert client.get("/healthz").json() == {
        "ok": True,
        "service": "hilum-relay",
        "contract_version": "1.1.0",
    }
    assert (
        client.post("/v1/test/advance-clock", json={"thread_id": str(uuid4()), "seconds": 0}).status_code
        == 404
    )
    if profile == "prod":
        assert client.post("/v1/dev/login", json=DOCTOR).status_code == 404
        assert client.post("/v1/demo/chaos", json={"llm_chaos_offline": True}).status_code == 404


def test_verify_detects_changed_or_missing_message(client, sessions, tid):
    original = ok(answer(client, tid, sessions["patient-1"], "none"), 202)
    url = "/v1/audit/verify?thread_id=" + tid
    with db.connect() as c:
        c.execute(
            """UPDATE thread_messages SET visibility_scope='clinical_only' WHERE message_id=%s""",
            (original["message_id"],),
        )
    assert ok(client.get(url))["reason"] == "MESSAGE_BINDING_MISMATCH"
    with db.connect() as c:
        c.execute(
            """UPDATE thread_messages SET visibility_scope='all_participants',
            envelope_json=jsonb_set(envelope_json,'{body,selected_option_id}',to_jsonb('other'::text))
            WHERE message_id=%s""",
            (original["message_id"],),
        )
    assert ok(client.get(url))["reason"] == "MESSAGE_HASH_MISMATCH"
    with db.connect() as c:
        c.execute("DELETE FROM thread_messages WHERE message_id=%s", (original["message_id"],))
    assert ok(client.get(url))["reason"] == "MESSAGE_BINDING_MISMATCH"


def test_health_and_proof_are_thread_scoped(client, tid, sessions):
    assert ok(client.get("/readyz")) == {"ok": True}
    other = create(client, sessions)
    receipt = ok(action(client, tid, sessions["ordering"], "acknowledge"), 202)
    path = f"/ext/openpacs/v1/threads/{other}/acknowledgment-identity/{receipt['ack_id']}"
    error(client.get(path, headers=sessions["ordering"]), 404, "NOT_FOUND")


def test_implicit_human_acknowledge_populates_target_message_id_in_signed_envelope(client, sessions):
    tid = create(client, sessions, category=2)
    finding = ok(
        action(
            client,
            tid,
            sessions["reader"],
            type="finding",
            body={
                "category": 2,
                "summary": "Synthetic DVT finding",
                "accession": "SYN-ACC-A001",
                "study_instance_uid": "1.2.840.113619.2.55.3.100",
            },
        ),
        202,
    )
    ack_receipt = ok(action(client, tid, sessions["ordering"], "acknowledge"), 202)
    msgs = ok(client.get(f"/v1/threads/{tid}/messages", headers=sessions["ordering"]))["messages"]
    ack_env = next(m["envelope"] for m in msgs if m["envelope"]["message_id"] == ack_receipt["message_id"])
    assert ack_env["type"] == "status"
    assert ack_env["body"]["code"] == "acknowledged"
    assert ack_env["body"]["target_message_id"] == finding["message_id"]
    crypto.verify(ack_env, ok(client.get("/v1/jwks"))["keys"][0])

    # With no open receipt gates left, another implicit ack fails 409 GATE_MISMATCH,
    # while an unauthorized role still gets 403 NOT_PERMITTED.
    error(action(client, tid, sessions["ordering"], "acknowledge"), 409, "GATE_MISMATCH")
    error(action(client, tid, sessions["reader"], "acknowledge"), 403, "NOT_PERMITTED")

    # Patient red-flag escalation opens safety_net_ack; implicit ack binds its target_message_id.
    ok(answer(client, tid, sessions["patient-1"], "chest_pain"), 202)
    msgs = ok(client.get(f"/v1/threads/{tid}/messages", headers=sessions["ordering"]))["messages"]
    safety_id = next(m["envelope"]["message_id"] for m in msgs if m["envelope"]["type"] == "safety_net")
    cat1_ack = ok(action(client, tid, sessions["ordering"], "acknowledge"), 202)
    msgs = ok(client.get(f"/v1/threads/{tid}/messages", headers=sessions["ordering"]))["messages"]
    cat1_env = next(m["envelope"] for m in msgs if m["envelope"]["message_id"] == cat1_ack["message_id"])
    assert cat1_env["body"]["target_message_id"] == safety_id
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid}))["ok"] is True


def test_disclosure_approval_server_side_subject_integrity(client, sessions):
    rad2 = {"participant_id": "reader-2", "role": "radiologist", "actor_type": "human"}
    rad2_headers = login(client, rad2, actor_display="Second Radiologist", actor_credential="MD")
    study_uid = "1.2.840.113619.2.55.3.200"
    refs = ["ImagingStudy/syn-study-1", "DiagnosticReport/syn-report-1"]

    def make_thread():
        created = ok(
            client.post(
                "/v1/threads",
                headers=sessions["ordering"],
                json={
                    "accession": "SYN-ACC-DISC1",
                    "scenario_id": "hero.dvt-pe",
                    "patient_ref": "synthetic-A",
                    "category": 2,
                    "participants": [DOCTOR, RAD, rad2, PATIENT],
                },
            ),
            201,
        )["thread_id"]
        ok(
            action(
                client,
                created,
                sessions["reader"],
                type="finding",
                body={
                    "category": 2,
                    "summary": "Synthetic finding for disclosure test",
                    "accession": "SYN-ACC-DISC1",
                    "study_instance_uid": study_uid,
                },
            ),
            202,
        )
        return created

    def disc_digest(uid, text, source_refs):
        return subject_hash(
            {"version": 1, "study_instance_uid": uid, "text": text, "source_refs": source_refs}
        )

    def gate_status(thread_id, target_id, digest):
        with db.connect() as c:
            row = c.execute(
                """SELECT status FROM open_gates
                   WHERE thread_id=%s AND gate_type='disclosure' AND target_id=%s AND subject_hash=%s""",
                (thread_id, target_id, digest),
            ).fetchone()
            return row["status"] if row else None

    target_id = f"disclosure:{study_uid}"
    summary = "Your scan is stable compared to prior imaging."
    valid_digest = disc_digest(study_uid, summary, refs)

    # 1. Missing companion question -> 409 SUBJECT_CHANGED, gate stays OPEN; rejection still works.
    tid_missing = make_thread()
    ok(
        action(
            client,
            tid_missing,
            sessions["reader"],
            type="approval_request",
            body={
                "gate_type": "disclosure",
                "target_id": target_id,
                "subject_hash": valid_digest,
                "summary": summary,
            },
        ),
        202,
    )
    error(
        action(
            client,
            tid_missing,
            sessions["ordering"],
            "approve",
            gate_type="disclosure",
            target_id=target_id,
            subject_hash=valid_digest,
        ),
        409,
        "SUBJECT_CHANGED",
    )
    assert gate_status(tid_missing, target_id, valid_digest) == "OPEN"
    ok(
        action(
            client,
            tid_missing,
            sessions["ordering"],
            "reject",
            gate_type="disclosure",
            target_id=target_id,
            subject_hash=valid_digest,
        ),
        202,
    )
    assert gate_status(tid_missing, target_id, valid_digest) == "REJECTED"

    # 2. Wrong radiologist participant on companion question -> 409 SUBJECT_CHANGED, gate stays OPEN.
    tid_wrong_rad = make_thread()
    ok(
        action(
            client,
            tid_wrong_rad,
            sessions["reader"],
            type="approval_request",
            body={
                "gate_type": "disclosure",
                "target_id": target_id,
                "subject_hash": valid_digest,
                "summary": summary,
            },
        ),
        202,
    )
    ok(
        action(
            client,
            tid_wrong_rad,
            rad2_headers,
            type="question",
            body={"text": summary, "context_items": [{"label": "to:ordering_provider", "fhir_refs": refs}]},
        ),
        202,
    )
    error(
        action(
            client,
            tid_wrong_rad,
            sessions["ordering"],
            "approve",
            gate_type="disclosure",
            target_id=target_id,
            subject_hash=valid_digest,
        ),
        409,
        "SUBJECT_CHANGED",
    )
    assert gate_status(tid_wrong_rad, target_id, valid_digest) == "OPEN"

    # 3. Reordered source_refs -> 409 SUBJECT_CHANGED, gate stays OPEN.
    tid_reordered = make_thread()
    reordered_digest = disc_digest(study_uid, summary, list(reversed(refs)))
    ok(
        action(
            client,
            tid_reordered,
            sessions["reader"],
            type="approval_request",
            body={
                "gate_type": "disclosure",
                "target_id": target_id,
                "subject_hash": reordered_digest,
                "summary": summary,
            },
        ),
        202,
    )
    ok(
        action(
            client,
            tid_reordered,
            sessions["reader"],
            type="question",
            body={"text": summary, "context_items": [{"label": "to:ordering_provider", "fhir_refs": refs}]},
        ),
        202,
    )
    error(
        action(
            client,
            tid_reordered,
            sessions["ordering"],
            "approve",
            gate_type="disclosure",
            target_id=target_id,
            subject_hash=reordered_digest,
        ),
        409,
        "SUBJECT_CHANGED",
    )
    assert gate_status(tid_reordered, target_id, reordered_digest) == "OPEN"

    # 4. Altered summary text -> 409 SUBJECT_CHANGED, gate stays OPEN.
    tid_altered = make_thread()
    altered_summary = "Altered summary text."
    altered_digest = disc_digest(study_uid, altered_summary, refs)
    ok(
        action(
            client,
            tid_altered,
            sessions["reader"],
            type="approval_request",
            body={
                "gate_type": "disclosure",
                "target_id": target_id,
                "subject_hash": altered_digest,
                "summary": altered_summary,
            },
        ),
        202,
    )
    ok(
        action(
            client,
            tid_altered,
            sessions["reader"],
            type="question",
            body={"text": summary, "context_items": [{"label": "to:ordering_provider", "fhir_refs": refs}]},
        ),
        202,
    )
    error(
        action(
            client,
            tid_altered,
            sessions["ordering"],
            "approve",
            gate_type="disclosure",
            target_id=target_id,
            subject_hash=altered_digest,
        ),
        409,
        "SUBJECT_CHANGED",
    )
    assert gate_status(tid_altered, target_id, altered_digest) == "OPEN"

    # 5. Mismatched study UID against thread finding -> 409 SUBJECT_CHANGED, gate stays OPEN.
    tid_wrong_uid = make_thread()
    wrong_uid = "1.2.840.113619.2.55.3.999"
    wrong_target = f"disclosure:{wrong_uid}"
    wrong_uid_digest = disc_digest(wrong_uid, summary, refs)
    ok(
        action(
            client,
            tid_wrong_uid,
            sessions["reader"],
            type="approval_request",
            body={
                "gate_type": "disclosure",
                "target_id": wrong_target,
                "subject_hash": wrong_uid_digest,
                "summary": summary,
            },
        ),
        202,
    )
    ok(
        action(
            client,
            tid_wrong_uid,
            sessions["reader"],
            type="question",
            body={"text": summary, "context_items": [{"label": "to:ordering_provider", "fhir_refs": refs}]},
        ),
        202,
    )
    error(
        action(
            client,
            tid_wrong_uid,
            sessions["ordering"],
            "approve",
            gate_type="disclosure",
            target_id=wrong_target,
            subject_hash=wrong_uid_digest,
        ),
        409,
        "SUBJECT_CHANGED",
    )
    assert gate_status(tid_wrong_uid, wrong_target, wrong_uid_digest) == "OPEN"

    # 6. Conflicting duplicate companions -> 409 SUBJECT_CHANGED, gate stays OPEN.
    tid_conflict = make_thread()
    ok(
        action(
            client,
            tid_conflict,
            sessions["reader"],
            type="approval_request",
            body={
                "gate_type": "disclosure",
                "target_id": target_id,
                "subject_hash": valid_digest,
                "summary": summary,
            },
        ),
        202,
    )
    ok(
        action(
            client,
            tid_conflict,
            sessions["reader"],
            type="question",
            body={"text": summary, "context_items": [{"label": "to:ordering_provider", "fhir_refs": refs}]},
        ),
        202,
    )
    ok(
        action(
            client,
            tid_conflict,
            sessions["reader"],
            type="question",
            body={
                "text": summary,
                "context_items": [{"label": "to:ordering_provider", "fhir_refs": ["ImagingStudy/other"]}],
            },
        ),
        202,
    )
    error(
        action(
            client,
            tid_conflict,
            sessions["ordering"],
            "approve",
            gate_type="disclosure",
            target_id=target_id,
            subject_hash=valid_digest,
        ),
        409,
        "SUBJECT_CHANGED",
    )
    assert gate_status(tid_conflict, target_id, valid_digest) == "OPEN"

    # 7. Valid 2-message disclosure approval succeeds.
    tid_valid = make_thread()
    ok(
        action(
            client,
            tid_valid,
            sessions["reader"],
            type="approval_request",
            body={
                "gate_type": "disclosure",
                "target_id": target_id,
                "subject_hash": valid_digest,
                "summary": summary,
            },
        ),
        202,
    )
    ok(
        action(
            client,
            tid_valid,
            sessions["reader"],
            type="question",
            body={"text": summary, "context_items": [{"label": "to:ordering_provider", "fhir_refs": refs}]},
        ),
        202,
    )
    ok(
        action(
            client,
            tid_valid,
            sessions["ordering"],
            "approve",
            gate_type="disclosure",
            target_id=target_id,
            subject_hash=valid_digest,
        ),
        202,
    )
    assert gate_status(tid_valid, target_id, valid_digest) == "APPROVED"
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid_valid}))["ok"] is True

    # 8. Tampered supporting companion message fails audit.check_message -> 409 SUBJECT_CHANGED, gate stays OPEN.
    tid_tampered = make_thread()
    ok(
        action(
            client,
            tid_tampered,
            sessions["reader"],
            type="approval_request",
            body={
                "gate_type": "disclosure",
                "target_id": target_id,
                "subject_hash": valid_digest,
                "summary": summary,
            },
        ),
        202,
    )
    q_receipt = ok(
        action(
            client,
            tid_tampered,
            sessions["reader"],
            type="question",
            body={"text": summary, "context_items": [{"label": "to:ordering_provider", "fhir_refs": refs}]},
        ),
        202,
    )
    with db.connect() as c:
        c.execute(
            "UPDATE thread_messages SET message_sha256=%s WHERE message_id=%s",
            ("0" * 64, q_receipt["message_id"]),
        )
    error(
        action(
            client,
            tid_tampered,
            sessions["ordering"],
            "approve",
            gate_type="disclosure",
            target_id=target_id,
            subject_hash=valid_digest,
        ),
        409,
        "SUBJECT_CHANGED",
    )
    assert gate_status(tid_tampered, target_id, valid_digest) == "OPEN"

    # 9. Thread with no signed finding study_instance_uid fails closed even with self-consistent request+companion.
    tid_no_finding = ok(
        client.post(
            "/v1/threads",
            headers=sessions["ordering"],
            json={
                "accession": "SYN-ACC-DISC-NOFIND",
                "scenario_id": "hero.dvt-pe",
                "patient_ref": "synthetic-A",
                "category": 2,
                "participants": [DOCTOR, RAD, rad2, PATIENT],
            },
        ),
        201,
    )["thread_id"]
    ok(
        action(
            client, tid_no_finding, sessions["reader"], type="approval_request",
            body={"gate_type": "disclosure", "target_id": target_id, "subject_hash": valid_digest, "summary": summary},
        ),
        202,
    )
    ok(
        action(
            client, tid_no_finding, sessions["reader"], type="question",
            body={"text": summary, "context_items": [{"label": "to:ordering_provider", "fhir_refs": refs}]},
        ),
        202,
    )
    error(
        action(
            client, tid_no_finding, sessions["ordering"], "approve",
            gate_type="disclosure", target_id=target_id, subject_hash=valid_digest,
        ),
        409,
        "SUBJECT_CHANGED",
    )
    assert gate_status(tid_no_finding, target_id, valid_digest) == "OPEN"
