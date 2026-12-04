"""T4 and T7 exercise authorization, isolation and hop checks at the relay boundary."""

from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from hilum.relay import crypto, db, policy
from hilum.relay.app import app
from hilum.relay.engine import Engine
from hilum.relay.errors import RelayError
from hilum.relay.jcs import canonicalize, loads_strict, subject_hash
from hilum.relay.tests.test_relay_core import (
    AGENT, DOCTOR, PATIENT, action, error, login, ok, register, sessions, signed, tid, ws_auth,
)
from hilum.relay.tests.test_tb_v120_pr5_profile import (
    BRIDGE, COORDINATOR, RADIOLOGIST, V1_ROLE_HASH, gate_digest, manifest_body, tb_payload,
)
from hilum.relay.validator import MATRIX_V12, ROLES_V12, TB_GATES, TB_THREAD_KIND, VERSION_V120

BOARD_A, BOARD_B = "a" * 64, "b" * 64
AGENT_A = {**RADIOLOGIST, "participant_id": "reader-agent-a", "actor_type": "agent"}
AGENT_B = {**AGENT_A, "participant_id": "reader-agent-b"}
DEFINITIONS = {r["role"]: r for r in ROLES_V12["roles"]}
CUSTOM = "synthetic_custom_clinician"
ASSIGNMENTS = "/v1/admin/board-assignments"

HUMAN_BOARD_VARIANTS = {"question.clinician_directed", "answer.human", "status.reminder"}
AGENT_BOARD_VARIANTS = {
    "proposal", "question.clinician_directed", "answer.agent_proposed", "status.reminder", "status.agent_degraded",
}
ALLOWED = {
    ("tb_submitter", "human"): HUMAN_BOARD_VARIANTS,
    ("tb_coordinator", "human"): HUMAN_BOARD_VARIANTS | {"approval", "manifest_update"},
    ("tb_radiologist", "human"): HUMAN_BOARD_VARIANTS | {"approval", "approval_request", "manifest_update"},
    ("tb_submitter", "agent"): AGENT_BOARD_VARIANTS,
    ("tb_coordinator", "agent"): AGENT_BOARD_VARIANTS,
    ("tb_radiologist", "agent"): AGENT_BOARD_VARIANTS,
    ("tb_bridge", "agent"): {"manifest_update"},
}


def policy_message(role, actor, variant, gate=None, scope="clinical_only"):
    kind, _, subtype = variant.partition(".")
    body = {}
    if kind == "question" and subtype == "patient_directed":
        body = policy.question_body("pe.symptom_confirm")
    elif kind == "answer" and subtype == "agent_proposed":
        body = {"answered_by": "agent_proposed"}
    elif kind == "status":
        body = {"code": subtype}
    elif kind in {"approval", "approval_request"}:
        body = {"gate_type": gate}
    return {
        "type": kind, "body": body, "visibility": {"scope": scope},
        "sender": {"role": role, "actor_type": actor},
    }


@pytest.mark.parametrize("role", ["tb_submitter", "tb_coordinator", "tb_radiologist", "tb_bridge", CUSTOM])
@pytest.mark.parametrize("actor", ["human", "agent"])
def test_t4_board_role_by_message_variant(role, actor):
    definition = DEFINITIONS.get(role, {**DEFINITIONS["radiologist"], "role": role})
    gate = "identity_confirmation" if role == "tb_coordinator" else "review_attestation"
    for variant in MATRIX_V12["rules"]:
        envelope = policy_message(role, actor, variant, gate)
        if variant in ALLOWED.get((role, actor), ()):
            assert policy.authorize(envelope, definition, version=VERSION_V120) == "clinical_" + actor
        else:
            with pytest.raises(RelayError) as exc:
                policy.authorize(envelope, definition, version=VERSION_V120)
            assert (exc.value.status, exc.value.error["code"]) == (403, "NOT_PERMITTED"), variant


