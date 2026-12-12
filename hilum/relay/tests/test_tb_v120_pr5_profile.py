from datetime import datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from hilum.relay import audit, crypto, db, views
from hilum.relay.app import Registration, app, create_tb_thread_record, register, tick
from hilum.relay.engine import Engine, compute_deadline_at, validate_deadline_policy
from hilum.relay.errors import RelayError
from hilum.relay.jcs import subject_hash
from hilum.relay.tests.test_relay_core import login, ok
from hilum.relay.validator import ROLES, ROLES_V12, SCHEMAS_V12, VALIDATORS_V12, VERSION, VERSION_V120, validate

V1_ROLE_HASH = "afc1d7f9af8f4e32d8b83150df4f864a5600ca2f2221f9d71ceb664ebbcec971"
COORDINATOR = {"participant_id": "board-coordinator", "role": "tb_coordinator", "actor_type": "human"}
RADIOLOGIST = {"participant_id": "board-reader", "role": "tb_radiologist", "actor_type": "human"}
BRIDGE = {"participant_id": "board-bridge", "role": "tb_bridge", "actor_type": "agent"}
DOCTOR = {"participant_id": "ordering", "role": "ordering_provider", "actor_type": "human"}
CREATOR = {**COORDINATOR, "side": "clinical"}
CLINICAL_ONLY = {"scope": "clinical_only"}
FORBIDDEN_THREAD_FIELDS = ("accession", "category", "patient_ref")


def policy_at(anchor, offsets, tzid="UTC"):
    return {
        "anchor": "meeting_start",
        "anchor_at": anchor,
        "tzid": tzid,
        "offsets": offsets,
        "on_reanchor": "reschedule_active_timers",
    }


def tb_payload(**fields):
    return {
        "thread_id": str(uuid4()),
        "thread_kind": "tb_case_appearance",
        "scenario_id": "synthetic.tb",
        "subject": {
            "board_ref_hash": "1" * 64,
            "appearance_ref_hash": "2" * 64,
            "episode_ref_hash": "3" * 64,
            "assigning_authority_hash": "4" * 64,
            "patient_ref_hash": "5" * 64,
            "study_uid_hashes": ["6" * 64],
        },
        "participants": [COORDINATOR, RADIOLOGIST, BRIDGE],
        **fields,
    }


def manifest_body(thread, revision, action="withdraw", **fields):
    return {
        **{key: thread["subject"][key] for key in ("board_ref_hash", "appearance_ref_hash")},
        "action": action,
        "manifest_revision": revision,
        **fields,
    }


def gate_digest(thread, revision):
    return subject_hash({
        **{key: thread["subject"][key] for key in ("board_ref_hash", "appearance_ref_hash")},
        "manifest_revision": revision,
    })


def timers(c, tid):
    return c.execute(
        "SELECT * FROM escalation_timers WHERE thread_id=%s ORDER BY due_at,timer_id", (tid,)
    ).fetchall()


@pytest.fixture
def db_env(database, monkeypatch, tmp_path):
    monkeypatch.setenv("APP_PROFILE", "test")
    monkeypatch.setenv("HILUM_DB_URL", database[0])
    monkeypatch.setenv("RELAY_SIGNING_KEY_FILE", str(tmp_path / "relay-key"))
    monkeypatch.delenv("RELAY_SIGNING_SEED_HEX", raising=False)


@pytest.fixture
def signing(db_env):
    return db.ensure_schema()


def test_frozen_v1_bytes():
    protocol = Path(__file__).resolve().parents[2] / "protocol"
    expected = {
        "__init__.py": "de45344b970b9e7e5bfee50600393822958d71f5d24df3d1eade96b02d8ef38c",
        "audit-event.schema.json": "e56eb9c278040a18ce420240971d8d25a563120bc98d973977b55f9f23f19a5c",
        "authz-matrix.json": (
            "e1c2a99d8fd71b97c13f4087f7ea332e5e879555df5c21d2304b6254900814c0"
        ),
        "common.schema.json": "834a3a624fb01cddf9eee6db815e9063649800c77f9de14c56f087206be6751b",
        "hanging-protocol.v2.schema.json": "acf3ed9883b283a1cbef0f8cb57a336243d089fff9b3aa7bb29fcdcf0f72090f",
        "loop-transitions.json": "b59bb2eeb75dc6d9da717bd3e15e69c21e0adb88daf3132203e246237417ef75",
        "roles.json": "58ee2f7f4be7871bc784447a4ed9d60d6e0a5e5bd55f7694b9a3c5c14e65f20c",
        "roles.schema.json": "b4ef3652f771bc1e21af4258faf14931dd80aba3745f1d187bd28a7d9e1671f4",
        "rxnorm-anticoagulants.json": "549c425c378a3cda874a7ea7f416fcaaacd4336f2f4315b65bb57412a344eb84",
        "test-vectors.json": "86f7ff471240dbcacb5e459ece43451d190ab3b53140f098279da6a92329902f",
        "thread-message.schema.json": "13bd2868adeb5d516c864af82d3395475aa29ac658d67dcda2469f857c195288",
        "thread.schema.json": "5040e73f44577deac3fa8e682987b0579de16128f0bd260d46b2a37fbdced7d8",
        "viewer-command.schema.json": "623dc1ef9dbc952f5af6595dd971eeb4d07c99a1e264fef2ffce40f738f2120b",
    }
    actual = {"__init__.py": sha256((protocol / "__init__.py").read_bytes()).hexdigest()}
    actual.update({
        path.relative_to(protocol / "v1").as_posix(): sha256(path.read_bytes()).hexdigest()
        for path in (protocol / "v1").rglob("*") if path.is_file()
    })
    assert actual == expected


