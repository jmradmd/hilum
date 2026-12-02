# SPDX-License-Identifier: Apache-2.0
"""Council-M1 (#75) relay hardening regression tests."""

import pytest
from starlette.websockets import WebSocketDisconnect

from hilum.relay import policy
from hilum.relay.jcs import subject_hash
from hilum.relay.tests.test_relay_core import action, answer, error, ok, sessions, tid  # noqa: F401


def test_ws_role_rejects_clinical_human_actor(client, sessions):
    with client.websocket_connect("/v1/ws/role") as ws:
        token = sessions["ordering"]["Authorization"].split()[1]
        ws.send_json({"type": "auth", "token": token})
        with pytest.raises(WebSocketDisconnect) as err:
            ws.receive_json()
        assert err.value.code == 4403


def test_policy_screen_normalizes_modifier_apostrophe_u02bc():
    assert "cant breathe" in policy.screen("I can\u02bct breathe right now")


def test_patient_instruction_blocked_while_cat1_gate_open_and_rejects_uncurated_er(client, sessions, tid):
    provider = sessions["ordering"]
    patient = sessions["patient-1"]

    # Uncurated ER slot fails closed with LIBRARY_MISMATCH.
    bad_slots = {"nearest_er_name": "Random Uncurated ER", "nearest_er_address": "999 Unknown St"}
    item = "instr.go_to_ed_now"
    bad_inst = {
        "item_id": item,
        "slots": bad_slots,
        "locale": "en",
        "discloses_result": False,
        "rendered_text": policy.ITEMS[item]["instruction"].format(**bad_slots),
    }
    bad_inst["subject_hash"] = subject_hash(bad_inst)
    error(action(client, tid, provider, type="patient_instruction", body=bad_inst), 422, "LIBRARY_MISMATCH")

    # Trigger Cat 1 safety_net_ack gate so cat1_gate_open=true.
    ok(answer(client, tid, patient, "chest_pain"), 202)
    curated_slots = {
        "nearest_er_name": "Lakeside Memorial Emergency Department",
        "nearest_er_address": "100 Synthetic Medical Plaza, Chicago, IL 60699",
    }
    inst = {
        "item_id": item,
        "slots": curated_slots,
        "locale": "en",
        "discloses_result": False,
        "rendered_text": policy.ITEMS[item]["instruction"].format(**curated_slots),
    }
    digest = subject_hash(inst)
    inst["subject_hash"] = digest
    binding = {"gate_type": "patient_instruction", "target_id": item, "subject_hash": digest}
    ok(action(client, tid, provider, type="approval_request", body={**binding, "summary": "ER"}), 202)
    ok(action(client, tid, provider, "approve", **binding), 202)

    # Blocked while Cat 1 safety_net_ack gate is still open!
    error(action(client, tid, provider, type="patient_instruction", body=inst), 403, "NOT_PERMITTED")

    # After named LIP acknowledges Cat 1 gate, patient_instruction succeeds.
    ok(
        action(
            client,
            tid,
            provider,
            type="status",
            body={"code": "acknowledged", "actor_display": "Dr. Rostova", "actor_credential": "MD"},
        ),
        202,
    )
    ok(action(client, tid, provider, type="patient_instruction", body=inst), 202)


def test_relay_private_seed_not_stored_in_relay_meta_and_second_cat1_reopens_gate(client, sessions, tid):
    from hilum.relay import db

    with db.connect() as c:
        row = c.execute("SELECT 1 FROM relay_meta WHERE key='relay_seed'").fetchone()
    assert row is None

    provider = sessions["ordering"]
    patient = sessions["patient-1"]
    rad = sessions["reader"]
    ok(answer(client, tid, patient, "chest_pain"), 202)
    first_ack = ok(
        action(
            client,
            tid,
            provider,
            type="status",
            body={"code": "acknowledged", "actor_display": "Dr. Rostova", "actor_credential": "MD"},
        ),
        202,
    )
    proof1 = client.get(f"/ext/openpacs/v1/threads/{tid}/acknowledgment-identity/{first_ack['message_id']}", headers=provider)
    assert proof1.status_code == 200

    # A 2nd Cat 1 finding reopens cat1_gate_open, resets state, blocks close, and invalidates stale prior Cat 1 proofs (#113.2/#119).
    ok(
        action(
            client,
            tid,
            rad,
            type="finding",
            body={"category": 1, "summary": "New acute bilateral PE", "accession": "SYN-ACC-A001"},
        ),
        202,
    )
    stale = client.get(f"/ext/openpacs/v1/threads/{tid}/acknowledgment-identity/{first_ack['message_id']}", headers=provider)
    assert stale.status_code == 409
    error(action(client, tid, provider, type="close", body={"reason": "policy_closes_on_ack"}), 403, "NOT_PERMITTED")
    # Even while a Cat 1 finding_ack is open, a patient red-flag still emits safety_net (#119).
    ok(answer(client, tid, patient, "chest_pain"), 202)
    msgs = ok(client.get(f"/v1/threads/{tid}/messages", headers=provider))["messages"]
    assert sum(1 for m in msgs if m["envelope"]["type"] == "safety_net") == 2