def test_t4_negative_rules_override_principal_grants(monkeypatch):
    rules = MATRIX_V12["rules"]
    assert MATRIX_V12["custom_roles_default_deny"] is True
    assert set(MATRIX_V12["builtin_roles"]) == set(DEFINITIONS)
    for rule in ("order_draft", "finding", "approval_request", "patient_instruction"):
        assert {"tb_coordinator", "tb_submitter"} <= set(rules[rule]["deny_roles"])
    assert all("tb_bridge" in rule["deny_roles"] for name, rule in rules.items() if name != "manifest_update")

    # These variants grant clinical agents a scope before role-specific denials are applied.
    for role in ("tb_coordinator", "tb_submitter"):
        for variant in ("order_draft", "approval_request"):
            obj = policy_message(role, "agent", variant, "order_draft")
            assert "clinical_only" in rules[variant]["allow"]["clinical_agent"]
            with pytest.raises(RelayError, match="Action is not permitted"):
                policy.authorize(obj, DEFINITIONS[role], version=VERSION_V120, thread_kind="actionable_finding")

    # Even overbroad principal permissions must preserve the actor-level human gates.
    role = "tb_radiologist"
    definition = {**DEFINITIONS[role], "may_approve": list(TB_GATES)}
    for variant in ("approval", "status.acknowledged", "patient_instruction", "close"):
        monkeypatch.setitem(rules[variant]["allow"], "clinical_agent", ["clinical_only"])
    for gate in TB_GATES:
        for variant in ("approval", "approval_request", "status.acknowledged", "patient_instruction", "close"):
            with pytest.raises(RelayError) as exc:
                policy.authorize(
                    policy_message(role, "agent", variant, gate), definition,
                    version=VERSION_V120, thread_kind="actionable_finding",
                )
            assert exc.value.status == 403
    for gate in ("order_draft", "patient_instruction"):
        for variant in ("approval", "approval_request"):
            with pytest.raises(RelayError) as exc:
                policy.authorize(
                    policy_message("radiologist", "human", variant, gate), DEFINITIONS["radiologist"],
                    version=VERSION_V120,
                )
            assert exc.value.status == 403

    bridge = policy_message("tb_bridge", "agent", "manifest_update", scope="all_participants")
    with pytest.raises(RelayError):
        policy.authorize(bridge, DEFINITIONS["tb_bridge"], version=VERSION_V120)
    bridge["visibility"]["scope"] = "clinical_only"
    with pytest.raises(RelayError):
        policy.authorize(bridge, DEFINITIONS["tb_bridge"], version=VERSION_V120, thread_kind="actionable_finding")

    custom = policy_message(CUSTOM, "agent", "question.clinician_directed")
    definition = {**DEFINITIONS["radiologist"], "role": CUSTOM}
    monkeypatch.setitem(rules["question.clinician_directed"], "allow_roles", {"clinical_agent": [CUSTOM]})
    assert policy.authorize(custom, definition, version=VERSION_V120) == "clinical_agent"


def assignment(client, admin, who, board, kid="hilum-relay"):
    return client.post(ASSIGNMENTS, headers=admin, json={
        "participant_id": who["participant_id"], "role": who["role"], "kid": kid, "board_ref_hash": board,
    })


def revoke(client, admin, who, board, **fields):
    return client.post(ASSIGNMENTS + "/revoke", headers=admin, json={
        "participant_id": who["participant_id"], "board_ref_hash": board, **fields,
    })


def board_payload(board, participants):
    payload = tb_payload(participants=participants, contract_version=VERSION_V120)
    payload["subject"]["board_ref_hash"] = board
    return payload


def create_board(client, headers, board, participants):
    return ok(client.post("/v1/threads", headers=headers, json=board_payload(board, participants)), 201)["thread_id"]


def human_question(client, tid, headers):
    return ok(action(client, tid, headers, type="question", body={"text": "Review the synthetic study?"}), 202)


def send(client, envelope):
    return client.post(f"/v1/threads/{envelope['thread_id']}/messages", json=envelope)


def rpc(envelope):
    return {
        "jsonrpc": "2.0", "id": 1, "method": "message/send",
        "params": {"message": {"parts": [
            {"mediaType": "application/vnd.hilum.thread-message+json", "data": envelope},
        ]}},
    }