def test_http_creation_requires_a_live_board_assignment(client):
    creator = login(client, COORDINATOR)
    admin = login(client, {**DOCTOR, "role": "admin"})
    payload = tb_payload(contract_version=VERSION_V120, participants=[COORDINATOR, RADIOLOGIST])
    response = client.post("/v1/threads", json=payload, headers=creator)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "NOT_PERMITTED"
    ok(client.post("/v1/admin/board-assignments", headers=admin, json={
        "participant_id": COORDINATOR["participant_id"], "role": COORDINATOR["role"],
        "kid": "hilum-relay", "board_ref_hash": payload["subject"]["board_ref_hash"],
    }))
    created = ok(client.post("/v1/threads", json=payload, headers=creator), 201)
    assert created["thread_id"] == payload["thread_id"]
    for field in FORBIDDEN_THREAD_FIELDS:
        response = client.post("/v1/threads", json={**payload, field: None}, headers=creator)
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "SCHEMA_INVALID"
    assert client.get("/healthz").json() == {
        "ok": True, "service": "hilum-relay", "contract_version": "1.1.0",
    }


def test_v12_thread_schema_is_opaque_and_dispatch_is_explicit():
    stamp = "2026-01-01T12:00:00Z"
    wire = tb_payload(
        contract_version=VERSION_V120, state="CREATED", discloses_result=False,
        open_gates=[], created_at=stamp, updated_at=stamp,
    )
    validate("thread", wire, version=VERSION_V120)
    for field in FORBIDDEN_THREAD_FIELDS:
        with pytest.raises(RelayError) as exc:
            validate("thread", {**wire, field: None}, version=VERSION_V120)
        assert exc.value.error["code"] == "SCHEMA_INVALID"
    with pytest.raises(RelayError):
        validate("thread", wire)
    for subject in (
        {**wire["subject"], "patient_name": "Synthetic Person"},
        {**wire["subject"], "patient_ref_hash": "5" * 64 + "\n"},
        {**wire["subject"], "study_uid_hashes": ["1.2.3"]},
        {**wire["subject"], "study_uid_hashes": ["6" * 64, "6" * 64]},
    ):
        with pytest.raises(RelayError):
            validate("thread", {**wire, "subject": subject}, version=VERSION_V120)


def test_v12_manifest_signed_and_unsigned_envelopes_are_closed():
    thread = tb_payload()
    obj = {
        "contract_version": VERSION_V120,
        "thread_id": thread["thread_id"],
        "message_id": str(uuid4()),
        "type": "manifest_update",
        "sender": BRIDGE,
        "authn": {
            "issuer": "synthetic", "method": "dev_jwt", "subject_sha256": subject_hash(BRIDGE),
            "auth_time": "2026-01-01T12:00:00Z",
        },
        "visibility": CLINICAL_ONLY,
        "idempotency_key": str(uuid4()),
        "created_at": "2026-01-01T12:00:00Z",
        "sequence": 1,
        "nonce": crypto.b64(b"synthetic-nonce!"),
        "hop_count": 0,
        "body": manifest_body(thread, 1, reason_code="case_withdrawn"),
    }
    key = Ed25519PrivateKey.generate()
    unsigned = VALIDATORS_V12["thread-message"].evolve(
        schema={"$ref": SCHEMAS_V12["thread-message"]["$id"] + "#/$defs/unsigned_envelope"}
    )
    signed = crypto.sign(obj, key, "synthetic-bridge-key")
    validate("thread-message", signed, version=VERSION_V120)
    unsigned.validate(obj)
    assert not unsigned.is_valid(signed)
    for bad in (
        {**obj, "hop_count": -1},
        {**obj, "unexpected": None},
        {**obj, "provenance": {"kind": "agent_draft"}},
        {**obj, "draft_provenance": {"kind": "agent_draft"}},
        {**obj, "body": {**obj["body"], "reason": "free text"}},
        {**obj, "body": {**obj["body"], "reason_code": "free text"}},
    ):
        assert not unsigned.is_valid(bad)
        with pytest.raises(RelayError):
            validate("thread-message", crypto.sign(bad, key, "synthetic-bridge-key"), version=VERSION_V120)


