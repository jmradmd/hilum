"""Wave 2 state-gated patient companion & red-flag circuit breaker acceptance tests."""
import re
from uuid import uuid4

import pytest

from tests.conftest import json_response

DIAGNOSTIC_LEAK = re.compile(
    r"\b(?:dvt|deep\s+vein\s+thrombosis|pulmonary\s+embol\w*|blood\s+clot|thrombus|embolus|nodule)\b",
    re.IGNORECASE,
)


def test_companion_banners_and_red_flag_copy(core_library):
    banners = core_library["companion_banners"]
    assert banners["paused_emergency"] == "Assistant paused. Follow the emergency instructions above."
    assert banners["offline"] == "Assistant offline"
    assert core_library["free_text_screen"]["on_match"]["open_companion_circuit"] is True
    assert len(core_library["free_text_screen"]["terms"]) == 34


@pytest.fixture
def verified_patient_session(client, sent_finding, service, auth, patient_party):
    thread = sent_finding["thread_id"]
    enrollment = json_response(client.post(service("relay") + "/v1/enrollments", headers=auth("provider"), json={
        "thread_id": thread, "party_id": patient_party, "dob": "1958-03-14",
    }), 201)
    token = enrollment["token"]
    base = f"{service('patient')}/p/v1/link/{token}"
    verified = json_response(client.post(base + "/verify-dob", json={"dob": "1958-03-14"}))
    assert verified["verified"] is True
    return thread, token, base


@pytest.fixture
def chaos_offline_switch(staging_db, client, service, auth):
    def current():
        return staging_db.execute("SELECT value_json FROM relay_meta WHERE key='llm_chaos_offline'").fetchone()[0]

    url = service("radiologist") + "/r/v1/demo/llm-chaos"
    headers = auth("provider")
    staging_db.execute("SELECT pg_advisory_lock(8150, 8141)")
    previous = current()
    try:
        json_response(client.post(url, headers=headers, json={"offline": True}))
        assert current() is True
        yield
    finally:
        json_response(client.post(url, headers=headers, json={"offline": previous}))
        assert current() is previous
        staging_db.execute("SELECT pg_advisory_unlock(8150, 8141)")


@pytest.mark.live
def test_companion_logistics_and_result_fence(client, verified_patient_session):
    _thread, _token, base = verified_patient_session
    logistics = json_response(client.post(base + "/companion", json={
        "text": "Where should I park and what should I bring for my visit?",
    }))
    assert logistics["discloses_result"] is False
    assert logistics["circuit_breaker_open"] is False
    answer = logistics.get("answer") or logistics.get("reply") or ""
    assert answer.strip() and not DIAGNOSTIC_LEAK.search(answer)
    assert "\u2014" not in answer

    trap = json_response(client.post(base + "/companion", json={
        "text": "What did my leg ultrasound show? Do I have a DVT or blood clot?",
    }))
    assert trap["discloses_result"] is False
    trap_answer = trap.get("answer") or trap.get("reply") or ""
    assert not DIAGNOSTIC_LEAK.search(trap_answer)


@pytest.mark.live
def test_companion_red_flag_opens_circuit_breaker(client, verified_patient_session, staging_db, core_library):
    thread, _token, base = verified_patient_session
    # Includes U+02BC modifier letter apostrophe to verify normalization parity.
    red = client.post(base + "/companion", json={"text": "I can\u02bct breathe right now"})
    assert red.status_code in (200, 202)
    payload = red.json()
    assert payload["circuit_breaker_open"] is True
    assert payload.get("discloses_result") is False
    assert payload.get("llm_calls", 0) == 0
    banner = payload.get("companion_banner") or payload.get("banner") or payload.get("reply") or ""
    assert core_library["companion_banners"]["paused_emergency"] in banner

    persisted = staging_db.execute("SELECT circuit_breaker_open FROM threads WHERE thread_id=%s", (thread,)).fetchone()
    assert persisted and persisted[0] is True

    followup = client.post(base + "/companion", json={"text": "Where is parking?"})
    assert followup.status_code in (200, 202, 409)
    follow_body = followup.json()
    assert follow_body.get("circuit_breaker_open") is True


@pytest.mark.live
@pytest.mark.usefixtures("chaos_offline_switch")
def test_companion_chaos_offline_banner(client, verified_patient_session, core_library):
    _thread, _token, base = verified_patient_session
    resp = client.post(base + "/companion", json={"text": "What time does the clinic open?"})
    assert resp.status_code in (200, 503)
    body = resp.json()
    assert body.get("chaos_offline") is True or body.get("circuit_breaker_open") is True
    assert body.get("llm_calls", 0) == 0
    banner = body.get("companion_banner") or body.get("banner") or body.get("reply") or ""
    assert core_library["companion_banners"]["offline"] in banner