def board_signed(tid, who, keys, **fields):
    return signed(tid, who, keys, contract_version=VERSION_V120, **fields)


def trace_reply(tid, who, keys, trigger, sequence=1, *, version="1.1.0", **fields):
    message_id = str(uuid4())
    digest = subject_hash({"status": "UNLOCKED", "message_id": message_id})
    with db.connect() as c:
        c.execute(
            """INSERT INTO agent_traces(trace_id,thread_id,message_id,in_reply_to,role,kid,runtime,
                       tool_name,tool_result_sha256,duration_ms,status)
               VALUES (%s,%s,%s,%s,%s,%s,'native','grounding_gate',%s,1,'UNLOCKED')""",
            (str(uuid4()), tid, message_id, trigger, who["role"], keys[1], digest),
        )
    return signed(
        tid, who, keys, sequence=sequence, contract_version=version, message_id=message_id, in_reply_to=trigger,
        idempotency_key=f"tr:{subject_hash([digest])[:32]}:{trigger[:16]}", **fields,
    )


@pytest.fixture
def board_access(client):
    admin = login(client, {**DOCTOR, "role": "admin"})
    coordinator = login(client, COORDINATOR)
    keys_a, keys_b = register(client, AGENT_A), register(client, AGENT_B)
    token_a = login(client, AGENT_A, kid=keys_a[1])
    token_b = login(client, AGENT_B, kid=keys_b[1])
    for who, board, kid in (
        (COORDINATOR, BOARD_A, "hilum-relay"), (COORDINATOR, BOARD_B, "hilum-relay"),
        (AGENT_A, BOARD_A, keys_a[1]), (AGENT_B, BOARD_B, keys_b[1]),
    ):
        assert ok(assignment(client, admin, who, board, kid)) == {"active": True}
    return admin, coordinator, (keys_a, token_a), (keys_b, token_b)


def assert_ws_forbidden(ws):
    with pytest.raises(WebSocketDisconnect) as exc:
        ws.receive_json()
    assert exc.value.code == 4403