def test_t1_board_withdraw_and_revision_bound_approval(signing, monkeypatch):
    monkeypatch.setattr(app.state, "signing", signing, raising=False)
    bridge_key, bridge_kid = Ed25519PrivateKey.generate(), str(uuid4())
    register(
        Registration(**BRIDGE, public_jwk=crypto.public_jwk(bridge_key, bridge_kid)),
        {**DOCTOR, "side": "clinical", "admin": True},
    )
    payload = tb_payload(
        manifest_revision=1, deadline_policy=policy_at("2099-01-10T12:00:00Z", ["-P1D"]),
        accession_hash="7" * 64,
    )
    with db.connect() as c:
        board = payload["subject"]["board_ref_hash"]
        for who, kid in ((COORDINATOR, signing[1]["kid"]), (RADIOLOGIST, signing[1]["kid"]), (BRIDGE, bridge_kid)):
            c.execute(
                """INSERT INTO agent_board_assignments(participant_id,kid,role,board_ref_hash,active)
                   VALUES (%s,%s,%s,%s,true) ON CONFLICT DO NOTHING""",
                (who["participant_id"], kid, who["role"], board),
            )
        patient = {"participant_id": "synthetic-patient", "role": "patient_proxy", "actor_type": "human"}
        with pytest.raises(RelayError) as exc:
            create_tb_thread_record(c, {**payload, "participants": [COORDINATOR, patient]}, CREATOR, signing)
        assert (exc.value.status, exc.value.error["code"]) == (403, "NOT_PERMITTED")
        thread = create_tb_thread_record(c, payload, CREATOR, signing)
        tid = thread["thread_id"]
        assert thread["open_gates"] == []
        assert all(field not in thread for field in FORBIDDEN_THREAD_FIELDS)
        assert thread["accession_hash"] == payload["accession_hash"]
        engine = Engine(c, tid, signing)
        assert engine.t["withdrawn_at"] is None
        assert all(engine.t[field] is None for field in FORBIDDEN_THREAD_FIELDS)
        assert engine.t["role_registry_hash"] == db.meta(c, "role_registry_hash_v1_2")
        assert c.execute("SELECT count(*) AS n FROM open_gates WHERE thread_id=%s", (tid,)).fetchone()["n"] == 0
        assert [(t["timer_kind"], t["category"], t["level"]) for t in timers(c, tid)] == [("tb_deadline", None, 0)]

        old_digest = gate_digest(thread, 1)
        gate_types = ("review_attestation", "identity_confirmation", "agenda_publication")
        for gate_type in gate_types:
            engine.subject_gate(gate_type, "appearance", old_digest)
        assert {g["gate_type"] for g in views.projection(c, engine.t)["open_gates"]} == set(gate_types)
        old_approval = {
            "gate_type": "review_attestation", "target_id": "appearance",
            "subject_hash": old_digest, "decision": "approved",
        }
        stale = engine.envelope(RADIOLOGIST, "approval", old_approval, CLINICAL_ONLY)

        body = manifest_body(thread, 2)
        unsigned = crypto.unsigned(engine.envelope(BRIDGE, "manifest_update", body, CLINICAL_ONLY, hop_count=0))
        update = crypto.sign(unsigned, bridge_key, bridge_kid)
        with pytest.raises(RelayError) as exc:
            engine.submit({**update, "contract_version": VERSION})
        assert exc.value.error["code"] == "SCHEMA_INVALID"
        for invalid_body, code in (
            ({**body, "board_ref_hash": "8" * 64}, "SUBJECT_MISMATCH"),
            ({**body, "appearance_ref_hash": "9" * 64}, "SUBJECT_MISMATCH"),
            ({**body, "manifest_revision": 1}, "SUBJECT_CHANGED"),
        ):
            with pytest.raises(RelayError) as exc, c.transaction():
                engine.submit(engine.envelope(COORDINATOR, "manifest_update", invalid_body, CLINICAL_ONLY))
            assert exc.value.error["code"] == code
        engine.submit(update)
        after = views.projection(c, engine.t)
        assert engine.t["withdrawn_at"] is not None
        assert after["state"] == thread["state"] == "CREATED"
        assert after["manifest_revision"] == 2
        assert after["subject"] == thread["subject"]
        assert after["open_gates"] == []
        assert {t["status"] for t in timers(c, tid)} == {"SUPERSEDED"}
        assert c.execute(
            "SELECT DISTINCT status FROM open_gates WHERE thread_id=%s", (tid,)
        ).fetchall() == [{"status": "SUPERSEDED"}]

        # While withdrawn, fresh gates, approval_requests, approvals, and reorder_unpresented all fail 409.
        rev2_digest = gate_digest(thread, 2)
        for candidate_digest in (old_digest, rev2_digest):
            with pytest.raises(RelayError) as exc:
                engine.subject_gate("review_attestation", "appearance", candidate_digest)
            assert (exc.value.status, exc.value.error["code"]) == (409, "SUBJECT_CHANGED")

        rev2_req = {
            "gate_type": "review_attestation", "target_id": "appearance",
            "subject_hash": rev2_digest, "summary": "Review synthetic appearance.",
        }
        with pytest.raises(RelayError) as exc:
            engine.submit(engine.envelope(RADIOLOGIST, "approval_request", rev2_req, CLINICAL_ONLY))
        assert (exc.value.status, exc.value.error["code"]) == (409, "SUBJECT_CHANGED")

        for candidate_env in (
            stale,
            engine.envelope(RADIOLOGIST, "approval", {**old_approval, "subject_hash": rev2_digest}, CLINICAL_ONLY),
        ):
            with pytest.raises(RelayError) as exc:
                engine.submit(candidate_env)
            assert (exc.value.status, exc.value.error["code"]) == (409, "SUBJECT_CHANGED")

        reorder_while_withdrawn = manifest_body(
            thread, 3, "reorder_unpresented", order_index=1, reason_code="agenda_reordered",
        )
        with pytest.raises(RelayError) as exc:
            engine.submit(engine.envelope(COORDINATOR, "manifest_update", reorder_while_withdrawn, CLINICAL_ONLY))
        assert (exc.value.status, exc.value.error["code"]) == (409, "SUBJECT_CHANGED")
        assert engine.t["manifest_revision"] == 2 and engine.t["withdrawn_at"] is not None

        # Explicit add_late at strictly higher manifest_revision=3 reinstates the appearance.
        reinstated_deadline = policy_at("2099-01-15T12:00:00Z", ["-PT4H"])
        add_late_body = manifest_body(
            thread, 3, "add_late", deadline_policy=reinstated_deadline, reason_code="late_addition",
        )
        engine.submit(engine.envelope(COORDINATOR, "manifest_update", add_late_body, CLINICAL_ONLY))
        assert engine.t["withdrawn_at"] is None
        reinstated = views.projection(c, engine.t)
        assert reinstated["state"] == "CREATED"
        assert reinstated["manifest_revision"] == 3
        assert reinstated["deadline_policy"] == reinstated_deadline
        assert [db.iso(t["due_at"]) for t in timers(c, tid) if t["status"] == "ACTIVE"] == ["2099-01-15T08:00:00Z"]

        rev3_digest = gate_digest(thread, 3)
        rev3_req = {**rev2_req, "subject_hash": rev3_digest}
        engine.submit(engine.envelope(RADIOLOGIST, "approval_request", rev3_req, CLINICAL_ONLY))
        assert [g["gate_type"] for g in views.projection(c, engine.t)["open_gates"]] == ["review_attestation"]

        # Stale rev-1 and rev-2 approvals still fail closed with 409 SUBJECT_CHANGED.
        for stale_digest in (old_digest, rev2_digest):
            with pytest.raises(RelayError) as exc:
                engine.submit(
                    engine.envelope(
                        RADIOLOGIST, "approval", {**old_approval, "subject_hash": stale_digest}, CLINICAL_ONLY,
                    )
                )
            assert (exc.value.status, exc.value.error["code"]) == (409, "SUBJECT_CHANGED")

        fresh = {**old_approval, "subject_hash": rev3_digest}
        engine.submit(engine.envelope(RADIOLOGIST, "approval", fresh, CLINICAL_ONLY))
        statuses = c.execute(
            """SELECT manifest_revision,status FROM open_gates WHERE thread_id=%s
               AND gate_type='review_attestation' ORDER BY manifest_revision""",
            (tid,),
        ).fetchall()
        assert statuses == [
            {"manifest_revision": 1, "status": "SUPERSEDED"}, {"manifest_revision": 3, "status": "APPROVED"},
        ]
        assert db.meta(c, "role_registry_hash") == V1_ROLE_HASH
    with db.connect() as c:
        assert audit.verify_chain(c, signing[1], tid)["ok"]


