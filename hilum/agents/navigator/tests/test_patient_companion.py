# SPDX-License-Identifier: Apache-2.0
"""Offline Spec-TDD tests for the State-Gated Patient Companion & patient gateway hardening."""

import ast
from datetime import date
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hilum.agents.patient import app as patient_app_mod, companion, gateway
from hilum.agents.patient.local import LocalEnrollment
from hilum.relay import crypto

TOKEN = "synthetic-link-token-for-companion-test"
LINK = f"/p/v1/link/{TOKEN}"
DOB = {"dob": "1957-08-14"}
FORBIDDEN_LLM = {"openai", "anthropic", "google", "google_genai", "ollama", "litellm", "hilum.llm"}


def _enrollments():
    return {
        TOKEN: LocalEnrollment(
            dob=date(1957, 8, 14),
            patient_ref="Patient/syn-patient-casea",
            accession="SYN-ACC-A001",
            participant_id="patient-casea",
        )
    }


def test_companion_and_patient_app_have_zero_llm_sdk_imports():
    root = gateway.ROOT
    for rel in ("hilum/agents/patient/companion.py", "hilum/agents/patient/app.py"):
        path = root / rel
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in FORBIDDEN_LLM
                    assert not alias.name.startswith("hilum.llm")
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in FORBIDDEN_LLM
                assert not node.module.startswith("hilum.llm")


async def test_companion_red_flag_opens_breaker_immediately_with_zero_llm_calls(monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "demo")
    monkeypatch.setenv("DEMO_SAFE_DIAL", "1")
    monkeypatch.setenv("DEMO_MODE", "live")
    monkeypatch.setenv("LLM_CHAOS_OFFLINE", "0")

    calls = []

    async def fake_model(prompt):
        calls.append(prompt)
        return "Arrive fifteen minutes early with your photo ID."

    app = patient_app_mod.create_app(local_enrollments=_enrollments(), companion_model_caller=fake_model)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        assert (await http.post(LINK + "/verify-dob", json=DOB)).status_code == 200

        # Non-emergency logistics question works calmly when breaker is closed.
        ok = await http.post(LINK + "/companion", json={"text": "Where should I park for my visit?"})
        assert ok.status_code == 200
        ok_data = ok.json()
        assert ok_data["discloses_result"] is False
        assert ok_data["circuit_breaker_open"] is False
        assert ok_data["llm_calls"] == 1
        assert len(calls) == 1
        assert companion.is_safe_reply(ok_data["reply"])

        # Red-flag input (including obfuscated unicode) triggers breaker with ZERO LLM calls!
        rf = await http.post(LINK + "/companion", json={"text": "I have ｃｈｅｓｔ \u2014 PAIN right now"})
        assert rf.status_code == 200
        rf_data = rf.json()
        assert rf_data["circuit_breaker_open"] is True
        assert rf_data["possible_red_flag"] is True
        assert rf_data["matched_terms"] == ["chest pain"]
        assert rf_data["llm_calls"] == 0
        assert rf_data["reply"] == companion.PAUSED_MESSAGE
        assert rf_data["companion_banner"] == companion.PAUSED_MESSAGE
        assert rf_data["care_team_alerted"] is True
        assert len(calls) == 1  # ZERO additional calls!

        # Subsequent benign question STILL stays paused with ZERO LLM calls.
        after = await http.post(LINK + "/companion", json={"text": "What should I wear?"})
        assert after.status_code == 200
        after_data = after.json()
        assert after_data["circuit_breaker_open"] is True
        assert after_data["llm_calls"] == 0
        assert after_data["reply"] == companion.PAUSED_MESSAGE
        assert len(calls) == 1


