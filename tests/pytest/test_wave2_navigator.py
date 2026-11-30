"""Wave 2 4th-party Care Navigator, 7-family Role Arsenal & Patient Advocate acceptance tests."""
import time
from uuid import uuid4

import pytest

from tests.conftest import json_response


@pytest.mark.live
def test_navigator_health_directory_and_arsenal(client, service, auth):
    nav = service("navigator")
    health = json_response(client.get(nav + "/healthz"))
    assert health["ok"] is True

    agents = json_response(client.get(service("relay") + "/v1/directory/agents", headers=auth("provider")))["agents"]
    nav_agents = [a for a in agents if a["role"] == "care_navigator" and a["actor_type"] == "agent"]
    assert len(nav_agents) >= 1
    assert all(not a.get("agent_card", {}).get("may_acknowledge", False) for a in nav_agents)

    arsenal = json_response(client.get(nav + "/nav/v1/arsenal/roles"))
    families = arsenal.get("families") or {}
    serialized = str(arsenal).lower()
    assert "chest_rad_protocoling" not in serialized
    assert "chest rad protocoling" not in serialized
    assert len(families) >= 7
    rad = families.get("radiologist") if isinstance(families, dict) else next(
        (f for f in families if (f.get("family") or f.get("role")) == "radiologist"), None
    )
    assert rad is not None
    rad_text = str(rad).lower()
    assert "protocol" in rad_text
    for sub in ("abdominal", "chest", "neuro", "msk", "ir", "breast"):
        assert sub in rad_text

    spawned = json_response(client.post(nav + "/nav/v1/arsenal/spawn-sandbox", headers=auth("navigator"), json={
        "roles": ["radiologist", "ordering_provider", "care_navigator", "technologist"],
        "sub_harnesses": {"radiologist": "chest", "technologist": "ct"},
        "category": 2,
    }), 201)
    assert spawned["ok"] is True
    assert spawned.get("sandbox_id")


@pytest.mark.live
def test_navigator_handoff_status_and_cat1_gate_isolation(
    client, service, create_thread, auth, action, finding_body, messages, staging_db, patient_party
):
    nav = service("navigator")
    extra = [
        {"role": "care_navigator", "actor_type": "human", "participant_id": "demo-navigator"},
        {"role": "care_navigator", "actor_type": "agent", "participant_id": "navigator-agent"},
    ]
    thread = create_thread(extra=extra)
    json_response(action(thread, "radiologist", "post", type="finding",
                         visibility={"scope": "clinical_only"}, body=finding_body), 202)

    enrollment = json_response(client.post(service("relay") + "/v1/enrollments", headers=auth("provider"), json={
        "thread_id": thread, "party_id": patient_party, "dob": "1958-03-14",
    }), 201)
    plink = f"{service('patient')}/p/v1/link/{enrollment['token']}"
    json_response(client.post(plink + "/verify-dob", json={"dob": "1958-03-14"}))

    # Non-emergency barrier report should wake Care Navigator advocate without raising emergency.
    barrier_resp = client.post(plink + "/answer", json={
        "type": "symptom_report",
        "item_id": "pe.symptom_check",
        "text": "I need a ride to the hospital and I am worried about contrast dye.",
        "idempotency_key": f"nav-barrier-{uuid4().hex}",
    })
    assert barrier_resp.status_code in (200, 202)

    # Trigger Cat 1 escalation to prove navigator exam_completed NEVER closes LIP Cat 1 gate.
    rf = client.post(plink + "/answer", json={
        "item_id": "pe.symptom_check", "selected_option_id": "chest_pain",
        "idempotency_key": f"nav-rf-{uuid4().hex}",
    })
    assert rf.status_code in (200, 202)
    assert staging_db.execute("SELECT cat1_gate_open FROM threads WHERE thread_id=%s", (thread,)).fetchone()[0] is True

    queue = json_response(client.get(nav + "/nav/v1/queue", headers=auth("navigator")))
    assert isinstance(queue.get("items", queue.get("queue")), list)

    accepted = json_response(client.post(
        f"{nav}/nav/v1/threads/{thread}/handoff-accept",
        headers=auth("navigator"),
        json={"note": "Coordinating transport and CT arrival", "client_request_id": str(uuid4())},
    ))
    assert accepted["ok"] is True
    assert accepted.get("may_acknowledge") is False

    for code, expect_scan_complete in (("arrived", False), ("exam_started", False), ("exam_completed", True)):
        st = json_response(client.post(
            f"{nav}/nav/v1/threads/{thread}/status",
            headers=auth("navigator"),
            json={"code": code, "client_request_id": str(uuid4())},
        ))
        assert st["ok"] is True
        assert st["code"] == code
        assert st["may_acknowledge"] is False
        assert bool(st.get("scan_complete_emitted")) is expect_scan_complete

    # Cat 1 gate must STILL be open after exam_completed!
    assert staging_db.execute("SELECT cat1_gate_open FROM threads WHERE thread_id=%s", (thread,)).fetchone()[0] is True

    backlog = messages(thread)
    assert any(m["type"] == "status" and m["body"].get("code") == "exam_completed" for m in backlog)
    # Wait briefly for async navigator advocate proposal if triggered via WS.
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        backlog = messages(thread)
        if any(m["sender"]["role"] == "care_navigator" and m["type"] in ("proposal", "status") for m in backlog):
            break
        time.sleep(0.2)
    assert any(m["sender"]["role"] == "care_navigator" for m in backlog)