def test_t1_reorder_unpresented_supersedes_and_permits_fresh_gate_approval(signing):
    payload = tb_payload(manifest_revision=1)
    with db.connect() as c:
        board = payload["subject"]["board_ref_hash"]
        for who in (COORDINATOR, RADIOLOGIST):
            c.execute(
                """INSERT INTO agent_board_assignments(participant_id,kid,role,board_ref_hash,active)
                   VALUES (%s,%s,%s,%s,true) ON CONFLICT DO NOTHING""",
                (who["participant_id"], signing[1]["kid"], who["role"], board),
            )
        thread = create_tb_thread_record(c, payload, CREATOR, signing)
        tid = thread["thread_id"]
        engine = Engine(c, tid, signing)
        rev1_digest = gate_digest(thread, 1)
        req1 = {
            "gate_type": "review_attestation", "target_id": "appearance",
            "subject_hash": rev1_digest, "summary": "Review synthetic appearance.",
        }
        engine.submit(engine.envelope(RADIOLOGIST, "approval_request", req1, CLINICAL_ONLY))
        stale_approval = engine.envelope(
            RADIOLOGIST,
            "approval",
            {
                "gate_type": "review_attestation", "target_id": "appearance",
                "subject_hash": rev1_digest, "decision": "approved",
            },
            CLINICAL_ONLY,
        )

        reorder = manifest_body(thread, 2, "reorder_unpresented", order_index=2, reason_code="agenda_reordered")
        engine.submit(engine.envelope(COORDINATOR, "manifest_update", reorder, CLINICAL_ONLY))
        assert engine.t["withdrawn_at"] is None
        assert views.projection(c, engine.t)["manifest_revision"] == 2
        assert views.projection(c, engine.t)["open_gates"] == []

        with pytest.raises(RelayError) as exc:
            engine.submit(stale_approval)
        assert (exc.value.status, exc.value.error["code"]) == (409, "SUBJECT_CHANGED")

        rev2_digest = gate_digest(thread, 2)
        engine.submit(
            engine.envelope(RADIOLOGIST, "approval_request", {**req1, "subject_hash": rev2_digest}, CLINICAL_ONLY)
        )
        engine.submit(
            engine.envelope(
                RADIOLOGIST,
                "approval",
                {
                    "gate_type": "review_attestation", "target_id": "appearance",
                    "subject_hash": rev2_digest, "decision": "approved",
                },
                CLINICAL_ONLY,
            )
        )
        statuses = c.execute(
            """SELECT manifest_revision,status FROM open_gates WHERE thread_id=%s
               AND gate_type='review_attestation' ORDER BY manifest_revision""",
            (tid,),
        ).fetchall()
        assert statuses == [
            {"manifest_revision": 1, "status": "SUPERSEDED"}, {"manifest_revision": 2, "status": "APPROVED"},
        ]
    with db.connect() as c:
        assert audit.verify_chain(c, signing[1], tid)["ok"]