async def test_companion_respects_llm_chaos_offline_with_zero_calls(monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "demo")
    monkeypatch.setenv("DEMO_SAFE_DIAL", "1")
    monkeypatch.setenv("DEMO_MODE", "live")
    monkeypatch.setenv("LLM_CHAOS_OFFLINE", "1")

    calls = []

    async def fake_model(prompt):
        calls.append(prompt)
        return "Arrive fifteen minutes early."

    app = patient_app_mod.create_app(local_enrollments=_enrollments(), companion_model_caller=fake_model)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        assert (await http.post(LINK + "/verify-dob", json=DOB)).status_code == 200
        resp = await http.post(LINK + "/companion", json={"text": "Can I bring my spouse?"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["chaos_offline"] is True
        assert data["circuit_breaker_open"] is True
        assert data["llm_calls"] == 0
        assert data["reply"] == companion.OFFLINE_MESSAGE
        assert data["companion_banner"] == companion.OFFLINE_MESSAGE
        assert calls == []

        # Clearing chaos offline restores non-emergency companion when no emergency occurred.
        monkeypatch.setenv("LLM_CHAOS_OFFLINE", "0")
        restored = await http.post(LINK + "/companion", json={"text": "Can I bring my spouse?"})
        assert restored.status_code == 200
        assert restored.json()["circuit_breaker_open"] is False
        assert restored.json()["llm_calls"] == 1


@pytest.mark.parametrize(
    "unsafe_model_output",
    [
        "Your ultrasound showed a DVT blood clot in your right leg.",
        "You may have a pulmonary embolism and need to start taking 40 mg enoxaparin.",
        "Stop taking aspirin tonight and take 80 mg tomorrow.",
        "Written at a 6th grade reading level for your DiagnosticReport in FHIR.",
        "Your care team \u2014 via the Copilot relay \u2014 staged a packet for you.",
        "There is a popliteal vein occlusion and you need an anticoagulant.",
        "Your scan was normal with no fracture.",
        "The imaging looks clear and unremarkable with no hemorrhage.",
        "The X-ray found two fractures.",
        "Your doctor will call to discuss the scan showing a broken hip.",
    ],
)
async def test_companion_post_guard_blocks_result_disclosure_dosing_and_jargon(unsafe_model_output):
    async def rogue_model(_prompt):
        return unsafe_model_output

    result = await companion.respond(
        "What happens next after my visit?",
        demo_mode="live",
        model_caller=rogue_model,
    )
    assert result.discloses_result is False
    assert result.guarded is True
    assert companion.is_safe_reply(result.reply)
    assert "dvt" not in result.reply.lower()
    assert "clot" not in result.reply.lower()
    assert "enoxaparin" not in result.reply.lower()
    assert "\u2014" not in result.reply


async def test_companion_replay_and_live_without_keys_safe_fallback(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    for mode in ("replay", "live", "local"):
        res = await companion.respond("How early should I arrive for my scan?", demo_mode=mode)
        assert res.discloses_result is False
        assert res.circuit_breaker_open is False
        assert companion.is_safe_reply(res.reply)
        assert res.reply == companion.SAFE_FALLBACKS["prep"]
        words = len(res.reply.split())
        assert 10 <= words <= 90, f"word count={words}"


async def test_patient_gateway_strips_status_note_relay_seq_audit_hash_and_token_key(monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "demo")
    monkeypatch.setenv("DEMO_SAFE_DIAL", "1")
    monkeypatch.setenv("RELAY_URL", "http://relay.test")
    monkeypatch.delenv("HILUM_DB_URL", raising=False)

    thread_id = str(uuid4())
    enrollment_id = str(uuid4())
    jwt = crypto.issue_session(
        Ed25519PrivateKey.generate(),
        "relay-test",
        {
            "side": "patient",
            "role": "patient",
            "method": "link+dob",
            "actor_type": "human",
            "thread_id": thread_id,
            "enrollment_id": enrollment_id,
            "participant_id": "patient-casea",
        },
    )
    posted_actions = []
    approved_scan_note = gateway.load_question_library()["items"]["status.scan_complete"]["text"]

    def relay_handler(request: httpx.Request):
        if request.url.path == "/v1/enrollments/session":
            return httpx.Response(200, json={"token": jwt})
        if request.url.path == f"/v1/threads/{thread_id}":
            return httpx.Response(
                200,
                json={"thread_id": thread_id, "patient_ref": "Patient/syn-patient-casea", "accession": "SYN-ACC-A001"},
            )
        if request.url.path == f"/v1/threads/{thread_id}/messages":
            return httpx.Response(
                200,
                json={
                    "messages": [
                        {
                            "relay_seq": 7,
                            "audit_hash": "deadbeef" * 8,
                            "envelope": {
                                "type": "status",
                                "sender": {"role": "care_navigator", "actor_type": "human", "participant_id": "nav1"},
                                "visibility": {"scope": "all_participants"},
                                "body": {"code": "arrived", "note": "INTERNAL CLINICIAN NOTE DO NOT LEAK"},
                                "audit_hash": "deadbeef" * 8,
                            },
                        },
                        {
                            "relay_seq": 8,
                            "envelope": {
                                "type": "status",
                                "sender": {"role": "technologist", "actor_type": "human", "participant_id": "tech1"},
                                "visibility": {"scope": "all_participants"},
                                "body": {"code": "exam_completed", "note": approved_scan_note},
                            },
                        },
                    ]
                },
            )
        if request.url.path == "/v1/human/actions":
            payload = httpx.Response(200, content=request.content).json()
            posted_actions.append(payload)
            return httpx.Response(
                200,
                json={"message_id": str(uuid4()), "duplicate": False, "relay_seq": 99, "audit_hash": "abcd" * 16},
            )
        return httpx.Response(404)

    app = patient_app_mod.create_app(relay_transport=httpx.MockTransport(relay_handler))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            v = await http.post(LINK + "/verify-dob", json=DOB)
            assert v.status_code == 200
            msgs = v.json()["messages"]
            assert len(msgs) == 2
            # Raw relay_seq, audit_hash, and arbitrary status.note are stripped!
            assert "relay_seq" not in msgs[0]
            assert "audit_hash" not in msgs[0]
            assert "note" not in msgs[0]["body"]
            # Approved status.scan_complete copy is preserved!
            assert msgs[1]["body"]["note"] == approved_scan_note

            # Raw link TOKEN in client idempotency_key is hashed before posting to relay!
            ans = await http.post(
                LINK + "/answer",
                json={
                    "type": "question",
                    "text": "Where do I park?",
                    "idempotency_key": f"pat:{TOKEN}:parking-q1",
                },
            )
            assert ans.status_code == 202
            assert len(posted_actions) == 1
            assert TOKEN not in posted_actions[0]["idempotency_key"]
            assert posted_actions[0]["idempotency_key"].startswith("pat:")
            # Global relay_seq and audit_hash are stripped from patient receipts (#113.3).
            for receipt in ans.json()["receipts"]:
                assert "relay_seq" not in receipt
                assert "audit_hash" not in receipt