def test_t4_live_board_isolation(client, board_access):
    admin, coordinator, (keys_a, token_a), (keys_b, token_b) = board_access
    directory = ok(client.get("/v1/directory/agents"))
    assert directory["role_registry_hash"] == V1_ROLE_HASH
    assert {row["kid"] for row in directory["agents"]} == {keys_a[1], keys_b[1]}
    assert all(row["agent_card"] == {"name": "Synthetic harness"} for row in directory["agents"])
    assert all("board_ref_hash" not in row for row in directory["agents"])
    error(client.post("/v1/directory/agents", headers=admin, json={
        **AGENT_A, "agent_id": "private-metadata", "public_jwk": crypto.public_jwk(keys_a[0], str(uuid4())),
        "agent_card": {"metadata": [{"board_ref_hash": BOARD_A}]},
    }), 422, "INVALID_REQUEST")
    with db.connect() as c:
        assert c.execute("SELECT 1 FROM role_definitions WHERE role='tb_radiologist'").fetchone() is None

    error(assignment(client, coordinator, AGENT_B, BOARD_A, keys_b[1]), 403, "NOT_PERMITTED")
    error(revoke(client, coordinator, AGENT_A, BOARD_A), 403, "NOT_PERMITTED")
    error(assignment(client, admin, AGENT_A, BOARD_A, keys_b[1]), 403, "NOT_PERMITTED")
    assert assignment(client, admin, COORDINATOR, "z" * 64).status_code == 422
    assert assignment(client, admin, PATIENT, BOARD_A).status_code == 403
    error(
        client.post("/v1/threads", headers=coordinator, json=board_payload(BOARD_A, [COORDINATOR, AGENT_B])),
        403, "NOT_PERMITTED",
    )
    error(
        client.post("/v1/threads", headers=coordinator, json=board_payload(BOARD_A, [COORDINATOR, PATIENT])),
        422, "SCHEMA_INVALID",
    )
    # Include this human in the roster but only grant access to Board B.
    ok(assignment(client, admin, RADIOLOGIST, BOARD_B))
    human_b = login(client, RADIOLOGIST)
    with client.websocket_connect("/v1/ws/role") as role_b:
        ws_auth(role_b, token_b)
        tid_a = create_board(client, coordinator, BOARD_A, [COORDINATOR, AGENT_A, RADIOLOGIST])
        parent_a = human_question(client, tid_a, coordinator)
        tid_b = create_board(client, coordinator, BOARD_B, [COORDINATOR, AGENT_B, RADIOLOGIST])
        # A later authorized event proves the cursor passed both Board A events.
        assert role_b.receive_json() == {"type": "thread_created", "thread_id": tid_b}

    cross_board = board_signed(tid_a, AGENT_B, keys_b, in_reply_to=parent_a["message_id"], hop_count=1)
    error(send(client, cross_board), 403, "NOT_PERMITTED")
    error(client.post("/v1/a2a", json=rpc(cross_board)), 403, "NOT_PERMITTED")
    rotated_keys = register(client, AGENT_A)
    error(send(client, board_signed(tid_a, AGENT_A, rotated_keys, in_reply_to=parent_a["message_id"])),
          403, "NOT_PERMITTED")
    for headers in (token_b, human_b):
        error(client.get(f"/v1/threads/{tid_a}", headers=headers), 403, "NOT_PERMITTED")
        error(client.get(f"/v1/threads/{tid_a}/messages", headers=headers), 403, "NOT_PERMITTED")
        assert [t["thread_id"] for t in ok(client.get("/v1/threads", headers=headers))["threads"]] == [tid_b]
    error(action(client, tid_a, human_b, type="question", body={"text": "Can I read it?"}), 403, "NOT_PERMITTED")

    with client.websocket_connect("/v1/ws/role") as role:
        role.send_json({"type": "auth", "token": token_b["Authorization"].split()[1], "board_ref_hash": BOARD_A})
        assert_ws_forbidden(role)
    with client.websocket_connect(f"/v1/ws/role?board_ref_hash={BOARD_A}") as role:
        role.send_json({"type": "auth", "token": token_b["Authorization"].split()[1]})
        assert_ws_forbidden(role)
    with client.websocket_connect("/v1/ws") as target:
        ws_auth(target, token_b)
        target.send_json({"type": "subscribe", "thread_id": tid_a})
        assert_ws_forbidden(target)

    export = {"thread_id": tid_a, "format": "atna"}
    assert ok(client.get("/v1/audit/export", params=export, headers=coordinator))["events"]
    error(client.get("/v1/audit/export", params=export, headers=token_a), 403, "NOT_PERMITTED")
    ok(assignment(client, admin, AGENT_A, BOARD_B, keys_a[1]))
    reply = trace_reply(tid_a, AGENT_A, keys_a, parent_a["message_id"], version=VERSION_V120, hop_count=1)
    assert ok(client.post("/v1/a2a", json=rpc(reply)))["result"]["message_id"] == reply["message_id"]

    with (
        client.websocket_connect("/v1/ws") as target,
        client.websocket_connect("/v1/ws/role") as role,
        client.websocket_connect(f"/v1/ws/role?board_ref_hash={BOARD_A}") as filtered,
    ):
        ws_auth(target, token_a)
        target.send_json({"type": "subscribe", "thread_id": tid_a})
        assert target.receive_json()["envelope"]["message_id"] == parent_a["message_id"]
        assert target.receive_json()["envelope"]["message_id"] == reply["message_id"]
        ws_auth(role, token_a)
        ws_auth(filtered, token_a)
        assert ok(revoke(client, admin, AGENT_A, BOARD_A, kid=keys_a[1])) == {"revoked": 1}
        assert_ws_forbidden(target)
        assert_ws_forbidden(filtered)
        human_question(client, tid_a, coordinator)
        sentinel = human_question(client, tid_b, coordinator)
        assert role.receive_json()["envelope"]["message_id"] == sentinel["message_id"]

    error(send(client, reply), 403, "NOT_PERMITTED")
    error(client.get(f"/v1/threads/{tid_a}", headers=token_a), 403, "NOT_PERMITTED")
    assert not ok(client.get("/v1/threads", headers=token_a))["threads"]
    error(client.get("/v1/audit/export", params=export, headers=token_a), 403, "NOT_PERMITTED")
    assert ok(client.get("/v1/audit/export", params=export, headers=admin))["events"]
    assert ok(revoke(client, admin, COORDINATOR, BOARD_A)) == {"revoked": 1}
    error(action(client, tid_a, coordinator, type="question", body={"text": "Revoked"}), 403, "NOT_PERMITTED")
    error(client.get("/v1/audit/export", params=export, headers=coordinator), 403, "NOT_PERMITTED")

    ok(assignment(client, admin, AGENT_A, BOARD_A, keys_a[1]))
    assert ok(send(client, reply), 202)["duplicate"] is True
    assert ok(client.get(f"/v1/threads/{tid_a}", headers=token_a))["thread_id"] == tid_a