@pytest.mark.parametrize("anchor,offset,due", [
    ("2026-03-09T02:45:12.25-04:00", "-P1D", "2026-03-08T07:00:00Z"),
    ("2026-11-02T01:30:15.25-05:00", "-P1D", "2026-11-01T05:30:15.250000Z"),
    ("2026-03-09T09:00:00-04:00", "-P2D", "2026-03-07T14:00:00Z"),
    ("2026-03-09T09:00:00-04:00", "-P1D", "2026-03-08T13:00:00Z"),
    ("2026-03-08T09:00:00Z", "-PT4H", "2026-03-08T05:00:00Z"),
    ("2026-03-09T09:00:00-04:00", "-P1DT4H", "2026-03-08T09:00:00Z"),
])
def test_t2_calendar_and_elapsed_deadlines(anchor, offset, due):
    assert db.iso(compute_deadline_at(anchor, "America/New_York", offset)) == due


@pytest.mark.parametrize("anchor,tzid,offset", [
    ("2026-03-09T09:00:00-05:00", "America/New_York", "-P1D"),
    ("2026-03-09T09:00:00Z", "America/Unknown", "-P1D"),
    ("2026-03-09T09:00:00Z", "America/New_York", "-P"),
    ("2026-03-09T09:00:00Z", "America/New_York", "-PT0S"),
])
def test_t2_invalid_deadlines(anchor, tzid, offset):
    with pytest.raises(RelayError) as exc:
        validate_deadline_policy(policy_at(anchor, [offset], tzid))
    assert (exc.value.status, exc.value.error["code"]) == (422, "INVALID_REQUEST")


def test_t2_reanchor_skips_past_and_fires_notify_only(signing):
    deadline = policy_at("2099-01-10T12:00:00Z", ["-P3D", "-P2D", "-P1D", "-PT4H"])
    with db.connect() as c:
        thread = create_tb_thread_record(c, tb_payload(), CREATOR, signing)
        c.execute(
            """INSERT INTO agent_board_assignments(participant_id,kid,role,board_ref_hash,active)
               VALUES (%s,%s,%s,%s,true) ON CONFLICT DO NOTHING""",
            (COORDINATOR["participant_id"], signing[1]["kid"], COORDINATOR["role"], thread["subject"]["board_ref_hash"]),
        )
        tid = thread["thread_id"]
        engine = Engine(c, tid, signing)
        engine.schedule_tb_deadlines(deadline, now_utc=datetime.fromisoformat("2099-01-08T12:00:00Z"))
        first, second = timers(c, tid)
        assert [db.iso(t["due_at"]) for t in (first, second)] == [
            "2099-01-09T12:00:00Z", "2099-01-10T08:00:00Z",
        ]
        c.execute(
            "UPDATE escalation_timers SET due_at=now()-interval '1 second' WHERE timer_id=%s", (first["timer_id"],)
        )
        assert engine.process_due_timers() == [first["timer_id"]]
        messages = views.backlog(c, tid, CREATOR)
        assert len(messages) == 1
        envelope = messages[0]["envelope"]
        assert envelope["type"] == "status"
        assert envelope["contract_version"] == VERSION_V120
        assert envelope["body"] == {"code": "reminder", "note": "tb_deadline"}
        row = db.thread(c, tid)
        assert (row["state"], row["escalation_level"]) == (thread["state"], 0)
        before = {t["timer_id"]: t for t in timers(c, tid)}
        assert len(before) == 2
        assert before[first["timer_id"]]["status"] == "FIRED"
        assert before[first["timer_id"]]["fired_at"] is not None

        reanchored = policy_at("2099-01-12T12:00:00Z", ["-PT4H"])
        body = manifest_body(thread, 1, "reorder_unpresented", deadline_policy=reanchored, reason_code="meeting_reanchored")
        engine.submit(engine.envelope(COORDINATOR, "manifest_update", body, CLINICAL_ONLY))
        after = {t["timer_id"]: t for t in timers(c, tid)}
        assert after[first["timer_id"]] == before[first["timer_id"]]
        assert after[second["timer_id"]]["status"] == "SUPERSEDED"
        assert [db.iso(t["due_at"]) for t in after.values() if t["status"] == "ACTIVE"] == ["2099-01-12T08:00:00Z"]
        assert views.projection(c, engine.t)["deadline_policy"] == reanchored
    with db.connect() as c:
        assert audit.verify_chain(c, signing[1], tid)["ok"]


