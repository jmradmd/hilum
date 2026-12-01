import json
import re
from datetime import date
from hashlib import sha256
from uuid import uuid4

import httpx
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from hilum.agents.patient import gateway
from hilum.agents.patient.app import SESSION_COOKIE, create_app
from hilum.agents.patient.local import LocalEnrollment
from hilum.relay import crypto, validator

TOKEN = "patient-link-a"
LINK = f"/p/v1/link/{TOKEN}"
DOB = {"dob": "1958-03-14"}
CHECK = gateway.SYMPTOM_CHECK
CONFIRM = gateway.CONFIRM
LIBRARY = gateway.load_question_library()


@pytest.fixture(autouse=True)
def patient_env(monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "demo")
    for name in ("RELAY_URL", "HILUM_DB_URL", "DEMO_SAFE_DIAL", "LLM_CHAOS_OFFLINE", "PUBLIC_PATIENT_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def enrollment():
    return LocalEnrollment(date.fromisoformat(DOB["dob"]), patient_ref="Patient/syn-patient-casea",
                           accession="SYN-ACC-A001")


@pytest.fixture
def patient():
    with TestClient(create_app(local_enrollments={TOKEN: enrollment(), "other-link": enrollment()})) as client:
        yield client


def messages(client):
    return [message["envelope"] for message in client.get(LINK).json()["messages"]]


def test_lockout_after_five_wrong_dates_even_if_next_attempt_is_correct(patient):
    assert patient.get(LINK).json()["authenticated"] is False
    assert patient.post(LINK + "/answer", json={"item_id": CHECK, "selected_option_id": "chest_pain"}).status_code == 401
    for _ in range(4):
        response = patient.post(LINK + "/verify-dob", json={"dob": "1900-01-01"})
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "UNAUTHENTICATED"
    for submitted in ({"dob": "1900-01-01"}, DOB):
        response = patient.post(LINK + "/verify-dob", json=submitted)
        assert response.status_code == 423
        assert response.json() == {"error": {"code": "LOCKED", "message": "Enrollment locked"}}
        assert "set-cookie" not in response.headers


@pytest.mark.parametrize("profile", ["prod", "test", "staging"])
@pytest.mark.parametrize("setting", ["1", "true"])
def test_safe_dial_refuses_startup_outside_demo(profile, setting, monkeypatch):
    monkeypatch.setenv("APP_PROFILE", profile)
    monkeypatch.setenv("DEMO_SAFE_DIAL", setting)
    with pytest.raises(RuntimeError, match="DEMO_SAFE_DIAL=1 is forbidden outside APP_PROFILE=demo"):
        create_app()


@pytest.mark.parametrize(("profile", "setting", "href"), [("demo", "1", None), ("prod", "0", "tel:911")])
def test_health_and_dial_mode(profile, setting, href, monkeypatch):
    monkeypatch.delenv("DEMO_MODE", raising=False)
    monkeypatch.delenv("AGENT_RUNTIME", raising=False)
    monkeypatch.setenv("APP_PROFILE", profile)
    monkeypatch.setenv("DEMO_SAFE_DIAL", setting)
    with TestClient(create_app()) as client:
        assert client.get("/healthz").json() == {
            "ok": True, "service": "patient-gateway", "contract_version": "1.1.0",
            "app_profile": profile, "demo_safe_dial": setting == "1",
            "demo_mode": "live", "agent_runtime": "native",
        }
        link = client.get(LINK).json()
        assert link["emergency_dial_href"] == href
        assert link["active_items"] == {CHECK: LIBRARY["items"][CHECK]}


@pytest.mark.parametrize(("scheme", "secure"), [("http", False), ("https", True)])
def test_cookie_scope_flags_and_explicit_token_binding(scheme, secure, monkeypatch):
    base = f"{scheme}://patient.example"
    monkeypatch.setenv("PUBLIC_PATIENT_BASE_URL", base)
    with TestClient(create_app(local_enrollments={TOKEN: enrollment(), "other-link": enrollment()}),
                    base_url=base) as client:
        response = client.post(LINK + "/verify-dob", json=DOB)
        assert response.status_code == 200
        assert response.json()["discloses_result"] is False
        attributes = response.headers["set-cookie"].split("; ")
        assert {"HttpOnly", "SameSite=lax", f"Path={LINK}"} <= set(attributes)
        assert ("Secure" in attributes) is secure
        assert response.headers["cache-control"] == "no-store"
        session = response.cookies.get(SESSION_COOKIE)
        assert client.get(LINK).json()["authenticated"] is True
        client.cookies.clear()
        headers = {"Authorization": f"Bearer {session}"}
        assert client.get(LINK, headers=headers).json()["authenticated"] is True
        assert client.get("/p/v1/link/other-link", headers=headers).json()["authenticated"] is False
        assert client.post("/p/v1/link/other-link/answer", headers=headers,
                           json={"type": "question", "text": "When should I call?"}).status_code == 401


def test_multiselect_retries_record_each_option_and_one_cat1_safety_net(patient):
    assert patient.post(LINK + "/verify-dob", json=DOB).status_code == 200
    submission = {"item_id": CHECK, "selected_option_ids": ["chest_pain", "difficulty_breathing", "chest_pain"],
                  "idempotency_key": "patient-submit-1"}
    first = patient.post(LINK + "/answer", json=submission)
    assert first.status_code == 202
    assert first.json()["emergency"] and first.json()["circuit_breaker_open"]
    assert first.json()["safety_net"] == LIBRARY["items"][gateway.EMERGENCY]
    assert first.json()["companion_banner"] == LIBRARY["companion_banners"]["paused_emergency"]
    assert first.json()["ems_summary_card"]["care_team_alert_receipt"] == "Care team alerted"
    assert first.json()["ems_summary_card"]["patient_reported_symptoms"] == "Reporting chest pain, difficulty breathing"
    duplicate = patient.post(LINK + "/answer", json=submission).json()
    assert len(duplicate["receipts"]) == 2
    assert all(receipt["duplicate"] for receipt in duplicate["receipts"])
    row = messages(patient)
    answers = [message for message in row if message["type"] == "answer"]
    assert [message["idempotency_key"] for message in answers] == [
        "patient-submit-1:chest_pain", "patient-submit-1:difficulty_breathing",
    ]
    safety, = [message for message in row if message["type"] == "safety_net"]
    assert safety["body"]["trigger_message_id"] == answers[0]["message_id"]
    assert safety["body"]["superseded_category"] == 2
    assert patient.get(LINK).json()["emergency_triggered"] is True
    for message in row:
        validator.validate("thread-message", message)


@pytest.mark.parametrize("kind", ["question", "symptom_report"])
def test_free_text_pauses_and_negative_confirm_retains_review(patient, kind):
    patient.post(LINK + "/verify-dob", json=DOB)
    response = patient.post(LINK + "/answer", json={"type": kind, "text": "I do NOT have ｃｈｅｓｔ \u2014 PAIN."})
    assert response.status_code == 202
    result = response.json()
    assert result["circuit_breaker_open"] is True
    assert result["emergency"] is False
    assert result["matched_terms"] == ["chest pain"]
    assert result["confirm_item"] == LIBRARY["items"][CONFIRM]
    assert patient.get(LINK).json()["active_items"][CONFIRM] == LIBRARY["items"][CONFIRM]
    followup = patient.post(LINK + "/answer", json={"item_id": CONFIRM, "selected_option_id": "no"})
    assert followup.json()["after_text"] == LIBRARY["items"][CONFIRM]["after_text"]["no"]
    assert followup.json()["keep_clinician_review_timer"] is True
    assert followup.json()["circuit_breaker_open"] is True
    assert CONFIRM not in patient.get(LINK).json()["active_items"]
    assert [message["type"] for message in messages(patient)] == ["symptom_report", "question", "answer"]


def test_positive_confirmation_escalates(patient):
    patient.post(LINK + "/verify-dob", json=DOB)
    patient.post(LINK + "/answer", json={"type": "question", "text": "Gasping"})
    result = patient.post(LINK + "/answer", json={"item_id": CONFIRM, "selected_option_id": "yes"}).json()
    assert result["emergency"] is True


def test_chaos_offline_can_clear_without_clearing_an_emergency(patient, monkeypatch):
    patient.post(LINK + "/verify-dob", json=DOB)
    monkeypatch.setenv("LLM_CHAOS_OFFLINE", "1")
    offline = patient.get(LINK).json()
    assert offline["circuit_breaker_open"] is True
    assert offline["companion_banner"] == LIBRARY["companion_banners"]["offline"]
    report = patient.post(LINK + "/answer", json={"type": "symptom_report", "text": "My toe is sore."})
    assert report.json()["possible_red_flag"] is False
    assert report.json()["companion_banner"] == LIBRARY["companion_banners"]["offline"]
    assert messages(patient)[0]["body"] == {"text": "My toe is sore.", "possible_red_flag": False}
    monkeypatch.setenv("LLM_CHAOS_OFFLINE", "0")
    assert patient.get(LINK).json()["circuit_breaker_open"] is False
    assert patient.post(LINK + "/answer", json={"item_id": CHECK, "selected_option_id": "fainting"}).status_code == 202
    assert patient.get(LINK).json()["circuit_breaker_open"] is True


def test_production_relay_adapter_uses_verified_session_and_screened_actions(monkeypatch):
    thread_id = str(uuid4())
    enrollment_id = str(uuid4())
    jwt = crypto.issue_session(Ed25519PrivateKey.generate(), "relay-test", {
        "side": "patient", "role": "patient", "method": "link+dob", "actor_type": "human",
        "participant_id": "pat-a", "enrollment_id": enrollment_id, "thread_id": thread_id,
    })
    actions = []
    database = {"opened": False, "offline": True, "writes": 0, "history_available": True}

    class SafetyConnection:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def execute(self, query, parameters):
            if "UPDATE threads" in query:
                assert parameters == (thread_id,)
                database["opened"] = True
                database["writes"] += 1
            else:
                assert "FROM enrollments" in query and "llm_chaos_offline" in query
                eid, tid, participant, token_hash = parameters
                assert (str(tid), str(eid), participant) == (thread_id, enrollment_id, "pat-a")
                self.matched = token_hash == sha256(TOKEN.encode()).hexdigest()
            return self

        async def fetchone(self):
            return (database["opened"], database["offline"]) if self.matched else None

    async def connect(_dsn, *, connect_timeout):
        assert connect_timeout == 3
        return SafetyConnection()

    def relay(request):
        path = request.url.path
        if path == "/v1/enrollments/session":
            assert request.content == b'{"token":"patient-link-a","dob":"1958-03-14"}'
            return httpx.Response(200, json={"token": jwt, "thread_id": thread_id})
        assert request.headers["authorization"] == f"Bearer {jwt}"
        if path == f"/v1/threads/{thread_id}":
            return httpx.Response(200, json={"thread_id": thread_id, "patient_ref": "Patient/syn-patient-casea",
                                            "accession": "SYN-ACC-A001"})
        if path == f"/v1/threads/{thread_id}/messages":
            assert request.url.params["view"] == "patient"
            if not database["history_available"]:
                assert database["opened"] and actions[-1]["body"]["possible_red_flag"]
                return httpx.Response(503)
            return httpx.Response(200, json={"messages": []})
        assert path == "/v1/human/actions"
        action = json.loads(request.content)
        if action["body"].get("possible_red_flag") or action["body"].get("red_flag"):
            assert database["opened"], "The shared breaker must open before the relay POST"
        actions.append(action)
        return httpx.Response(202, json={"message_id": str(uuid4())})

    monkeypatch.setenv("APP_PROFILE", "prod")
    monkeypatch.setenv("HILUM_DB_URL", "postgresql:///test")
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", connect)
    with TestClient(create_app(relay_transport=httpx.MockTransport(relay))) as client:
        assert client.post(LINK + "/verify-dob", json=DOB).status_code == 200
        assert client.get(LINK).json()["companion_banner"] == LIBRARY["companion_banners"]["offline"]
        assert client.get("/p/v1/link/other-link", headers={
            "Authorization": f"Bearer {jwt}",
        }).json()["authenticated"] is False
        for submission in (
            {"type": "question", "text": "Do I need a ride?"},
            {"type": "question", "text": "I am not gasping"},
            {"type": "symptom_report", "text": "My toe is sore"},
            {"item_id": CHECK, "selected_option_ids": ["fainting", "racing_heart"], "idempotency_key": "patient-submit-2"},
        ):
            assert client.post(LINK + "/answer", json=submission).status_code == 202
        assert database["writes"] == 2
        database.update(opened=False, history_available=False)
        red = client.post(LINK + "/companion", json={"text": "I am having new chest pain"})
        assert red.status_code == 200 and red.json()["llm_calls"] == 0
        assert red.json()["circuit_breaker_open"] and red.json()["care_team_alerted"]
        assert red.json()["confirm_item"] == LIBRARY["items"][CONFIRM]
        assert database["writes"] == 3

    assert [action["type"] for action in actions] == [
        "question", "symptom_report", "symptom_report", "answer", "answer", "symptom_report",
    ]
    assert actions[1]["body"] == {"text": "I am not gasping", "possible_red_flag": True, "matched_terms": ["gasping"]}
    assert actions[2]["body"] == {"text": "My toe is sore", "possible_red_flag": False}
    assert [action["idempotency_key"] for action in actions[3:5]] == [
        "patient-submit-2:fainting", "patient-submit-2:racing_heart",
    ]
    assert all(action["thread_id"] == thread_id and action["action"] == "post" and
               action["visibility"] == {"scope": "all_participants"} for action in actions)


def test_demo_active_checkin_returns_404_in_prod(monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "prod")
    with TestClient(create_app()) as client:
        response = client.post("/p/v1/demo/active-checkin")
        assert response.status_code == 404
        assert response.json() == {"error": {"code": "NOT_FOUND", "message": "Not found"}}
        assert "set-cookie" not in response.headers
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "no-referrer"


def test_demo_active_checkin_local_mode_sets_scoped_cookie_and_allows_immediate_answer(patient):
    response = patient.post("/p/v1/demo/active-checkin")
    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["verified"] is True
    assert payload["authenticated"] is True
    assert payload["discloses_result"] is False
    token = payload["token"]
    assert isinstance(token, str) and token
    assert payload["items"] == {CHECK: LIBRARY["items"][CHECK]}
    assert payload["active_items"] == {CHECK: LIBRARY["items"][CHECK]}
    assert payload["ems_summary_card"]["age_sex"] == "68F"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    attributes = response.headers["set-cookie"].split("; ")
    assert {"HttpOnly", "SameSite=lax", f"Path=/p/v1/link/{token}"} <= set(attributes)

    answer = patient.post(
        f"/p/v1/link/{token}/answer",
        json={"item_id": CHECK, "selected_option_id": "chest_pain", "idempotency_key": "demo-active-submit-1"},
    )
    assert answer.status_code == 202
    assert answer.json()["emergency"] is True
    assert answer.json()["circuit_breaker_open"] is True
    assert answer.json()["discloses_result"] is False


def test_demo_active_checkin_empty_local_store_creates_demo_active_enrollment():
    with TestClient(create_app(local_enrollments={})) as client:
        response = client.post("/p/v1/demo/active-checkin")
        assert response.status_code == 200
        payload = response.json()
        assert payload["token"] == "demo-active"
        assert payload["verified"] is True
        assert payload["discloses_result"] is False
        follow = client.post(
            "/p/v1/link/demo-active/answer",
            json={"item_id": CHECK, "selected_option_id": "none", "idempotency_key": "demo-empty-submit-1"},
        )
        assert follow.status_code == 202
        assert follow.json()["ok"] is True


def test_standalone_demo_checkins_bind_patient_accession_and_dob():
    wrong_dob = LocalEnrollment(date(1958, 3, 14), patient_ref="Patient/syn-patient-casec", accession="SYN-ACC-C001")
    prior = LocalEnrollment(date(1963, 5, 16), patient_ref="Patient/syn-patient-cased", accession="SYN-ACC-D001")
    records = {TOKEN: enrollment(), "wrong-dob": wrong_dob, "prior": prior}
    with TestClient(create_app(local_enrollments=records)) as client:
        threads = set()
        for case, age, dob in (("a", "68F", "1958-03-14"), ("b", "61M", "1965-03-24"),
                               ("c", "54F", "1972-11-02"), ("d", "63M", "1963-05-16")):
            path = f"/p/v1/demo/active-checkin?case={case}"
            response = client.post(path)
            assert response.status_code == 200
            data = response.json()
            assert data["thread_id"] not in threads | {wrong_dob.thread_id, prior.thread_id}
            threads.add(data["thread_id"])
            assert data["ems_summary_card"]["age_sex"] == age
            assert client.post(f"/p/v1/link/{data['token']}/verify-dob", json={"dob": dob}).status_code == 200
            assert client.post(path).json()["thread_id"] == data["thread_id"]


@pytest.mark.parametrize(("status", "code", "reason"), [
    (401, "UNAUTHENTICATED", "Invalid session"), (403, "NOT_PERMITTED", "Thread access denied"),
])
def test_demo_checkin_does_not_retry_other_authorization_failures(status, code, reason):
    def relay(request):
        if request.url.path == "/v1/dev/login":
            return httpx.Response(200, json={"token": "demo-session"})
        if request.url.path == "/v1/threads":
            assert request.method == "GET"
            return httpx.Response(200, json={"threads": [{
                "thread_id": str(uuid4()), "accession": "SYN-ACC-D002", "patient_ref": "Patient/syn-patient-cased",
                "state": "OPENED", "participants": [{"role": "patient", "actor_type": "human", "participant_id": "pat-d"}],
            }]})
        assert request.url.path == "/v1/enrollments"
        return httpx.Response(status, json={"error": {"code": code, "message": reason}})

    with TestClient(create_app(relay_transport=httpx.MockTransport(relay))) as client:
        response = client.post("/p/v1/demo/active-checkin?case=d")
        assert response.status_code == 401 and "set-cookie" not in response.headers


@pytest.mark.parametrize(("collision", "pin_existing"), [(False, False), (True, False), (True, True)])
def test_demo_active_checkin_live_relay_reuses_newest_open_thread_and_cold_starts(collision, pin_existing):
    key = Ed25519PrivateKey.generate()
    existing_thread_id = str(uuid4())
    other_thread_id = str(uuid4())
    closed_thread_id = str(uuid4())
    created_thread_id = str(uuid4())
    enrollment_id = str(uuid4())
    clinical_jwt = "clinical-demo-jwt"
    enrolled_token = "live-demo-tok-1"

    def make_patient_jwt(tid, pid):
        return crypto.issue_session(key, "relay-test", {
            "side": "patient", "role": "patient", "method": "link+dob", "actor_type": "human",
            "participant_id": pid, "enrollment_id": enrollment_id, "thread_id": tid,
        })

    # Scenario 1: Existing open Case A thread is selected over CLOSED and older threads.
    calls = []
    attempted = []
    other_thread = {
        "thread_id": other_thread_id, "state": "OPENED", "patient_ref": "Patient/syn-patient-casea",
        "accession": "SYN-ACC-A001", "updated_at": "2026-11-30T14:30:00Z" if collision else "2026-11-29T11:00:00Z",
        "participants": [{"participant_id": "pat-casea", "actor_type": "human", "role": "patient"}],
    }
    inactive = {"error": {"code": "NOT_PERMITTED", "message": "Patient consent is inactive for this thread"}}

    def relay_existing(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/v1/dev/login":
            body = json.loads(request.content)
            assert body["participant_id"] == "demo-provider"
            assert body["role"] == "ordering_provider"
            return httpx.Response(200, json={"token": clinical_jwt, "token_type": "Bearer"})
        if request.url.path == "/v1/threads" and request.method == "GET":
            assert request.url.params["accession"] == "SYN-ACC-A001"
            assert request.headers["authorization"] == f"Bearer {clinical_jwt}"
            return httpx.Response(200, json={"threads": [
                other_thread,
                {
                    "thread_id": closed_thread_id, "state": "CLOSED", "patient_ref": "Patient/syn-patient-casea",
                    "accession": "SYN-ACC-A001", "updated_at": "2026-11-30T15:00:00Z", "participants": [],
                },
                {
                    "thread_id": existing_thread_id, "state": "OPENED", "patient_ref": "Patient/syn-patient-casea",
                    "accession": "SYN-ACC-A001", "updated_at": "2026-11-30T14:00:00Z",
                    "participants": [{"participant_id": "pat-casea", "actor_type": "human", "role": "patient"}],
                },
            ]})
        if request.url.path == "/v1/enrollments":
            body = json.loads(request.content)
            attempted.append(body["thread_id"])
            if body["thread_id"] == other_thread_id:
                assert collision and body["party_id"] == "pat-casea"
                return httpx.Response(403, json=inactive)
            assert body == {"thread_id": existing_thread_id, "party_id": "pat-casea", "dob": "1958-03-14"}
            return httpx.Response(201, json={"enrollment_id": enrollment_id, "thread_id": existing_thread_id,
                                             "party_id": "pat-casea", "token": enrolled_token})
        if request.url.path == "/v1/enrollments/session":
            assert json.loads(request.content) == {"token": enrolled_token, "dob": "1958-03-14"}
            return httpx.Response(200, json={"token": make_patient_jwt(existing_thread_id, "pat-casea"),
                                             "thread_id": existing_thread_id})
        if request.url.path == f"/v1/threads/{existing_thread_id}":
            return httpx.Response(200, json={"thread_id": existing_thread_id,
                                             "patient_ref": "Patient/syn-patient-casea", "accession": "SYN-ACC-A001"})
        if request.url.path == f"/v1/threads/{existing_thread_id}/messages":
            return httpx.Response(200, json={"messages": []})
        if request.url.path == "/v1/human/actions":
            return httpx.Response(202, json={"message_id": str(uuid4())})
        raise AssertionError(f"Unexpected relay request: {request.method} {request.url}")

    with TestClient(create_app(relay_transport=httpx.MockTransport(relay_existing))) as client:
        res = client.post("/p/v1/demo/active-checkin", params={"thread_id": existing_thread_id} if pin_existing else {})
        assert res.status_code == 200
        data = res.json()
        assert data["ok"] is True and data["token"] == enrolled_token and data["thread_id"] == existing_thread_id
        assert data["discloses_result"] is False
        assert f"Path=/p/v1/link/{enrolled_token}" in res.headers["set-cookie"]
        ans = client.post(f"/p/v1/link/{enrolled_token}/answer",
                          json={"item_id": CHECK, "selected_option_id": "chest_pain"})
        assert ans.status_code == 202
    assert ("POST", "/v1/threads") not in calls
    expected_retries = [other_thread_id] if collision and not pin_existing else []
    assert attempted == [*expected_retries, existing_thread_id]

    # No eligible thread: create an isolated patient instead of reusing the conflicting consent.
    created_payloads = []
    cold_attempts = []

    def relay_cold_start(request):
        if request.url.path == "/v1/dev/login":
            return httpx.Response(200, json={"token": clinical_jwt, "token_type": "Bearer"})
        if request.url.path == "/v1/threads" and request.method == "GET":
            return httpx.Response(200, json={"threads": [other_thread] if collision else []})
        if request.url.path == "/v1/threads" and request.method == "POST":
            body = json.loads(request.content)
            created_payloads.append(body)
            return httpx.Response(201, json={**body, "thread_id": created_thread_id, "state": "CREATED"})
        if request.url.path == "/v1/enrollments":
            body = json.loads(request.content)
            cold_attempts.append(body["thread_id"])
            if body["thread_id"] == other_thread_id:
                assert body["party_id"] == "pat-casea"
                return httpx.Response(403, json=inactive)
            party, = [p["participant_id"] for p in created_payloads[0]["participants"] if p["role"] == "patient"]
            assert re.fullmatch(r"pat-a-[0-9a-f]{8}", party)
            assert body == {"thread_id": created_thread_id, "party_id": party, "dob": "1958-03-14"}
            return httpx.Response(201, json={"enrollment_id": enrollment_id, "thread_id": created_thread_id,
                                             "party_id": party, "token": "cold-tok"})
        if request.url.path == "/v1/enrollments/session":
            party, = [p["participant_id"] for p in created_payloads[0]["participants"] if p["role"] == "patient"]
            return httpx.Response(200, json={"token": make_patient_jwt(created_thread_id, party),
                                             "thread_id": created_thread_id})
        if request.url.path == f"/v1/threads/{created_thread_id}":
            return httpx.Response(200, json={"thread_id": created_thread_id,
                                             "patient_ref": "Patient/syn-patient-casea", "accession": "SYN-ACC-A001"})
        if request.url.path == f"/v1/threads/{created_thread_id}/messages":
            return httpx.Response(200, json={"messages": []})
        raise AssertionError(f"Unexpected relay request: {request.method} {request.url}")

    with TestClient(create_app(relay_transport=httpx.MockTransport(relay_cold_start))) as client:
        res = client.post("/p/v1/demo/active-checkin")
        assert res.status_code == 200
        assert res.json()["token"] == "cold-tok"
        assert res.json()["thread_id"] == created_thread_id
    assert len(created_payloads) == 1
    assert created_payloads[0]["scenario_id"] == "hero.dvt-pe"
    assert created_payloads[0]["category"] == 2
    roles = {(p["role"], p["actor_type"]) for p in created_payloads[0]["participants"]}
    assert ("technologist", "agent") in roles and ("covering_provider", "human") in roles
    assert cold_attempts == ([other_thread_id] if collision else []) + [created_thread_id]


def test_verify_dob_rejects_extra_fields(patient):
    res = patient.post(LINK + "/verify-dob", json={"dob": "1958-03-14", "unexpected": True})
    assert res.status_code == 422
    assert res.json() == {"error": {"code": "INVALID_REQUEST", "message": "Invalid patient request"}}


def test_demo_active_checkin_explicit_clinical_only_thread_id_returns_409_no_fork():
    clinical_tid = str(uuid4())
    other_tid = str(uuid4())
    created = []

    def relay(request):
        if request.url.path == "/v1/dev/login":
            return httpx.Response(200, json={"token": "clin-jwt"})
        if request.url.path == "/v1/threads" and request.method == "GET":
            return httpx.Response(200, json={"threads": [
                {
                    "thread_id": clinical_tid, "state": "OPENED", "patient_ref": "Patient/syn-patient-caseb",
                    "accession": "SYN-ACC-B001", "updated_at": "2026-12-01T00:00:00Z",
                    "participants": [{"participant_id": "demo-radiologist", "actor_type": "human", "role": "radiologist"}],
                },
                {
                    "thread_id": other_tid, "state": "OPENED", "patient_ref": "Patient/syn-patient-caseb",
                    "accession": "SYN-ACC-B001", "updated_at": "2026-11-30T00:00:00Z",
                    "participants": [{"participant_id": "pat-old", "actor_type": "human", "role": "patient"}],
                },
            ]})
        if request.url.path == "/v1/threads" and request.method == "POST":
            created.append(json.loads(request.content))
            return httpx.Response(201, json={"thread_id": str(uuid4()), "state": "CREATED"})
        raise AssertionError(f"Unexpected relay request: {request.method} {request.url}")

    with TestClient(create_app(relay_transport=httpx.MockTransport(relay))) as client:
        res = client.post("/p/v1/demo/active-checkin", params={"case": "b", "thread_id": clinical_tid})
        assert res.status_code == 409
        assert res.json()["error"]["code"] == "NOT_ENROLLED"
        assert "set-cookie" not in res.headers
    assert created == []


def test_demo_active_checkin_local_explicit_unknown_thread_id_returns_409_no_fork():
    with TestClient(create_app(local_enrollments={TOKEN: enrollment()})) as client:
        res = client.post("/p/v1/demo/active-checkin", params={"case": "a", "thread_id": str(uuid4())})
        assert res.status_code == 409
        assert res.json()["error"]["code"] == "NOT_ENROLLED"


def test_demo_active_checkin_case_d_uses_category_2():
    created = []

    def relay(request):
        if request.url.path == "/v1/dev/login":
            return httpx.Response(200, json={"token": "clin-jwt"})
        if request.url.path == "/v1/threads" and request.method == "GET":
            return httpx.Response(200, json={"threads": []})
        if request.url.path == "/v1/threads" and request.method == "POST":
            created.append(json.loads(request.content))
            return httpx.Response(403, json={"error": {"code": "STOP", "message": "stop"}})
        raise AssertionError(f"Unexpected relay request: {request.method} {request.url}")

    with TestClient(create_app(relay_transport=httpx.MockTransport(relay))) as client:
        client.post("/p/v1/demo/active-checkin?case=d")
    assert len(created) == 1
    assert created[0]["category"] == 2
    assert created[0]["accession"] == "SYN-ACC-D002"


def test_demo_active_checkin_blocks_non_loopback_without_pin_and_rate_limits(monkeypatch):
    monkeypatch.setenv("PATIENT_DEMO_PIN", "stage-pin-99")
    monkeypatch.setenv("PATIENT_CHECKIN_RATE_LIMIT", "2")
    monkeypatch.setenv("PATIENT_CHECKIN_GLOBAL_RATE_LIMIT", "10")
    with TestClient(create_app(local_enrollments={TOKEN: enrollment()})) as client:
        # Non-loopback client with no PIN gets 403
        blocked = client.post("/p/v1/demo/active-checkin", headers={"X-Real-IP": "192.168.1.42"})
        assert blocked.status_code == 403
        assert blocked.json()["error"]["code"] == "FORBIDDEN"

        # Non-loopback client with wrong PIN gets 403
        wrong = client.post("/p/v1/demo/active-checkin",
                            headers={"X-Real-IP": "192.168.1.42", "X-Patient-Demo-Pin": "wrong"})
        assert wrong.status_code == 403

        # Valid PIN succeeds up to rate limit, then 429
        ok1 = client.post("/p/v1/demo/active-checkin",
                          headers={"X-Real-IP": "192.168.1.42", "X-Patient-Demo-Pin": "stage-pin-99"})
        ok2 = client.post("/p/v1/demo/active-checkin?pin=stage-pin-99", headers={"X-Real-IP": "192.168.1.42"})
        limited = client.post("/p/v1/demo/active-checkin?pin=stage-pin-99", headers={"X-Real-IP": "192.168.1.42"})
        assert ok1.status_code == 200 and ok2.status_code == 200
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "RATE_LIMITED"


def test_demo_active_checkin_allows_docker_bridge_gateway_only_when_loopback_bound(monkeypatch):
    from hilum.agents.patient import app as patient_app

    monkeypatch.delenv("PATIENT_DEMO_PIN", raising=False)
    monkeypatch.setenv("PATIENT_BIND", "127.0.0.1")
    monkeypatch.setenv("OPENPACS_BIND", "127.0.0.1")
    monkeypatch.setattr(patient_app, "_docker_bridge_gateways", lambda: {"192.168.158.1"})

    with TestClient(create_app(local_enrollments={TOKEN: enrollment()})) as client:
        # Arbitrary LAN IP still fails closed even without PATIENT_DEMO_PIN
        lan = client.post("/p/v1/demo/active-checkin", headers={"X-Real-IP": "192.168.1.42"})
        assert lan.status_code == 403

        # Docker bridge gateway succeeds when host ports are loopback-bound and no PIN is set
        gw_ok = client.post("/p/v1/demo/active-checkin", headers={"X-Real-IP": "192.168.158.1"})
        assert gw_ok.status_code == 200

        # When PATIENT_BIND=0.0.0.0, even the Docker bridge gateway requires PATIENT_DEMO_PIN
        monkeypatch.setenv("PATIENT_BIND", "0.0.0.0")
        gw_lan_blocked = client.post("/p/v1/demo/active-checkin", headers={"X-Real-IP": "192.168.158.1"})
        assert gw_lan_blocked.status_code == 403


async def test_g4_7_trusted_proxy_allows_bridge_gateway_and_rejects_spoofed_rfc1918_peer(monkeypatch):
    from hilum.agents.patient import app as patient_app

    monkeypatch.delenv("PATIENT_DEMO_PIN", raising=False)
    monkeypatch.delenv("PATIENT_TRUSTED_PROXIES", raising=False)
    monkeypatch.setenv("PATIENT_BIND", "127.0.0.1")
    monkeypatch.setenv("OPENPACS_BIND", "127.0.0.1")
    monkeypatch.setattr(patient_app, "_docker_bridge_gateways", lambda: {"192.168.158.1"})
    monkeypatch.setattr(patient_app, "_docker_patient_app_ips", lambda: {"192.168.158.5"})

    app_instance = create_app(local_enrollments={TOKEN: enrollment()})

    # Positive (G4-7): trusted patient-app proxy forwarding Docker bridge gateway with empty PIN -> 200
    trusted_transport = httpx.ASGITransport(app=app_instance, client=("192.168.158.5", 54321))
    async with httpx.AsyncClient(transport=trusted_transport, base_url="http://patient-gateway:8140") as proxy_client:
        ok = await proxy_client.post("/p/v1/demo/active-checkin", headers={"X-Real-IP": "192.168.158.1"})
        assert ok.status_code == 200

    # Negative (G4-7): non-proxy RFC1918 peer spoofing X-Real-IP: 127.0.0.1 -> 403 FORBIDDEN (empty PIN & set PIN)
    spoof_transport = httpx.ASGITransport(app=app_instance, client=("192.168.1.50", 54321))
    async with httpx.AsyncClient(transport=spoof_transport, base_url="http://patient-gateway:8140") as attacker:
        blocked_no_pin = await attacker.post(
            "/p/v1/demo/active-checkin",
            headers={"X-Real-IP": "127.0.0.1", "X-Forwarded-For": "127.0.0.1"},
        )
        assert blocked_no_pin.status_code == 403
        assert blocked_no_pin.json()["error"]["code"] == "FORBIDDEN"

        monkeypatch.setenv("PATIENT_DEMO_PIN", "stage-pin-99")
        blocked_with_pin = await attacker.post(
            "/p/v1/demo/active-checkin",
            headers={"X-Real-IP": "127.0.0.1", "X-Forwarded-For": "127.0.0.1"},
        )
        assert blocked_with_pin.status_code == 403
        assert blocked_with_pin.json()["error"]["code"] == "FORBIDDEN"


def test_companion_rate_limit_degrades_to_200_deterministic_without_throttling_red_flags(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "live")
    monkeypatch.delenv("AGENT_RUNTIME", raising=False)
    monkeypatch.setenv("PATIENT_COMPANION_RATE_LIMIT", "2")
    monkeypatch.setenv("PATIENT_COMPANION_GLOBAL_RATE_LIMIT", "10")
    model_calls = 0

    async def fake_model(_q):
        nonlocal model_calls
        model_calls += 1
        return "transport"

    with TestClient(create_app(local_enrollments={TOKEN: enrollment()}, companion_model_caller=fake_model)) as client:
        assert client.post(LINK + "/verify-dob", json={"dob": "1958-03-14"}).status_code == 200
        for _ in range(4):
            resp = client.post(LINK + "/companion", json={"text": "Where should I park?"})
            assert resp.status_code == 200
            assert resp.json()["discloses_result"] is False
        assert model_calls == 2

        # Red-flag input MUST still screen and open the circuit breaker immediately even after rate limit!
        red = client.post(LINK + "/companion", json={"text": "I am having sudden chest pain right now"})
        assert red.status_code == 200
        body = red.json()
        assert body["possible_red_flag"] is True
        assert body["circuit_breaker_open"] is True
        assert body["llm_calls"] == 0
        assert body["confirm_item"] is not None


def test_link_fields_report_replay_when_agent_runtime_is_replay(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "live")
    monkeypatch.setenv("AGENT_RUNTIME", "replay")
    with TestClient(create_app(local_enrollments={TOKEN: enrollment()})) as client:
        res = client.get(LINK)
        assert res.status_code == 200
        assert res.json()["demo_mode"] == "replay"
