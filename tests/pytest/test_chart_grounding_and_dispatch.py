import hashlib
import json
import re
from datetime import UTC, datetime
from time import monotonic
from uuid import uuid4

import pytest

from tests.conftest import json_response


def test_hero_chart(hero, core_library):
    medication = hero["medication"]
    assert medication["status"] == "stopped" and medication["stopped_pod"] == 2
    assert medication["restarted"] is False
    assert "surgical-site hematoma" in medication["statusReason"].lower()
    labs = hero["labs"]
    assert (labs["hemoglobin"]["before"], labs["hemoglobin"]["after"]) == (12.4, 9.1)
    assert (labs["egfr"]["value"], labs["d_dimer"]["value"]) == (54, 2840)
    assert (hero["allergy"]["reaction"], hero["allergy"]["snomed"]) == ("diffuse urticaria", "293637006")
    assert not re.search(r"\b8640\b|prednisone", json.dumps(core_library["order_cautions"]), re.I)


def test_seeded_chart(repo_root):
    bundle = json.loads((repo_root / "data/seed/case-a-fhir.json").read_text())
    resources = {f"{r['resourceType']}/{r['id']}": r for r in (e["resource"] for e in bundle["entry"])}
    med = resources["MedicationRequest/syn-medreq-enoxaparin"]
    assert med["status"] == "stopped"
    reason = med["statusReason"]["text"].lower()
    assert "surgical-site hematoma" in reason and re.search(r"pod\s*2\b", reason)
    for suffix, value in [("hgb-pre", 12.4), ("hgb-post", 9.1), ("egfr", 54), ("ddimer", 2840)]:
        obs = resources[f"Observation/syn-obs-{suffix}"]
        assert obs["subject"]["reference"] == "Patient/syn-patient-casea"
        assert obs["valueQuantity"]["value"] == value
    allergy = resources["AllergyIntolerance/syn-allergy-contrast"]
    assert any(c["system"] == "http://snomed.info/sct" and c["code"] == "293637006"
               and m["text"].lower() == "diffuse urticaria"
               for reaction in allergy["reaction"] for m in reaction["manifestation"] for c in m["coding"])


def test_finding_authorization(protocol_v1_dir):
    matrix = json.loads((protocol_v1_dir / "authz-matrix.json").read_text())
    assert matrix["default"] == "deny" and matrix["denied_status"] == 403
    assert {"clinical_agent", "patient_agent"} <= set(matrix["principals"])
    assert matrix["rules"]["finding"]["allow"] == {"clinical_human": ["clinical_only"]}
    assert all("patient_agent" not in rule["allow"] for rule in matrix["rules"].values())


@pytest.fixture
def registered_test_agent(client, service, auth, staging_db):
    from hilum.sdk.py.crypto import Ed25519KeyPair

    party = f"pytest-{uuid4().hex}"
    key = Ed25519KeyPair.generate(party)
    sender = {"actor_type": "agent", "role": "radiologist", "participant_id": party}
    json_response(client.post(service("relay") + "/v1/directory/agents", headers=auth("admin"),
                              json={**sender, "agent_id": party, "public_jwk": key.public_jwk()}), 201)
    try:
        yield sender, key
    finally:
        # Retain historical verification while removing the test-only key from discovery.
        staging_db.execute("UPDATE agent_directory SET revoked_at=now() WHERE agent_id=%s AND kid=%s",
                           (party, key.kid))


@pytest.mark.live
def test_agent_finding_denied(client, create_thread, service, finding_body, registered_test_agent):
    from hilum.sdk.py.crypto import generate_nonce, sign_envelope

    sender, key = registered_test_agent
    party = sender["participant_id"]
    thread_id = create_thread(extra=[sender])
    now = datetime.now(UTC).isoformat()
    message = {"contract_version": "1.1.0", "thread_id": thread_id, "message_id": str(uuid4()),
               "type": "finding", "sender": sender,
               "authn": {"method": "dev_jwt", "issuer": "hilum-demo", "auth_time": now,
                         "subject_sha256": hashlib.sha256(party.encode()).hexdigest()},
               "created_at": now, "nonce": generate_nonce(), "sequence": 1,
               "idempotency_key": str(uuid4()), "visibility": {"scope": "clinical_only"},
               "body": finding_body}
    response = client.post(f"{service('relay')}/v1/threads/{thread_id}/messages",
                           json=sign_envelope(message, key))
    assert response.status_code == 403
    assert '"NOT_PERMITTED"' in response.text


def ask(client, provider, headers, thread_id, question):
    data = json_response(client.post(f"{provider}/pr/v1/threads/{thread_id}/ask", headers=headers,
                                     json={"client_request_id": str(uuid4()), "question": question}))
    assert data["timed_out"] is False
    return data