def test_t2_corrupt_board_timer_cannot_starve_cat1(signing, caplog):
    with db.connect() as c:
        tid = create_tb_thread_record(c, tb_payload(), CREATOR, signing)["thread_id"]
        cat1 = uuid4()
        c.execute(
            """INSERT INTO threads(thread_id,accession,patient_ref,scenario_id,category,state,participants_json,
                  role_registry_hash,cat1_gate_open)
               VALUES (%s,'SYN-ACC-1','synthetic-1','synthetic.acute',1,'CREATED',%s,%s,true)""",
            (cat1, Jsonb([DOCTOR]), V1_ROLE_HASH),
        )
        engine = Engine(c, cat1, signing)
        engine.log("thread_created")
        engine.open_gate("finding_ack", str(cat1))
        c.execute(
            """UPDATE escalation_timers SET due_at=now()-interval '1 second'
               WHERE thread_id=%s AND timer_kind='ack'""",
            (cat1,),
        )
        c.execute(
            """INSERT INTO escalation_timers(timer_id,thread_id,category,timer_kind,due_at,status)
               VALUES ('corrupt-tb',%s,NULL,'ack',now()-interval '2 minutes','ACTIVE')""",
            (tid,),
        )
    tick(signing)
    assert f"Timer processing failed for thread {tid}" in caplog.text
    with db.connect() as c:
        assert [t["status"] for t in timers(c, tid)] == ["ACTIVE"]
        board = db.thread(c, tid)
        assert (board["state"], board["escalation_level"]) == ("CREATED", 0)
        acute = db.thread(c, cat1)
        assert (acute["state"], acute["escalation_level"]) == ("ESCALATED", 1)
        assert any(
            m["envelope"]["body"]["code"] == "escalated"
            for m in views.backlog(c, cat1, {**DOCTOR, "side": "clinical"})
        )
    with db.connect() as c:
        assert audit.verify_chain(c, signing[1])["ok"]


def test_upgrade_preserves_existing_v1_thread_and_registry(db_env):
    tid = uuid4()
    with db.connect() as c:
        c.execute("""
            CREATE TABLE relay_meta (
             key text PRIMARY KEY, value_json jsonb NOT NULL, updated_at timestamptz NOT NULL DEFAULT now()
            );
            CREATE TABLE role_definitions (
             role text PRIMARY KEY, definition_json jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
            );
            CREATE TABLE agent_directory (
             agent_id text PRIMARY KEY,participant_id text NOT NULL,role text NOT NULL REFERENCES role_definitions,
             actor_type text NOT NULL,agent_card_json jsonb NOT NULL,jwk_json jsonb NOT NULL,kid text NOT NULL UNIQUE,
             revoked_at timestamptz,created_at timestamptz NOT NULL DEFAULT now()
            );
            CREATE TABLE threads (
             thread_id uuid PRIMARY KEY, accession text NOT NULL, scenario_id text NOT NULL, patient_ref text NOT NULL,
             category int NOT NULL CHECK (category BETWEEN 1 AND 3), state text NOT NULL,
             discloses_result boolean NOT NULL DEFAULT false, participants_json jsonb NOT NULL,
             role_registry_hash text NOT NULL, clock_offset_seconds bigint NOT NULL DEFAULT 0,
             cat1_gate_open boolean NOT NULL DEFAULT false, cat1_ack_id text, cat2_ack_id text,
             escalation_level int NOT NULL DEFAULT 0, created_at timestamptz NOT NULL DEFAULT now(),
             updated_at timestamptz NOT NULL DEFAULT now(), circuit_breaker_open boolean NOT NULL DEFAULT false
            );
        """)
        db.set_meta(c, "role_registry_hash", V1_ROLE_HASH)
        c.cursor().executemany(
            "INSERT INTO role_definitions(role,definition_json) VALUES (%s,%s)",
            [(r["role"], Jsonb(r)) for r in ROLES["roles"]],
        )
        c.execute(
            """INSERT INTO threads(thread_id,accession,scenario_id,patient_ref,category,state,participants_json,
                  role_registry_hash) VALUES (%s,'SYN-OLD','synthetic.acute','synthetic-1',3,'CREATED',%s,%s)""",
            (tid, Jsonb([DOCTOR]), V1_ROLE_HASH),
        )
        previous = db.thread(c, tid)
        roles_before = c.execute("SELECT * FROM role_definitions ORDER BY role").fetchall()
    signing = db.ensure_schema()
    db.ensure_schema()
    with db.connect() as c:
        migrated = db.thread(c, tid)
        assert {k: migrated[k] for k in previous} == previous
        assert migrated["contract_version"] == VERSION
        assert migrated["thread_kind"] == "actionable_finding"
        assert migrated["manifest_revision"] == 0
        assert views.projection(c, migrated)["accession"] == "SYN-OLD"
        assert c.execute("SELECT * FROM role_definitions ORDER BY role").fetchall() == roles_before
        assert db.meta(c, "role_registry_hash") == V1_ROLE_HASH
        assert db.meta(c, "role_registry_hash_v1_2") == subject_hash(ROLES_V12)
        assert db.role_definition(c, "tb_coordinator", version=VERSION_V120)["may_approve"] == [
            "identity_confirmation", "agenda_publication",
        ]
        with pytest.raises(RelayError):
            db.role_definition(c, "tb_coordinator")
        for column in ("category=NULL", "contract_version='1.2.0'", "thread_kind='tb_case_appearance'"):
            with pytest.raises(psycopg.errors.CheckViolation), c.transaction():
                c.execute("UPDATE threads SET " + column + " WHERE thread_id=%s", (tid,))
        board = create_tb_thread_record(c, tb_payload(), CREATOR, signing)
        with pytest.raises(psycopg.errors.CheckViolation), c.transaction():
            c.execute("UPDATE threads SET accession='SYN-RAW' WHERE thread_id=%s", (board["thread_id"],))
        card = TestClient(app).get("/.well-known/agent-card.json").json()
        assert (card["version"], card["contract_version"], card["role_registry_hash"]) == (
            VERSION, VERSION, V1_ROLE_HASH,
        )