def test_t4_bridge_creation_and_versioned_human_gates(client, board_access):
    admin, coordinator, _, (_, token_b) = board_access
    bridge_keys = register(client, BRIDGE)
    bridge = login(client, BRIDGE, kid=bridge_keys[1])
    roster = [COORDINATOR, RADIOLOGIST, DOCTOR, BRIDGE]
    payload = board_payload(BOARD_A, roster)
    error(client.post("/v1/threads", headers=bridge, json=payload), 403, "NOT_PERMITTED")
    error(client.post("/v1/threads", headers=token_b, json=board_payload(BOARD_B, [AGENT_B])), 403, "NOT_PERMITTED")
    ok(assignment(client, admin, BRIDGE, BOARD_A, bridge_keys[1]))
    ok(assignment(client, admin, RADIOLOGIST, BOARD_A))
    ok(assignment(client, admin, DOCTOR, BOARD_A))
    thread = ok(client.post("/v1/threads", headers=bridge, json=payload), 201)
    tid = thread["thread_id"]
    doctor = login(client, DOCTOR, actor_display="Synthetic Clinician", actor_credential="MD")
    reader = login(client, RADIOLOGIST)
    error(action(client, tid, coordinator, "confirm_identity"), 403, "NOT_PERMITTED")
    error(action(client, tid, doctor, "acknowledge"), 403, "NOT_PERMITTED")
    with db.connect() as c:
        c.execute("UPDATE threads SET state='DELIVERED' WHERE thread_id=%s", (tid,))
    assert ok(client.get(f"/v1/threads/{tid}", headers=doctor))["state"] == "DELIVERED"
    gate = {"gate_type": "identity_confirmation", "target_id": "appearance", "subject_hash": gate_digest(thread, 0)}
    body = {**gate, "summary": "Confirm identity for this synthetic appearance."}
    error(action(client, tid, coordinator, type="approval_request", body=body), 403, "NOT_PERMITTED")
    ok(action(client, tid, reader, type="approval_request", body=body), 202)
    ok(action(client, tid, coordinator, "approve", **gate), 202)
    ok(send(client, board_signed(tid, BRIDGE, bridge_keys, type="manifest_update",
                                 body=manifest_body(thread, 1), hop_count=0)), 202)
    assert ok(client.get(f"/v1/threads/{tid}", headers=doctor))["manifest_revision"] == 1
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid}))["ok"]


