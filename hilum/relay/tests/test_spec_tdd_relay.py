"""Independent relay acceptance tests for CONTRACTS.md §§2–5 and Ruling #17."""

import ast
import base64
import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from importlib.util import resolve_name
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from fastapi.testclient import TestClient


RAD = {"participant_id": "spec-rad", "role": "radiologist", "actor_type": "human"}
ORDERING = {"participant_id": "spec-order", "role": "ordering_provider", "actor_type": "human"}
COVERING = {"participant_id": "spec-cover", "role": "covering_provider", "actor_type": "human"}
ON_CALL = {"participant_id": "spec-on-call", "role": "department_on_call", "actor_type": "human"}
PATIENT = {"participant_id": "spec-patient", "role": "patient", "actor_type": "human"}
AGENT = {"participant_id": "spec-agent", "role": "radiologist", "actor_type": "agent"}
ADVANCE = "/v1/test/advance-clock"
VERIFY = "/v1/audit/verify"


def _json(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def _error(response, status, code):
    error = _json(response, status)["error"]
    assert error["code"] == code
    return error


def _login(client, person, **identity):
    token = _json(client.post("/v1/dev/login", json={**person, **identity}))["token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def actors(client):
    return {
        "rad": _login(client, RAD, actor_display="Riley Example", actor_credential="MD"),
        "ordering": _login(client, ORDERING, actor_display="Morgan Example", actor_credential="MD"),
        "patient": _login(client, PATIENT),
    }


def _thread(client, actors):
    return _json(
        client.post(
            "/v1/threads",
            headers=actors["ordering"],
            json={
                "accession": "SYN-ACC-A001",
                "scenario_id": "hero.dvt-pe",
                "patient_ref": "synthetic-A",
                "category": 2,
                "participants": [RAD, ORDERING, COVERING, ON_CALL, PATIENT, AGENT],
            },
        ),
        201,
    )["thread_id"]


def _action(client, thread_id, headers, action="post", **fields):
    return client.post(
        "/v1/human/actions",
        headers=headers,
        json={"thread_id": thread_id, "action": action, **fields},
    )


def _answer(client, thread_id, headers, option):
    return _json(
        _action(
            client,
            thread_id,
            headers,
            type="answer",
            body={"item_id": "pe.symptom_check", "selected_option_id": option},
        ),
        202,
    )


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _jcs(value):
    # These fixtures use ASCII keys and strings, and integer numbers only.
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def _sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def _sign(unsigned, signer):
    key, kid = signer
    header = _b64(_jcs({"alg": "EdDSA", "kid": kid}))
    signature = _b64(key.sign(f"{header}.{_b64(_jcs(unsigned))}".encode("ascii")))
    return {**unsigned, "signature": {"alg": "EdDSA", "kid": kid, "jws": f"{header}..{signature}"}}


@pytest.fixture
def signer(client):
    key, kid = Ed25519PrivateKey.generate(), str(uuid4())
    admin = _login(client, {"participant_id": "spec-admin", "role": "admin"})
    _json(
        client.post(
            "/v1/directory/agents",
            headers=admin,
            json={
                **AGENT,
                "agent_id": kid,
                "agent_card": {"name": "Synthetic radiology harness"},
                "public_jwk": {
                    "kid": kid,
                    "kty": "OKP",
                    "crv": "Ed25519",
                    "x": _b64(key.public_key().public_bytes_raw()),
                },
            },
        ),
        201,
    )
    return key, kid


def _agent_envelope(thread_id, sequence=1, **fields):
    stamp = datetime.now(timezone.utc).isoformat()
    return {
        "contract_version": "1.1.0",
        "message_id": str(uuid4()),
        "thread_id": thread_id,
        "type": "question",
        "sender": AGENT,
        "authn": {
            "issuer": "urn:spec-test",
            "subject_sha256": _sha256(b"spec-agent"),
            "method": "dev_jwt",
            "auth_time": stamp,
        },
        "visibility": {"scope": "clinical_only"},
        "idempotency_key": str(uuid4()),
        "created_at": stamp,
        "sequence": sequence,
        "nonce": secrets.token_urlsafe(16),
        "body": {"text": "Synthetic review question"},
        **fields,
    }


def _bind_agent_envelope(database, envelope, signer, trigger):
    digest = _sha256(_jcs({"status": "UNLOCKED", "message_id": envelope["message_id"]}))
    with psycopg.connect(database[0]) as conn:
        conn.execute(
            """INSERT INTO agent_traces
               (trace_id, thread_id, message_id, in_reply_to, role, kid, runtime, tool_name,
                tool_result_sha256, duration_ms, status)
               VALUES (%s,%s,%s,%s,%s,%s,'native','grounding_gate',%s,1,'UNLOCKED')""",
            (str(uuid4()), envelope["thread_id"], envelope["message_id"], trigger, AGENT["role"], signer[1], digest),
        )
    envelope["in_reply_to"] = trigger
    envelope["idempotency_key"] = f"tr:{_sha256(_jcs([digest]))[:32]}:{trigger[:16]}"
    return envelope


def _message_path(thread_id):
    return f"/v1/threads/{thread_id}/messages"


def test_production_relay_has_no_llm_or_outbound_http_imports():
    root = Path(__file__).resolve().parents[1]
    forbidden = {
        "aiohttp",
        "anthropic",
        "cohere",
        "fastapi.testclient",
        "genai",
        "google.generativeai",
        "google.genai",
        "google.cloud.aiplatform",
        "groq",
        "hilum.agents.runner",
        "hilum.llm",
        "http.client",
        "httpcore",
        "httplib2",
        "httpx",
        "langchain",
        "langchain_core",
        "litellm",
        "mistralai",
        "ollama",
        "openai",
        "pycurl",
        "requests",
        "treq",
        "urllib.request",
        "urllib3",
        "vertexai",
    }
    violations = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if "tests" in relative.parts:
            continue
        package = ".".join(("hilum", "relay", *relative.parts[:-1]))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if node.level:
                    module = resolve_name("." * node.level + module, package)
                names = [module, *(f"{module}.{alias.name}" for alias in node.names)]
            else:
                continue
            for name in names:
                if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden):
                    violations.append(f"{relative}:{node.lineno}: {name}")
    assert not violations, "\n".join(violations)


def test_sequence_gap_does_not_consume_fresh_nonce_or_sequence(client, actors, signer, database):
    thread_id = _thread(client, actors)
    path = _message_path(thread_id)
    gap = _agent_envelope(thread_id, sequence=2)
    error = _error(client.post(path, json=_sign(gap, signer)), 409, "REPLAY")
    assert (error["reason"], error["expected_sequence"]) == ("sequence_gap", 1)
    assert _json(client.get(path, headers=actors["rad"]))["messages"] == []

    # A synthetic trigger preserves the empty-thread relay sequence under test.
    trigger = str(uuid4())
    first = _bind_agent_envelope(database, _agent_envelope(thread_id, sequence=1, nonce=gap["nonce"]), signer, trigger)
    receipt = _json(client.post(path, json=_sign(first, signer)), 202)
    assert (receipt["message_id"], receipt["relay_seq"], receipt["duplicate"]) == (
        first["message_id"],
        1,
        False,
    )
    replay = _agent_envelope(thread_id, sequence=2, nonce=gap["nonce"])
    assert _error(client.post(path, json=_sign(replay, signer)), 409, "REPLAY")["reason"] == "nonce_reused"

    second = _bind_agent_envelope(database, _agent_envelope(thread_id, sequence=2), signer, trigger)
    assert _json(client.post(path, json=_sign(second, signer)), 202)["relay_seq"] == 2
    records = _json(client.get(path, headers=actors["rad"]))["messages"]
    assert [row["envelope"]["message_id"] for row in records] == [first["message_id"], second["message_id"]]
    assert _json(client.get(VERIFY, params={"thread_id": thread_id}))["ok"] is True


def test_patient_projection_strips_clinical_messages_and_audit_hashes(client, actors):
    thread_id = _thread(client, actors)
    path = _message_path(thread_id)
    private = []
    public = []
    for _ in range(2):
        private.append(
            _json(
                _action(client, thread_id, actors["rad"], type="status", body={"code": "reminder"}),
                202,
            )
        )
        public.append(_answer(client, thread_id, actors["patient"], "none"))

    clinical = _json(client.get(path, headers=actors["rad"]))["messages"]
    assert [row["envelope"]["message_id"] for row in clinical] == [
        receipt["message_id"] for pair in zip(private, public) for receipt in pair
    ]
    assert [row["audit_hash"] for row in clinical[1::2]] == [receipt["audit_hash"] for receipt in public]

    patient = _json(client.get(path, headers=actors["patient"]))["messages"]
    assert patient == [
        {"relay_seq": seq, "envelope": row["envelope"]} for seq, row in enumerate(clinical[1::2], 1)
    ]
    resumed = _json(client.get(path, headers=actors["patient"], params={"after": 1, "view": "clinical"}))[
        "messages"
    ]
    assert resumed == patient[1:]


@pytest.fixture
def emergency(client, actors):
    thread_id = _thread(client, actors)
    finding = _json(
        _action(
            client,
            thread_id,
            actors["rad"],
            type="finding",
            body={"category": 2, "accession": "SYN-ACC-A001", "summary": "Synthetic outpatient DVT"},
        ),
        202,
    )
    cat2 = _json(
        _action(
            client, thread_id, actors["ordering"], "acknowledge", target_message_id=finding["message_id"]
        ),
        202,
    )
    assert cat2["thread_state"] == "ACKNOWLEDGED"
    red_flag = _answer(client, thread_id, actors["patient"], "chest_pain")
    records = _json(client.get(_message_path(thread_id), headers=actors["patient"]))["messages"]
    answer, safety_net = [record["envelope"] for record in records]
    assert answer["message_id"] == red_flag["message_id"]
    assert safety_net["type"] == "safety_net"
    assert safety_net["body"]["trigger_message_id"] == answer["message_id"]
    return thread_id, cat2["ack_id"], safety_net["message_id"]


def _gate(database, thread_id, target):
    with psycopg.connect(database[0]) as conn:
        return conn.execute(
            """SELECT g.category, g.status, g.ack_message_id::text, t.cat1_gate_open
               FROM open_gates g JOIN threads t USING (thread_id)
               WHERE thread_id=%s AND target_id=%s""",
            (thread_id, target),
        ).fetchone()


@pytest.mark.parametrize(
    ("person", "credential"),
    [(ORDERING, "MD"), (COVERING, "DO"), (ORDERING, "PA"), (COVERING, "NP")],
    ids=["ordering-md", "covering-do", "ordering-pa", "covering-np"],
)
def test_cat2_ack_and_radiologist_readback_leave_cat1_for_new_lip_ack(
    client, actors, emergency, database, person, credential
):
    thread_id, cat2_ack, safety_net = emergency
    proof_path = f"/ext/openpacs/v1/threads/{thread_id}/acknowledgment-identity/"
    assert _json(client.get(proof_path + cat2_ack, headers=actors["rad"]))["category"] == 2
    assert _gate(database, thread_id, safety_net) == (1, "OPEN", None, True)

    body = {"code": "result_communicated", "note": "rad_noted: synthetic phone readback"}
    readback = _json(
        _action(client, thread_id, actors["rad"], type="status", body=body, in_reply_to=safety_net),
        202,
    )
    records = _json(client.get(_message_path(thread_id), headers=actors["rad"]))["messages"]
    assert records[-1]["envelope"]["message_id"] == readback["message_id"]
    assert records[-1]["envelope"]["body"] == body
    assert _gate(database, thread_id, safety_net) == (1, "OPEN", None, True)
    assert client.get(proof_path + readback["message_id"], headers=actors["rad"]).status_code == 404

    name = "Taylor Example"
    lip = _login(client, person, actor_display=name, actor_credential=credential)
    receipt = _json(_action(client, thread_id, lip, "acknowledge", target_message_id=safety_net), 202)
    cat1_ack = receipt["ack_id"]
    assert receipt["thread_state"] == "ACKNOWLEDGED"
    assert cat1_ack == receipt["message_id"] and cat1_ack != cat2_ack
    assert _gate(database, thread_id, safety_net) == (1, "ACKNOWLEDGED", cat1_ack, False)

    proof = _json(client.get(proof_path + cat1_ack, headers=actors["rad"]))
    signature = proof.pop("signature")
    (jwk,) = [key for key in _json(client.get("/v1/jwks"))["keys"] if key["kid"] == signature["kid"]]
    assert (jwk["kty"], jwk["crv"]) == ("OKP", "Ed25519")
    header, detached, encoded = signature["jws"].split(".")
    assert detached == "" and signature["alg"] == "EdDSA"
    assert json.loads(_unb64(header)) == {"alg": "EdDSA", "kid": jwk["kid"]}
    Ed25519PublicKey.from_public_bytes(_unb64(jwk["x"])).verify(
        _unb64(encoded), f"{header}.{_b64(_jcs(proof))}".encode("ascii")
    )
    assert {
        k: proof[k]
        for k in (
            "thread_id",
            "category",
            "ack_id",
            "message_id",
            "actor_display",
            "actor_role",
            "actor_credential",
        )
    } == {
        "thread_id": thread_id,
        "category": 1,
        "ack_id": cat1_ack,
        "message_id": cat1_ack,
        "actor_display": name,
        "actor_role": person["role"],
        "actor_credential": credential,
    }
    assert name in proof["report_statement"] and cat1_ack in proof["report_statement"]


@pytest.mark.parametrize(
    ("person", "identity"),
    [
        (RAD, {"actor_display": "Riley Example", "actor_credential": "MD"}),
        (ON_CALL, {"actor_display": "Jordan Example", "actor_credential": "MD"}),
        (ORDERING, {"actor_credential": "MD"}),
        (ORDERING, {"actor_display": "Morgan Example", "actor_credential": "RN"}),
        (AGENT, {"actor_display": "Synthetic Agent", "actor_credential": "MD"}),
    ],
    ids=["radiologist", "department-on-call", "unnamed", "non-lip", "agent"],
)
def test_cat1_ack_rejects_ineligible_identity(client, emergency, database, person, identity):
    thread_id, _, safety_net = emergency
    token = _login(client, person, **identity)
    _error(
        _action(client, thread_id, token, "acknowledge", target_message_id=safety_net),
        403,
        "NOT_PERMITTED",
    )
    assert _gate(database, thread_id, safety_net) == (1, "OPEN", None, True)


def test_cat1_safety_net_blocks_order_draft_approval_even_after_cat2_ack(client, actors, emergency, database):
    thread_id, _, safety_net = emergency
    draft = {
        "order_key": "cta_pe",
        "resource_type": "ServiceRequest",
        "code": "79077-4",
        "system": "http://loinc.org",
        "display": "CTA Pulmonary Arteries",
        "priority": "stat",
        "intent": "proposal",
        "status": "draft",
        "fhir_draft_ref": "ServiceRequest/spec-draft-1/_history/1",
        "cautions": [],
    }
    _json(_action(client, thread_id, actors["ordering"], type="order_draft", body=draft), 202)
    digest = _sha256(_jcs(draft))
    _error(
        _action(
            client,
            thread_id,
            actors["ordering"],
            "approve",
            gate_type="order_draft",
            target_id="cta_pe",
            subject_hash=digest,
        ),
        403,
        "NOT_PERMITTED",
    )
    assert _gate(database, thread_id, "cta_pe") == (1, "OPEN", None, True)

    _json(_action(client, thread_id, actors["ordering"], "acknowledge", target_message_id=safety_net), 202)
    _json(
        _action(
            client,
            thread_id,
            actors["ordering"],
            "approve",
            gate_type="order_draft",
            target_id="cta_pe",
            subject_hash=digest,
        ),
        202,
    )
    assert _gate(database, thread_id, "cta_pe") == (1, "APPROVED", None, False)
    assert _json(client.get(VERIFY, params={"thread_id": thread_id}))["ok"] is True


@pytest.mark.parametrize("profile", ["demo", "prod"])
def test_advance_clock_returns_404_outside_test_profile(monkeypatch, profile):
    from hilum.relay.app import app

    monkeypatch.setenv("APP_PROFILE", profile)
    monkeypatch.delenv("HILUM_DB_URL", raising=False)
    # No lifespan is needed to exercise the profile guard.
    response = TestClient(app).post(ADVANCE, json={"thread_id": str(uuid4()), "seconds": 360})
    assert response.status_code == 404, response.text


def test_advance_clock_is_thread_local_and_preserves_jws_skew(client, actors, signer, monkeypatch, database):
    from hilum.relay import db

    target, control = _thread(client, actors), _thread(client, actors)
    wall = datetime.now(timezone.utc)
    # Freeze only the wall-clock source for exact boundary assertions.
    monkeypatch.setattr(db, "now", lambda: wall)
    advanced = _json(client.post(ADVANCE, json={"thread_id": target, "seconds": 360}))
    assert advanced["thread_id"] == target
    assert advanced["thread_state"] == "ESCALATED"
    assert advanced["fired_timers"]
    assert advanced["clock_offset_seconds"] == 360
    for thread_id, state in [(target, "ESCALATED"), (control, "CREATED")]:
        thread = _json(client.get(f"/v1/threads/{thread_id}", headers=actors["rad"]))
        assert thread["state"] == state

    untouched = _json(client.post(ADVANCE, json={"thread_id": control, "seconds": 0}))
    assert untouched["clock_offset_seconds"] == 0 and untouched["fired_timers"] == []
    target_records = _json(client.get(_message_path(target), headers=actors["rad"]))["messages"]
    assert any(record["envelope"]["body"].get("code") == "escalated" for record in target_records)
    assert _json(client.get(_message_path(control), headers=actors["rad"]))["messages"] == []

    for thread_id in (target, control):
        path = _message_path(thread_id)
        trigger = _json(
            _action(client, thread_id, actors["ordering"], type="question", body={"text": "Review study?"}),
            202,
        )["message_id"]
        for skew in (-301, 301, 360):
            stamp = (wall + timedelta(seconds=skew)).isoformat()
            outside = _agent_envelope(thread_id, created_at=stamp)
            _error(client.post(path, json=_sign(outside, signer)), 401, "CLOCK_SKEW")
        for sequence, skew in enumerate((-300, 300), 1):
            stamp = (wall + timedelta(seconds=skew)).isoformat()
            boundary = _bind_agent_envelope(
                database, _agent_envelope(thread_id, sequence, created_at=stamp), signer, trigger,
            )
            receipt = _json(client.post(path, json=_sign(boundary, signer)), 202)
            assert receipt["message_id"] == boundary["message_id"]
        assert _json(client.get(VERIFY, params={"thread_id": thread_id}))["ok"] is True


def test_audit_verify_detects_tampered_trace_row(client, actors, signer, database):
    thread_id = _thread(client, actors)
    trigger = _json(
        _action(client, thread_id, actors["ordering"], type="question", body={"text": "Review study?"}),
        202,
    )["message_id"]
    digest = _sha256(b"synthetic executor result")
    envelope = _agent_envelope(
        thread_id,
        in_reply_to=trigger,
        type="answer",
        body={"answered_by": "agent_proposed", "text": "Synthetic review completed"},
        idempotency_key=f"tr:{_sha256(_jcs([digest]))[:32]}:{trigger[:16]}",
    )
    trace_id = str(uuid4())
    with psycopg.connect(database[0]) as conn:
        conn.execute(
            """INSERT INTO agent_traces
               (trace_id, thread_id, message_id, in_reply_to, role, kid, runtime, tool_name,
                tool_result_sha256, duration_ms, status)
               VALUES (%s,%s,%s,%s,%s,%s,'native','grounding_gate',%s,1,'UNLOCKED')""",
            (trace_id, thread_id, envelope["message_id"], trigger, AGENT["role"], signer[1], digest),
        )
    receipt = _json(client.post(_message_path(thread_id), json=_sign(envelope, signer)), 202)
    params = {"thread_id": thread_id}
    before = _json(client.get(VERIFY, params=params))
    assert before["ok"] is True and before["reason"] is None
    with psycopg.connect(database[1]) as conn:
        (seq,) = conn.execute(
            "SELECT seq FROM relay_audit WHERE hash=%s", (receipt["audit_hash"],)
        ).fetchone()
        conn.execute("SET LOCAL session_replication_role = replica")
        assert (
            conn.execute(
                "UPDATE agent_traces SET tool_result_sha256=%s WHERE trace_id=%s",
                (_sha256(b"modified executor result"), trace_id),
            ).rowcount
            == 1
        )

    assert _json(client.get(VERIFY, params=params)) == {
        **before,
        "ok": False,
        "reason": "TRACE_HASH_MISMATCH",
        "first_broken_index": seq,
    }


def _checkpoint(verified):
    return {"checkpoint_length": verified["length"], "checkpoint_head_hash": verified["head_hash"]}


def test_audit_verify_detects_truncated_checkpoint(client, actors, database):
    _thread(client, actors)
    prefix = _json(client.get(VERIFY))
    assert prefix["ok"] is True and prefix["length"] > 0
    _thread(client, actors)
    full = _json(client.get(VERIFY, params=_checkpoint(prefix)))
    assert full["ok"] is True and full["length"] > prefix["length"]

    # Deliberate privileged corruption of this fixture's isolated schema.
    with psycopg.connect(database[1]) as conn:
        conn.execute("SET LOCAL session_replication_role = replica")
        removed = conn.execute("DELETE FROM relay_audit WHERE seq>%s", (prefix["length"],))
        assert removed.rowcount == full["length"] - prefix["length"]

    assert _json(client.get(VERIFY)) == prefix
    assert _json(client.get(VERIFY, params=_checkpoint(full))) == {
        **prefix,
        "ok": False,
        "reason": "CHECKPOINT_TRUNCATED",
        "first_broken_index": prefix["length"] + 1,
    }


@pytest.mark.parametrize(
    "mutation",
    ["UPDATE relay_audit SET hash = repeat('0', 64) WHERE seq=1", "DELETE FROM relay_audit WHERE seq=1"],
    ids=["update", "delete"],
)
def test_relay_audit_trigger_rejects_row_mutation(client, actors, database, mutation):
    _thread(client, actors)
    baseline = _json(client.get(VERIFY))
    assert baseline["ok"] is True and baseline["length"] > 0
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        with psycopg.connect(database[0]) as conn:
            conn.execute(mutation)
    assert _json(client.get(VERIFY)) == baseline