def test_upgrade_backfills_withdrawn_at_and_reinstatement_without_deadline_reschedules(signing):
    payload = tb_payload(manifest_revision=1, deadline_policy=policy_at("2099-01-15T12:00:00Z", ["-PT4H"]))
    with db.connect() as c:
        board = payload["subject"]["board_ref_hash"]
        for who in (COORDINATOR, RADIOLOGIST):
            c.execute(
                """INSERT INTO agent_board_assignments(participant_id,kid,role,board_ref_hash,active)
                   VALUES (%s,%s,%s,%s,true) ON CONFLICT DO NOTHING""",
                (who["participant_id"], signing[1]["kid"], who["role"], board),
            )
        thread = create_tb_thread_record(c, payload, CREATOR, signing)
        tid = thread["thread_id"]
        engine = Engine(c, tid, signing)
        engine.submit(
            engine.envelope(
                COORDINATOR, "manifest_update", manifest_body(thread, 2, "withdraw", reason_code="case_withdrawn"),
                CLINICAL_ONLY,
            )
        )
        assert [t["status"] for t in timers(c, tid)] == ["SUPERSEDED"]
        # Simulate a pre-migration database row whose withdrawn_at column was added as NULL.
        c.execute("UPDATE threads SET withdrawn_at=NULL WHERE thread_id=%s", (tid,))
    db.ensure_schema()
    with db.connect() as c:
        backfilled = db.thread(c, tid)
        assert backfilled["withdrawn_at"] is not None
        engine = Engine(c, tid, signing)
        rev2_req = {
            "gate_type": "review_attestation", "target_id": "appearance",
            "subject_hash": gate_digest(thread, 2), "summary": "Review withdrawn appearance.",
        }
        with pytest.raises(RelayError) as exc:
            engine.submit(engine.envelope(RADIOLOGIST, "approval_request", rev2_req, CLINICAL_ONLY))
        assert (exc.value.status, exc.value.error["code"]) == (409, "SUBJECT_CHANGED")

        # Reinstating via add_late without a replacement deadline_policy reschedules the retained policy.
        engine.submit(
            engine.envelope(
                COORDINATOR, "manifest_update", manifest_body(thread, 3, "add_late", reason_code="late_addition"),
                CLINICAL_ONLY,
            )
        )
        assert engine.t["withdrawn_at"] is None
        assert [db.iso(t["due_at"]) for t in timers(c, tid) if t["status"] == "ACTIVE"] == ["2099-01-15T08:00:00Z"]
    # Running ensure_schema again after reinstatement keeps withdrawn_at NULL.
    db.ensure_schema()
    with db.connect() as c:
        assert db.thread(c, tid)["withdrawn_at"] is None
    with db.connect() as c:
        assert audit.verify_chain(c, signing[1], tid)["ok"]