@pytest.mark.live
def test_human_dispatch_and_judge_branches(client, auth, service, sent_finding, messages, core_library):
    from hilum.sdk.py.crypto import verify_envelope_or_raise

    thread = sent_finding["thread_id"]
    headers = auth("provider")
    provider = service("provider")
    presets = core_library["judge_presets"]
    meds = ask(client, provider, headers, thread, presets["Medication"])
    assert meds["hops"] == 0
    assert {"MedicationRequest/syn-medreq-enoxaparin", "Procedure/syn-proc-tka"} <= set(meds["cited_refs"])
    assert "hematoma" in meds["answer"].lower()
    start = monotonic()
    imaging = ask(client, provider, headers, thread, presets["Imaging"])
    assert monotonic() - start <= 14
    assert 0 <= imaging["elapsed_ms"] <= 14000 and imaging["hops"] == 1
    assert imaging["trigger_id"] != meds["trigger_id"]
    backlog = messages(thread)
    question, = [m for m in backlog if m["type"] == "question" and m["sender"]["actor_type"] == "agent"
                 and m["body"]["text"] == presets["Imaging"]]
    answer, = [m for m in backlog if m["type"] == "answer" and m.get("in_reply_to") == question["message_id"]]
    assert question["sender"]["role"] == "ordering_provider"
    assert answer["sender"]["role"] == "radiologist" and answer["body"]["answered_by"] == "agent_proposed"
    assert question["signature"]["kid"] != answer["signature"]["kid"]
    keys = json_response(client.get(service("relay") + "/v1/jwks"))["keys"]
    for msg in (question, answer):
        assert msg["thread_id"] == thread and msg["visibility"]["scope"] == "clinical_only"
        assert msg["sender"]["actor_type"] == "agent"
        key, = [k for k in keys if k["kid"] == msg["signature"]["kid"]]
        verify_envelope_or_raise(msg, key)
    mode = json_response(client.get(provider + "/healthz")).get("demo_mode")
    if mode == "replay":
        miss = client.post(
            f"{provider}/pr/v1/threads/{thread}/ask",
            headers=headers,
            json={"client_request_id": str(uuid4()), "question": "Should we anticoagulate?"},
        )
        assert miss.status_code == 503 and miss.json()["error"]["code"] == "REPLAY_MISS"
    else:
        decision = ask(client, provider, headers, thread, "Should we anticoagulate?")
        assert core_library["treatment_deferral"] in decision["answer"]


@pytest.mark.live
@pytest.mark.parametrize(
    "accession,text,expect_patient,pattern",
    [
        ("SYN-ACC-A001", "patient has a dvt", True, r"dvt|deep vein thrombosis"),
        ("SYN-ACC-B001", "patient has an acute saddle PE", False, r"\bpe\b|pulmonary embolism"),
        ("SYN-ACC-C001", "patient has an indeterminate right adrenal nodule", False, r"adrenal|nodule"),
    ],
)
def test_proactive_natural_finding_phrasings(client, service, repo_root, accession, text, expect_patient, pattern):
    studies = json.loads((repo_root / "data/seed/manifest.json").read_bytes())["studies"]
    study = next(s for s in studies if s["accession_number"] == accession)
    turn = json_response(client.post(
        f"{service('radiologist')}/r/v1/pacs-agent/turn",
        json={
            "study_instance_uid": study["study_instance_uid"],
            "accession": accession,
            "text": text,
            "origin": "typed",
        },
        timeout=60,
    ))
    assert turn["ok"] is True, turn.get("error")
    assert turn["grounding_gate"] == "UNLOCKED"
    assert not turn.get("error")
    dispatches = [a for a in turn.get("proposed_actions") or [] if a.get("kind") == "dispatch_finding"]
    assert len(dispatches) == 1
    proposal = dispatches[0]
    assert proposal["human_confirmation_required"] is True
    assert proposal["notify_provider"] is True
    assert proposal["notify_patient"] is expect_patient
    assert re.search(pattern, proposal["text"], re.I)


@pytest.mark.live
def test_popliteal_images_switches_series_and_plays_cine(client, service, repo_root):
    studies = json.loads((repo_root / "data/seed/manifest.json").read_bytes())["studies"]
    study = next(s for s in studies if s["accession_number"] == "SYN-ACC-A001")
    turn = json_response(client.post(
        f"{service('radiologist')}/r/v1/pacs-agent/turn",
        json={
            "study_instance_uid": study["study_instance_uid"],
            "accession": "SYN-ACC-A001",
            "text": "open right popliteal vein images",
            "origin": "typed",
        },
        timeout=60,
    ))
    assert turn["ok"] is True, turn.get("error")
    assert turn["grounding_gate"] == "UNLOCKED"
    selects = [c for c in turn.get("commands") or [] if c.get("command") == "selectSeries"]
    assert selects, turn.get("commands")
    cine_frames = (turn.get("cine_plan") or {}).get("frames") or []
    assert len(cine_frames) == 104


@pytest.mark.live
@pytest.mark.parametrize("name,prefix", [("provider", "pr"), ("radiologist", "r")])
@pytest.mark.parametrize("caller", [None, "patient"])
def test_private_trace_sse(service, client, thread_id, auth, name, prefix, caller):
    url = f"{service(name)}/{prefix}/v1/threads/{thread_id}/traces"
    headers = {"Accept": "text/event-stream", **(auth(caller) if caller else {})}
    with client.stream("GET", url, params={"stream": 1}, headers=headers) as response:
        assert response.status_code == 403