def test_t7_board_hops_and_same_thread_ancestry(client, board_access):
    _, coordinator, (keys, _), _ = board_access
    tid = create_board(client, coordinator, BOARD_A, [COORDINATOR, AGENT_A])
    other = create_board(client, coordinator, BOARD_B, [COORDINATOR])
    parent = human_question(client, tid, coordinator)["message_id"]
    cross_thread = human_question(client, other, coordinator)["message_id"]
    reply = trace_reply(tid, AGENT_A, keys, parent, version=VERSION_V120, hop_count=1)
    first = ok(send(client, reply), 202)["message_id"]
    for anchor, fields, message in (
        (first, {}, "Autonomous hop limit exceeded"),
        (parent, {"hop_count": 0}, "Spoofed or exceeded hop_count"),
        (parent, {"hop_count": 2}, "Spoofed or exceeded hop_count"),
        (str(uuid4()), {}, "Invalid reply ancestry"),
        (cross_thread, {}, "Invalid reply ancestry"),
    ):
        obj = board_signed(tid, AGENT_A, keys, sequence=2, in_reply_to=anchor, **fields)
        assert error(send(client, obj), 403, "NOT_PERMITTED")["message"] == message
    self_reply = str(uuid4())
    cyclic = board_signed(tid, AGENT_A, keys, sequence=2, message_id=self_reply, in_reply_to=self_reply)
    assert error(send(client, cyclic), 403, "NOT_PERMITTED")["message"] == "Invalid reply ancestry"
    fresh_human = human_question(client, tid, coordinator)["message_id"]
    ok(send(client, trace_reply(tid, AGENT_A, keys, fresh_human, 2, version=VERSION_V120)), 202)
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid}))["ok"]


def test_t7_acute_six_hops_terminal_status_and_synthetic_trigger(client, sessions, tid):
    keys = register(client, AGENT)
    parent = human_question(client, tid, sessions["ordering"])["message_id"]
    # A producer-minted UUID remains a valid acute root alongside recorded human roots.
    ok(send(client, trace_reply(tid, AGENT, keys, str(uuid4()))), 202)
    for sequence in range(2, 8):
        reply = trace_reply(tid, AGENT, keys, parent, sequence)
        parent = ok(send(client, reply), 202)["message_id"]
    draft = {
        "order_key": "scan", "resource_type": "ServiceRequest", "code": "test", "system": "urn:synthetic",
        "display": "Synthetic scan", "priority": "routine", "intent": "proposal", "status": "draft",
        "cautions": [], "fhir_draft_ref": "ServiceRequest/test/_history/1",
    }
    staged = trace_reply(tid, AGENT, keys, parent, 8, type="order_draft", body=draft)
    assert error(send(client, staged), 403, "NOT_PERMITTED")["message"] == "Autonomous hop limit exceeded"
    review = {
        "gate_type": "order_draft", "target_id": "scan", "subject_hash": subject_hash(draft), "summary": "Review",
    }
    staged_req = trace_reply(tid, AGENT, keys, parent, 8, type="approval_request", body=review)
    assert error(send(client, staged_req), 403, "NOT_PERMITTED")["message"] == "Autonomous hop limit exceeded"
    seventh = signed(tid, AGENT, keys, sequence=8, in_reply_to=parent)
    assert error(send(client, seventh), 403, "NOT_PERMITTED")["message"] == "Autonomous hop limit exceeded"
    terminal = trace_reply(tid, AGENT, keys, parent, 8, type="status", body={"code": "agent_degraded"})
    parent = ok(send(client, terminal), 202)["message_id"]
    eighth = signed(tid, AGENT, keys, sequence=9, in_reply_to=parent, type="status",
                    body={"code": "agent_degraded"})
    assert error(send(client, eighth), 403, "NOT_PERMITTED")["message"] == "Autonomous hop limit exceeded"
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid}))["ok"]


@pytest.mark.parametrize("thread_kind", [TB_THREAD_KIND, "actionable_finding"])
def test_t7_recorded_cycles_are_rejected_across_actor_boundaries(thread_kind):
    thread_id, anchor, other, message_id = (str(uuid4()) for _ in range(4))
    conn = Mock()
    conn.execute.return_value.fetchone.side_effect = [
        {"sender_actor_type": "human", "type": "question", "in_reply_to": other},
        {"sender_actor_type": "agent", "type": "answer", "in_reply_to": anchor},
    ]
    engine = Engine(conn, thread_id, (None, None))
    engine.t = {"thread_kind": thread_kind}
    with pytest.raises(RelayError, match="Invalid reply ancestry") as exc:
        engine.check_agent_hops({
            "sender": AGENT_A, "type": "question", "message_id": message_id, "in_reply_to": anchor,
        })
    assert (exc.value.status, exc.value.error["code"]) == (403, "NOT_PERMITTED")
    assert [call.args[1] for call in conn.execute.call_args_list] == [(thread_id, anchor), (thread_id, other)]


