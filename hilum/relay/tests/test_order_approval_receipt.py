"""Tests for thread_id receipt field and idempotent order_draft approval activation."""

import threading
import time
from uuid import uuid4

import psycopg
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hilum.relay import crypto
from hilum.relay.jcs import subject_hash


def _login(client, role, participant_id, **extra):
    resp = client.post("/v1/dev/login", json={"role": role, "participant_id": participant_id, **extra})
    assert resp.status_code == 200
    return {"Authorization": "Bearer " + resp.json()["token"]}


def _setup_thread_with_draft(client):
    rad = _login(client, "radiologist", "rad-1", actor_display="Dr. Chen", actor_credential="MD")
    prov = _login(client, "ordering_provider", "prov-1", actor_display="Dr. Elena Rostova", actor_credential="MD")
    admin = _login(client, "admin", "admin-1")
    thread = client.post(
        "/v1/threads",
        headers=rad,
        json={
            "accession": "SYN-ACC-A001",
            "scenario_id": "hero.dvt-pe",
            "patient_ref": "Patient/syn-patient-casea",
            "category": 2,
            "participants": [
                {"role": "radiologist", "actor_type": "human", "participant_id": "rad-1"},
                {"role": "ordering_provider", "actor_type": "human", "participant_id": "prov-1"},
                {"role": "ordering_provider", "actor_type": "agent", "participant_id": "provider-agent"},
            ],
        },
    )
    assert thread.status_code == 201
    tid = thread.json()["thread_id"]
    draft_body = {
        "order_key": "cta_pe",
        "resource_type": "ServiceRequest",
        "code": "79077-4",
        "system": "http://loinc.org",
        "display": "CTA Pulmonary Arteries",
        "priority": "stat",
        "intent": "proposal",
        "status": "draft",
        "fhir_draft_ref": "ServiceRequest/draft-1/_history/1",
        "cautions": ["Review contrast allergy."],
    }
    draft_resp = client.post(
        "/v1/human/actions",
        headers=prov,
        json={"thread_id": tid, "action": "post", "type": "order_draft", "body": draft_body},
    )
    assert draft_resp.status_code == 202
    assert draft_resp.json()["thread_id"] == tid
    return tid, prov, admin, draft_body


def test_receipt_includes_thread_id_and_idempotent_same_version_approval(client):
    tid, prov, _admin, draft_body = _setup_thread_with_draft(client)
    digest = subject_hash(draft_body)
    idem = f"approve-{uuid4()}"
    req = {
        "thread_id": tid,
        "action": "approve",
        "gate_type": "order_draft",
        "target_id": "cta_pe",
        "subject_hash": digest,
        "idempotency_key": idem,
        "body": {"fhir_version_ref": draft_body["fhir_draft_ref"]},
    }
    started = time.monotonic()
    first = client.post("/v1/human/actions", headers=prov, json=req)
    elapsed = time.monotonic() - started
    assert first.status_code == 202
    assert elapsed < 1.5, "Must not sleep when provider_order_activations/agent is absent"
    assert first.json()["thread_id"] == tid
    assert "fhir_version_ref" not in first.json()

    # Duplicate replay with same idempotency_key returns 202 + duplicate=True.
    dup = client.post("/v1/human/actions", headers=prov, json=req)
    assert dup.status_code == 202
    assert dup.json()["duplicate"] is True
    assert dup.json()["thread_id"] == tid

    # Repeat approval of the same version with a new idempotency_key also succeeds with 202.
    repeat = client.post("/v1/human/actions", headers=prov, json={**req, "idempotency_key": f"approve-{uuid4()}"})
    assert repeat.status_code == 202
    assert repeat.json()["thread_id"] == tid

    # Rejecting an already-approved gate still fails closed with 409 SUBJECT_CHANGED.
    reject = client.post(
        "/v1/human/actions",
        headers=prov,
        json={**req, "action": "reject", "idempotency_key": f"reject-{uuid4()}"},
    )
    assert reject.status_code == 409
    assert reject.json()["error"]["code"] == "SUBJECT_CHANGED"

    # Stale subject_hash still fails closed with 409 SUBJECT_CHANGED.
    stale = ("0" if digest[0] != "0" else "1") + digest[1:]
    bad = client.post(
        "/v1/human/actions",
        headers=prov,
        json={**req, "subject_hash": stale, "idempotency_key": f"stale-{uuid4()}"},
    )
    assert bad.status_code == 409
    assert bad.json()["error"]["code"] == "SUBJECT_CHANGED"


def test_order_approval_waits_for_provider_activation_and_persists_fhir_version_ref(client, database):
    tid, prov, admin, draft_body = _setup_thread_with_draft(client)
    digest = subject_hash(draft_body)
    key = Ed25519PrivateKey.generate()
    reg = client.post(
        "/v1/directory/agents",
        headers=admin,
        json={
            "agent_id": "provider-agent",
            "participant_id": "provider-agent",
            "role": "ordering_provider",
            "actor_type": "agent",
            "public_jwk": crypto.public_jwk(key, "prov-test-kid"),
        },
    )
    assert reg.status_code == 201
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

    expected_ref = "ServiceRequest/active-99/_history/1"

    def writer():
        time.sleep(0.15)
        with psycopg.connect(database[0]) as c:
            c.execute(
                "INSERT INTO provider_order_activations VALUES (%s,%s,%s,%s,%s)",
                (tid, str(uuid4()), "cta_pe", digest, expected_ref),
            )

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    idem = f"approve-{uuid4()}"
    req = {
        "thread_id": tid,
        "action": "approve",
        "gate_type": "order_draft",
        "target_id": "cta_pe",
        "subject_hash": digest,
        "idempotency_key": idem,
        "body": {"fhir_version_ref": draft_body["fhir_draft_ref"]},
    }
    first = client.post("/v1/human/actions", headers=prov, json=req)
    t.join(timeout=2)
    assert first.status_code == 202
    assert first.json()["fhir_version_ref"] == expected_ref
    assert first.json()["thread_id"] == tid

    # Replay with same idempotency_key returns the persisted fhir_version_ref immediately.
    replay = client.post("/v1/human/actions", headers=prov, json=req)
    assert replay.status_code == 202
    assert replay.json()["duplicate"] is True
    assert replay.json()["fhir_version_ref"] == expected_ref

    # Repeat approval of same version with a new idempotency_key returns the identical fhir_version_ref.
    repeat = client.post("/v1/human/actions", headers=prov, json={**req, "idempotency_key": f"approve-{uuid4()}"})
    assert repeat.status_code == 202
    assert repeat.json()["fhir_version_ref"] == expected_ref
