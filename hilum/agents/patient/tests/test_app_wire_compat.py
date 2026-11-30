"""Wire-compatibility tests matching apps/patient OutboxQueue, App.tsx, gateway.ts, and CheckIn.tsx."""

from datetime import date

import pytest
from fastapi.testclient import TestClient

from hilum.agents.patient import gateway
from hilum.agents.patient.app import create_app
from hilum.agents.patient.local import LocalEnrollment

TOKEN = "compat-token-a"
LINK = f"/p/v1/link/{TOKEN}"
DOB = {"dob": "1958-03-14"}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "demo")
    monkeypatch.setenv("DEMO_MODE", "live")
    monkeypatch.setenv("DEMO_SAFE_DIAL", "1")
    for key in ("RELAY_URL", "HILUM_DB_URL", "LLM_CHAOS_OFFLINE", "PUBLIC_PATIENT_BASE_URL"):
        monkeypatch.delenv(key, raising=False)


def _client():
    enrollment = LocalEnrollment(
        date(1958, 3, 14),
        patient_ref="Patient/syn-patient-casea",
        accession="SYN-ACC-A001",
    )
    return TestClient(create_app(local_enrollments={TOKEN: enrollment}))


def test_outbox_queue_payloads_accepted_and_server_authoritative():
    with _client() as client:
        unauth = client.get(LINK).json()
        assert unauth["authenticated"] is False
        assert unauth["verified"] is False
        assert unauth["demo_mode"] == "live"
        assert unauth["chaos_offline"] is False

        verified = client.post(LINK + "/verify-dob", json=DOB).json()
        assert verified["verified"] is True
        assert verified["authenticated"] is True
        assert verified["emergency_now"] is False
        assert verified["selected_option_ids"] == []

        # OutboxQueue sends red_flag alongside selected_option_id; spoofed false must not bypass server rule.
        resp = client.post(
            LINK + "/answer",
            json={
                "item_id": "pe.symptom_check",
                "selected_option_id": "chest_pain",
                "red_flag": False,
                "idempotency_key": f"pat:{TOKEN}:pe.symptom_check:chest_pain",
            },
        )
        assert resp.status_code == 202
        data = resp.json()
        assert data["emergency"] is True
        assert data["emergency_now"] is True
        assert data["care_team_alerted"] is True
        assert data["selected_option_ids"] == ["chest_pain"]
        assert data["circuit_breaker_open"] is True

        # Reloading GET /p/v1/link/{token} or re-verifying DOB preserves verified=True, emergency_now=True,
        # safety_net.item_id, selected_option_ids, and top-level envelope fields for apps/patient/src/gateway.ts.
        reloaded = client.get(LINK).json()
        assert reloaded["verified"] is True
        assert reloaded["emergency_now"] is True
        assert reloaded["safety_net"]["item_id"] == "sn.emergency_now"
        assert reloaded["selected_option_ids"] == ["chest_pain"]
        assert any(m["type"] == "safety_net" and m["body"]["item_id"] == "sn.emergency_now" for m in reloaded["messages"])

        reverified = client.post(LINK + "/verify-dob", json=DOB).json()
        assert reverified["verified"] is True
        assert reverified["emergency_now"] is True
        assert reverified["safety_net"]["item_id"] == "sn.emergency_now"


def test_outbox_queue_free_text_report_fields_accepted_and_screened_server_side():
    with _client() as client:
        assert client.post(LINK + "/verify-dob", json=DOB).status_code == 200
        resp = client.post(
            LINK + "/answer",
            json={
                "item_id": "pe.symptom_check",
                "type": "symptom_report",
                "text": "I feel dizzy standing up",
                "possible_red_flag": False,
                "matched_terms": [],
                "idempotency_key": f"pat:{TOKEN}:pe.symptom_check:abc123",
            },
        )
        assert resp.status_code == 202
        body = resp.json()
        assert body["possible_red_flag"] is True
        assert body["matched_terms"] == ["dizzy"]
        assert body["circuit_breaker_open"] is True
        assert body["confirm_item"] == gateway.get_confirm_item()