@pytest.mark.parametrize("path", ["/v1/a2a", f"/v1/threads/{uuid4()}/messages"])
@pytest.mark.parametrize("raw", [
    b'{"type":"question","type":"finding"}',
    b'{"params":{"message":{"parts":[{"data":{"body":{"kind":1,"ki\\u006ed":2}}}]}}}',
    b'{"nested":{"value":NaN}}',
    b'{"unterminated":',
])
def test_signed_intake_rejects_invalid_raw_json(path, raw):
    response = TestClient(app).post(path, content=raw, headers={"Content-Type": "application/json"})
    error(response, 422, "SCHEMA_INVALID")


def test_jcs_strict_decoder_and_safe_integers():
    assert loads_strict('{"a":[{"x":1},{"x":2}]}') == {"a": [{"x": 1}, {"x": 2}]}
    with pytest.raises(ValueError, match="^duplicate JSON key$"):
        loads_strict(b'{"a":[{"x":1,"x":2}]}')
    for raw in ("NaN", "Infinity", "-Infinity", "1e400"):
        with pytest.raises(ValueError, match="Non-finite"):
            loads_strict(raw)
    for value in (2**53, -(2**53)):
        with pytest.raises(ValueError, match="safe binary64"):
            canonicalize({"nested": [value]})
    assert canonicalize([-(2**53 - 1), 2**53 - 1, 1e20, 1e21]) == (
        b"[-9007199254740991,9007199254740991,100000000000000000000,1e+21]"
    )


def test_agent_card_advertises_v12_with_v1_health(client):
    card = ok(client.get("/.well-known/agent-card.json"))
    assert card["supported_contract_versions"] == ["1.1.0", "1.2.0"]
    assert (card["version"], card["contract_version"], card["role_registry_hash"]) == (
        "1.1.0", "1.1.0", V1_ROLE_HASH,
    )
    assert ok(client.get("/healthz")) == {"ok": True, "service": "hilum-relay", "contract_version": "1.1.0"}


def test_agent_session_without_kid_cannot_inherit_another_keys_board_assignment(client):
    admin = login(client, {**DOCTOR, "role": "admin"})
    coord = {"participant_id": "tb-coord-kidless", "role": "tb_coordinator", "actor_type": "agent"}
    rad_h = {"participant_id": "rad-kidless-h", "role": "tb_radiologist", "actor_type": "human"}
    coord_keys = register(client, coord)
    ok(assignment(client, admin, coord, BOARD_A, coord_keys[1]))
    ok(assignment(client, admin, rad_h, BOARD_A))

    rad_token = login(client, rad_h)
    tid = create_board(client, rad_token, BOARD_A, [rad_h, coord])

    # Session WITH assigned kid reads thread cleanly.
    with_kid = login(client, coord, kid=coord_keys[1])
    assert client.get(f"/v1/threads/{tid}", headers=with_kid).status_code == 200

    # Session WITHOUT kid must NOT inherit coord_keys's board assignment on HTTP read, /v1/ws, or /v1/ws/role.
    without_kid = login(client, coord)
    error(client.get(f"/v1/threads/{tid}", headers=without_kid), 403, "NOT_PERMITTED")
    error(client.get(f"/v1/threads/{tid}/messages", headers=without_kid), 403, "NOT_PERMITTED")
    with client.websocket_connect("/v1/ws") as ws:
        ws_auth(ws, without_kid)
        ws.send_json({"type": "subscribe", "thread_id": tid})
        assert_ws_forbidden(ws)
    with client.websocket_connect(f"/v1/ws/role?board_ref_hash={BOARD_A}") as role_ws:
        role_ws.send_json({"type": "auth", "token": without_kid["Authorization"].split()[1]})
        assert_ws_forbidden(role_ws)
