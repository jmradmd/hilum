from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from hilum.relay import crypto, db
from hilum.relay.app import app
from hilum.relay.tests.test_relay_core import AGENT, create, login, ok, sessions, tid  # noqa: F401
from hilum.relay.ws import role_page

WARP = "/v1/demo/time-warp"
MISSES = "/v1/demo/near-misses"
OVERRIDE = {"kind": "human_override", "actor_role": "radiologist", "summary": "Human review requested"}


@pytest.mark.parametrize("profile", ["test", "prod"])
def test_demo_journals_hidden_before_authentication(monkeypatch, profile):
    monkeypatch.setenv("APP_PROFILE", profile)
    client = TestClient(app)
    thread_id = str(uuid4())
    for response in (
        client.post(WARP, json={"thread_id": thread_id, "milestone": "+10m"}),
        client.get(f"{WARP}/{thread_id}"),
        client.post(MISSES, json=OVERRIDE),
        client.get(MISSES),
    ):
        assert response.status_code == 404
        assert response.json() == {"detail": "Not found"}


def test_time_warp_signed_triggers_and_narrative_clock(client, sessions, tid, monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "demo")
    doctor, agent = sessions["ordering"], sessions["reader-agent"]
    role = {**AGENT, "side": "clinical"}
    cursor, _ = role_page(None, role)
    jwk, = ok(client.get("/v1/jwks"))["keys"]
    journal, ids = [], []
    for key, label, hint in (
        ("+10m", "+10 min", None),
        ("+5m_snooze", "+5 min snooze", None),
        ("+3h", "+3 hours", "callback_window"),
        ("+6h", "+6 hours", "aware_no_call"),
        ("+24h", "+24 hours", "no_response"),
        ("+48h", "+48 hours", None),
        ("+3h", "+3 hours", "available_now"),
    ):
        body = {"thread_id": tid, "milestone": key}
        if hint:
            body["outcome_hint"] = hint
        response = ok(client.post(WARP, headers=doctor, json=body))
        mid = response["reminder_message_id"]
        row = response["milestones"][-1]
        assert row["created_at"]
        expected = {"milestone": key, "simulated_elapsed_label": label, "outcome_hint": hint, "reminder_message_id": mid}
        assert row == {**expected, "created_at": row["created_at"]}
        journal.append(row)
        assert response == {"thread_id": tid, **expected, "milestones": journal}
        assert mid not in ids
        ids.append(mid)
        cursor, events = role_page(cursor, role)
        event, = events
        envelope = event["envelope"]
        assert event["type"] == "message_emitted" and envelope["message_id"] == mid
        assert envelope["sender"] == {"role": "relay", "actor_type": "system", "participant_id": "hilum-relay"}
        note = f"milestone:{key}" + (f"|outcome:{hint}" if hint else "") + f" -- Simulated {label} elapsed"
        assert envelope["type"] == "status" and envelope["body"] == {"code": "reminder", "note": note}
        assert envelope["visibility"] == {"scope": "clinical_only"}
        crypto.verify(envelope, jwk)

    assert ok(client.get(f"{WARP}/{tid}", headers=agent)) == {"thread_id": tid, "milestones": journal}
    path = f"/v1/threads/{tid}/messages"
    assert [m["envelope"]["message_id"] for m in ok(client.get(path, headers=agent))["messages"]] == ids
    assert ok(client.get(path, headers=sessions["patient-1"]))["messages"] == []
    with db.connect() as c:
        assert db.thread(c, tid)["clock_offset_seconds"] == 0
        assert c.execute(
            """SELECT count(*) AS n FROM demo_milestones d JOIN thread_messages m ON d.reminder_message_id=m.message_id
               WHERE d.thread_id=%s AND d.xmin=m.xmin""", (tid,)
        ).fetchone()["n"] == len(ids)
    assert ok(client.get("/v1/audit/verify", params={"thread_id": tid}))["ok"]


def test_demo_journal_permissions_and_invalid_input(client, sessions, tid, monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "demo")
    warp = {"thread_id": tid, "milestone": "+10m"}
    for headers, status in (({}, 401), (sessions["patient-1"], 403)):
        assert client.get(MISSES, headers=headers).status_code == status
        assert client.post(MISSES, headers=headers, json=OVERRIDE).status_code == status
        assert client.get(f"{WARP}/{tid}", headers=headers).status_code == status
        assert client.post(WARP, headers=headers, json=warp).status_code == status
    outsider = login(client, {**AGENT, "participant_id": "other-radiology-agent"})
    assert client.get(f"{WARP}/{tid}", headers=outsider).status_code == 403
    assert client.post(WARP, headers=outsider, json=warp).status_code == 403
    agent = sessions["reader-agent"]
    for field in ("milestone", "outcome_hint"):
        assert client.post(WARP, headers=agent, json={**warp, field: "unknown"}).status_code == 422
    assert ok(client.get(f"{WARP}/{tid}", headers=agent))["milestones"] == []
    assert ok(client.get(f"/v1/threads/{tid}/messages", headers=agent))["messages"] == []
    assert client.post(MISSES, headers=agent, json={**OVERRIDE, "kind": "unknown"}).status_code == 422
    assert client.post(MISSES, headers=agent, json={**OVERRIDE, "thread_id": str(uuid4())}).status_code == 404
    assert ok(client.get(MISSES, headers=agent))["entries"] == []


def test_near_miss_counts_follow_thread_filter(client, sessions, tid, monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "demo")
    other = create(client, sessions)
    agent, doctor = sessions["reader-agent"], sessions["ordering"]
    bodies = [
        {**OVERRIDE, "thread_id": tid, "kind": "runaway_loop_halted", "hops": 6},
        {**OVERRIDE, "thread_id": tid, "kind": "course_correction"},
        {**OVERRIDE, "thread_id": other},
        OVERRIDE,
    ]
    rows = []
    for body in bodies:
        row = ok(client.post(MISSES, headers=doctor if body["kind"] == "human_override" else agent, json=body))
        assert row["id"] and row["created_at"]
        assert row == {"hops": 0, "thread_id": None, **body, "id": row["id"], "created_at": row["created_at"]}
        rows.append(row)
    for params, halted, overrides, entries in (
        ({}, 1, 2, rows),
        ({"thread_id": tid}, 1, 0, rows[:2]),
        ({"thread_id": other}, 0, 1, rows[2:3]),
    ):
        assert ok(client.get(MISSES, headers=agent, params=params)) == {
            "runaway_loops_halted": halted,
            "human_overrides_logged": overrides,
            "entries": list(reversed(entries)),
        }


def test_existing_thread_survives_startup_migration(client, sessions, tid, monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "demo")
    with db.connect() as c:
        c.execute("DROP TABLE demo_milestones, agent_near_misses")
    db.ensure_schema()
    agent = sessions["reader-agent"]
    journal = ok(client.post(WARP, headers=agent, json={"thread_id": tid, "milestone": "+24h"}))["milestones"]
    entry = ok(client.post(MISSES, headers=agent, json={**OVERRIDE, "thread_id": tid}))
    db.ensure_schema()
    assert ok(client.get(f"{WARP}/{tid}", headers=agent)) == {"thread_id": tid, "milestones": journal}
    assert ok(client.get(MISSES, headers=agent))["entries"] == [entry]