def test_t1_withdrawn_tb_thread_blocks_clinical_posts_until_reinstated(signing, monkeypatch):
    monkeypatch.setattr(app.state, "signing", signing, raising=False)
    rad_agent = {"participant_id": "board-rad-agent", "role": "tb_radiologist", "actor_type": "agent"}
    rad_agent_key, rad_agent_kid = Ed25519PrivateKey.generate(), str(uuid4())
    register(
        Registration(**rad_agent, public_jwk=crypto.public_jwk(rad_agent_key, rad_agent_kid)),
        {**DOCTOR, "side": "clinical", "admin": True},
    )
    payload = tb_payload(
        manifest_revision=1,
        participants=[COORDINATOR, RADIOLOGIST, BRIDGE, rad_agent],
    )
    with db.connect() as c:
        board = payload["subject"]["board_ref_hash"]
        for who, kid in (
            (COORDINATOR, signing[1]["kid"]),
            (RADIOLOGIST, signing[1]["kid"]),
            (rad_agent, rad_agent_kid),
        ):
            c.execute(
                """INSERT INTO agent_board_assignments(participant_id,kid,role,board_ref_hash,active)
                   VALUES (%s,%s,%s,%s,true) ON CONFLICT DO NOTHING""",
                (who["participant_id"], kid, who["role"], board),
            )
        thread = create_tb_thread_record(c, payload, CREATOR, signing)
        tid = thread["thread_id"]
        engine = Engine(c, tid, signing)

        # Submit a pre-withdraw clinical message so we can verify idempotent replay survives withdrawal.
        pre_env = engine.envelope(
            RADIOLOGIST,
            "question",
            {"text": "Initial staging review ready?"},
            CLINICAL_ONLY,
        )
        pre_receipt = engine.submit(pre_env)

        # Withdraw the appearance at manifest_revision=2.
        engine.submit(
            engine.envelope(
                COORDINATOR,
                "manifest_update",
                manifest_body(thread, 2, "withdraw", reason_code="case_withdrawn"),
                CLINICAL_ONLY,
            )
        )
        assert engine.t["withdrawn_at"] is not None

        def snapshot():
            seqs = c.execute(
                """SELECT participant_id,audience,last_sequence FROM message_sequences
                   WHERE thread_id=%s ORDER BY participant_id,audience""",
                (tid,),
            ).fetchall()
            msg_count = c.execute(
                "SELECT count(*) AS n FROM thread_messages WHERE thread_id=%s", (tid,)
            ).fetchone()["n"]
            audit_count = c.execute(
                "SELECT count(*) AS n FROM relay_audit WHERE thread_id=%s", (tid,)
            ).fetchone()["n"]
            return seqs, msg_count, audit_count

        before = snapshot()

        # Idempotent retry of already-accepted pre-withdraw message still returns its prior receipt.
        assert engine.submit(pre_env) == {**pre_receipt, "duplicate": True}

        # Human answer/status and agent proposal posts to a withdrawn TB thread fail 409 SUBJECT_CHANGED.
        human_answer = engine.envelope(
            RADIOLOGIST,
            "answer",
            {"text": "Should be blocked while withdrawn."},
            CLINICAL_ONLY,
        )
        human_status = engine.envelope(
            COORDINATOR,
            "status",
            {"code": "reminder", "note": "Should be blocked while withdrawn."},
            CLINICAL_ONLY,
        )
        # Agent proposal (even with valid bound grounding_gate trace) fails 409 SUBJECT_CHANGED.
        agent_msg_id = str(uuid4())
        trace_sha = subject_hash({"gate": "UNLOCKED", "mid": agent_msg_id})
        c.execute(
            """INSERT INTO agent_traces
               (trace_id,thread_id,message_id,in_reply_to,role,kid,runtime,
                tool_name,tool_result_sha256,duration_ms,status,manifest_revision)
               VALUES (%s,%s,%s,%s,%s,%s,'native','grounding_gate',%s,2,'UNLOCKED',%s)""",
            (str(uuid4()), tid, agent_msg_id, pre_receipt["message_id"], rad_agent["role"], rad_agent_kid, trace_sha, 2),
        )
        agent_unsigned = crypto.unsigned(
            engine.envelope(
                rad_agent,
                "proposal",
                {
                    "proposal_type": "tb_summary",
                    "summary": "Agent draft while withdrawn.",
                    "details": "Synthetic agent tumor board summary details.",
                },
                CLINICAL_ONLY,
                message_id=agent_msg_id,
                in_reply_to=pre_receipt["message_id"],
                idempotency_key=f"tr:{subject_hash([trace_sha])[:32]}:{pre_receipt['message_id'][:16]}",
                hop_count=1,
            )
        )
        agent_proposal = crypto.sign(agent_unsigned, rad_agent_key, rad_agent_kid)

        for blocked in (human_answer, human_status, agent_proposal):
            with pytest.raises(RelayError) as exc:
                engine.submit(blocked)
            assert (exc.value.status, exc.value.error["code"]) == (409, "SUBJECT_CHANGED")

        # Rejected posts must advance zero sequences and write zero messages or audit rows.
        assert snapshot() == before

        # Reinstate via add_late at manifest_revision=3; human posts succeed, stale rev-2 agent
        # proposal remains rejected, and a freshly grounded rev-3 agent proposal succeeds.
        engine.submit(
            engine.envelope(
                COORDINATOR,
                "manifest_update",
                manifest_body(thread, 3, "add_late", reason_code="late_addition"),
                CLINICAL_ONLY,
            )
        )
        assert engine.t["withdrawn_at"] is None
        assert engine.submit(human_answer)["duplicate"] is False
        assert engine.submit(
            engine.envelope(
                COORDINATOR,
                "status",
                {"code": "reminder", "note": "Allowed after reinstatement."},
                CLINICAL_ONLY,
            )
        )["duplicate"] is False
        with pytest.raises(RelayError) as exc:
            engine.submit(agent_proposal)
        assert (exc.value.status, exc.value.error["code"]) == (409, "SUBJECT_CHANGED")

        fresh_agent_mid = str(uuid4())
        fresh_trace_sha = subject_hash({"gate": "UNLOCKED", "mid": fresh_agent_mid, "rev": 3})
        c.execute(
            """INSERT INTO agent_traces
               (trace_id,thread_id,message_id,in_reply_to,role,kid,runtime,
                tool_name,tool_result_sha256,duration_ms,status,manifest_revision)
               VALUES (%s,%s,%s,%s,%s,%s,'native','grounding_gate',%s,2,'UNLOCKED',%s)""",
            (str(uuid4()), tid, fresh_agent_mid, pre_receipt["message_id"], rad_agent["role"], rad_agent_kid, fresh_trace_sha, 3),
        )
        fresh_unsigned = crypto.unsigned(
            engine.envelope(
                rad_agent,
                "proposal",
                {
                    "proposal_type": "tb_summary",
                    "summary": "Agent draft freshly grounded at rev 3.",
                    "details": "Synthetic agent tumor board summary at rev 3.",
                },
                CLINICAL_ONLY,
                message_id=fresh_agent_mid,
                in_reply_to=pre_receipt["message_id"],
                idempotency_key=f"tr:{subject_hash([fresh_trace_sha])[:32]}:{pre_receipt['message_id'][:16]}",
                hop_count=1,
            )
        )
        fresh_proposal = crypto.sign(fresh_unsigned, rad_agent_key, rad_agent_kid)
        assert engine.submit(fresh_proposal)["duplicate"] is False
    with db.connect() as c:
        assert audit.verify_chain(c, signing[1], tid)["ok"] is True
