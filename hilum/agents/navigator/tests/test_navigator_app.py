# SPDX-License-Identifier: Apache-2.0
"""Offline Spec-TDD tests for the 4th-Party Care Navigator & Technologist service (:8160)."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hilum.agents.navigator import advocate, app as nav_app_mod, coordination as nav_coord, relay as nav_relay
from hilum.agents.patient import gateway
from hilum.agents.traces import derive_trace_idempotency_key
from hilum.llm.spend import LiveBudgetExceeded
from hilum.sdk.py import verify_envelope_or_raise


def _authorizer(role="care_navigator", participant_id="nav-human-1"):
    async def check(_token):
        return {
            "actor_type": "human",
            "side": "clinical",
            "role": role,
            "participant_id": participant_id,
        }

    return check


@pytest.fixture
def nav_app(monkeypatch):
    monkeypatch.delenv("RELAY_URL", raising=False)
    monkeypatch.delenv("HILUM_DB_URL", raising=False)
    monkeypatch.delenv("NAVIGATOR_STATE_DIR", raising=False)
    monkeypatch.setenv("APP_PROFILE", "test")
    service = nav_relay.Service()
    return nav_app_mod.create_app(service=service, authorizer=_authorizer())


def test_new_handoff_clears_prior_acceptance():
    thread = {"thread_id": str(uuid4()), "accession": "SYN-ACC-A001"}
    backlog = []
    for status in ("requested", "accepted", "requested"):
        backlog.append({"type": "handoff", "body": {"to_role": "care_navigator", "status": status}})
        item = nav_app_mod.queue_item(thread, backlog)
        assert item["status"] == "handoff_" + status
        assert item["handoff_accepted"] is (status == "accepted")


async def test_navigator_dispatch_isolates_budget_exhaustion(nav_app, monkeypatch):
    service = nav_app.state.navigator
    handle = AsyncMock(side_effect=[LiveBudgetExceeded("synthetic budget exhausted"), None])
    monkeypatch.setattr(service, "handle", handle)
    await service.dispatch(None, {"thread_id": "first"}, {})
    await service.dispatch(None, {"thread_id": "second"}, {})
    assert [call.args[1]["thread_id"] for call in handle.await_args_list] == ["first", "second"]


async def test_navigator_health_detects_either_listener_exiting(nav_app, monkeypatch):
    stop = asyncio.Event()
    for persona in (nav_app.state.navigator, nav_app.state.technologist):
        monkeypatch.setattr(persona, "url", "http://test")
    monkeypatch.setattr(nav_app.state.navigator, "listen", asyncio.Event().wait)
    monkeypatch.setattr(nav_app.state.technologist, "listen", stop.wait)
    async with nav_app.router.lifespan_context(nav_app):
        nav, tech = nav_app.state.listener_tasks
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=nav_app), base_url="http://test") as http:
            healthy = (await http.get("/healthz")).json()
            assert healthy["ok"] is True
            nav.cancel()
            with pytest.raises(asyncio.CancelledError):
                await nav
            cancelled_resp = await http.get("/healthz")
            assert cancelled_resp.status_code == 503 and cancelled_resp.json() == {**healthy, "ok": False}
            stop.set()
            await tech
            response = await http.get("/healthz")
            assert response.status_code == 503 and response.json() == {**healthy, "ok": False}


async def test_healthz_reports_non_acknowledging_care_navigator(nav_app):
    transport = httpx.ASGITransport(app=nav_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        resp = await http.get("/healthz")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["service"] == "navigator-agent"
        assert body["contract_version"] == "1.1.0"
        assert body["role"] == "care_navigator"
        assert body["may_acknowledge"] is False
        assert body["demo_mode"] in {"live", "replay"}
        assert body["agent_runtime"] in {"native", "replay"}
        assert body["kid"]


@pytest.mark.parametrize(
    ("demo_env", "runtime_env", "tech_mode", "expected_mode", "expected_runtime"),
    [
        ("live", "native", "live", "live", "native"),
        ("live", "replay", "replay", "replay", "replay"),
        ("replay", "native", "replay", "replay", "native"),
        ("live", "native", "replay", "replay", "native"),
    ],
)
async def test_healthz_reports_demo_mode_and_agent_runtime(
    monkeypatch, demo_env, runtime_env, tech_mode, expected_mode, expected_runtime
):
    monkeypatch.delenv("RELAY_URL", raising=False)
    monkeypatch.delenv("HILUM_DB_URL", raising=False)
    monkeypatch.delenv("NAVIGATOR_STATE_DIR", raising=False)
    monkeypatch.setenv("APP_PROFILE", "test")
    monkeypatch.setenv("DEMO_MODE", demo_env)
    monkeypatch.setenv("AGENT_RUNTIME", runtime_env)

    nav_router = nav_coord.ConversationRouter(mode="replay" if (demo_env == "replay" or runtime_env == "replay") else "live")
    tech_router = nav_coord.ConversationRouter(mode=tech_mode)
    service = nav_relay.Service(nav_relay.SENDER, router=nav_router)
    tech = nav_relay.Service(nav_relay.TECH, router=tech_router)
    app = nav_app_mod.create_app(service=service, technologist=tech, authorizer=_authorizer())

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        resp = await http.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["demo_mode"] == expected_mode
    assert body["agent_runtime"] == expected_runtime


async def test_queue_fetches_backlogs_concurrently_within_semaphore_and_skips_403_404(monkeypatch):
    monkeypatch.delenv("RELAY_URL", raising=False)
    monkeypatch.delenv("HILUM_DB_URL", raising=False)
    monkeypatch.delenv("NAVIGATOR_STATE_DIR", raising=False)
    monkeypatch.setenv("APP_PROFILE", "test")

    nav_member = {"actor_type": "human", "role": "care_navigator", "participant_id": "nav-human-1"}
    other_member = {"actor_type": "human", "role": "ordering_provider", "participant_id": "doc-1"}
    eligible_ids = [f"tid-{i}" for i in range(12)]
    threads = [
        {"thread_id": tid, "accession": f"SYN-ACC-{tid}", "state": "OPEN", "participants": [nav_member]}
        for tid in eligible_ids
    ]
    threads.append({"thread_id": "tid-closed", "accession": "SYN-ACC-CL", "state": "CLOSED", "participants": [nav_member]})
    threads.append({"thread_id": "tid-other", "accession": "SYN-ACC-OT", "state": "OPEN", "participants": [other_member]})

    in_flight = 0
    max_in_flight = 0
    reached_parallel = asyncio.Event()
    requested = []

    class FakeClient:
        async def list_threads(self):
            return {"threads": threads}

        async def list_messages(self, tid):
            nonlocal in_flight, max_in_flight
            requested.append(tid)
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            if max_in_flight >= 2:
                reached_parallel.set()
            try:
                await asyncio.sleep(0.02)
                if tid == "tid-2":
                    req = httpx.Request("GET", f"http://relay.test/v1/threads/{tid}/messages")
                    raise httpx.HTTPStatusError("forbidden", request=req, response=httpx.Response(403, request=req))
                if tid == "tid-5":
                    req = httpx.Request("GET", f"http://relay.test/v1/threads/{tid}/messages")
                    raise httpx.HTTPStatusError("not found", request=req, response=httpx.Response(404, request=req))
                if tid == "tid-11":
                    return {"messages": [{"envelope": {"type": "status", "sender": nav_member, "body": {"code": "exam_completed"}}}]}
                return {"messages": []}
            finally:
                in_flight -= 1

    service = nav_relay.Service()

    @asynccontextmanager
    async def fake_session(_token):
        yield FakeClient()

    service.session = fake_session
    app = nav_app_mod.create_app(service=service, authorizer=_authorizer())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        resp = await http.get("/nav/v1/queue", headers={"Authorization": "Bearer test-token"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["items"] == body["queue"]
    returned_ids = [item["thread_id"] for item in body["items"]]
    assert returned_ids == [tid for tid in eligible_ids if tid not in {"tid-2", "tid-5", "tid-11"}]
    assert set(requested) == set(eligible_ids)
    assert reached_parallel.is_set()
    assert 2 <= max_in_flight <= nav_app_mod.QUEUE_FETCHES


async def test_queue_cancels_remaining_fetches_and_surfaces_upstream_500(monkeypatch):
    monkeypatch.delenv("RELAY_URL", raising=False)
    monkeypatch.delenv("HILUM_DB_URL", raising=False)
    monkeypatch.delenv("NAVIGATOR_STATE_DIR", raising=False)
    monkeypatch.setenv("APP_PROFILE", "test")

    nav_member = {"actor_type": "human", "role": "care_navigator", "participant_id": "nav-human-1"}
    threads = [
        {"thread_id": "tid-fail", "accession": "SYN-ACC-1", "state": "OPEN", "participants": [nav_member]},
        {"thread_id": "tid-slow", "accession": "SYN-ACC-2", "state": "OPEN", "participants": [nav_member]},
    ]
    slow_started = asyncio.Event()
    slow_cancelled = False

    class FailingClient:
        async def list_threads(self):
            return {"threads": threads}

        async def list_messages(self, tid):
            nonlocal slow_cancelled
            if tid == "tid-fail":
                await asyncio.wait_for(slow_started.wait(), timeout=2)
                req = httpx.Request("GET", f"http://relay.test/v1/threads/{tid}/messages")
                raise httpx.HTTPStatusError("server error", request=req, response=httpx.Response(500, request=req))
            slow_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                slow_cancelled = True
                raise

    service = nav_relay.Service()

    @asynccontextmanager
    async def fake_session(_token):
        yield FailingClient()

    service.session = fake_session
    app = nav_app_mod.create_app(service=service, authorizer=_authorizer())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        resp = await http.get("/nav/v1/queue", headers={"Authorization": "Bearer test-token"})

    assert resp.status_code == 500
    assert slow_cancelled is True


async def test_handoff_accept_and_exam_milestones_scan_complete_invariant(nav_app):
    headers = {"Authorization": "Bearer test-token"}
    transport = httpx.ASGITransport(app=nav_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        spawn = await http.post(
            "/nav/v1/arsenal/spawn-sandbox",
            headers=headers,
            json={
                "roles": [
                    {"family": "care_navigator", "actor_type": "human", "participant_id": "nav-human-1"},
                    {"family": "radiologist", "sub_harness": "chest", "actor_type": "human"},
                    {"family": "ordering_provider", "sub_harness": "ed", "actor_type": "human"},
                    {"family": "patient", "actor_type": "human"},
                ],
                "category": 1,
            },
        )
        assert spawn.status_code == 201
        tid = spawn.json()["thread_id"]

        # Queue exposes both `items` and `queue` keys.
        q = await http.get("/nav/v1/queue", headers=headers)
        assert q.status_code == 200
        qbody = q.json()
        assert qbody["items"] == qbody["queue"]
        assert any(item["thread_id"] == tid and item["may_acknowledge"] is False for item in qbody["items"])

        # Handoff accept works with empty body or optional note/idempotency_key.
        ho = await http.post(f"/nav/v1/threads/{tid}/handoff-accept", headers=headers, json={"note": "Taking case"})
        assert ho.status_code == 200
        hdata = ho.json()
        assert hdata["ok"] is True
        assert hdata["accepted_by"] == "nav-human-1"
        assert hdata["may_acknowledge"] is False
        assert hdata["notice"] is None

        # Non-completion milestones NEVER emit status.scan_complete.
        for code in ("appointment_booked", "arrived", "exam_started"):
            resp = await http.post(
                f"/nav/v1/threads/{tid}/status",
                headers=headers,
                json={"code": code, "note": f"stage {code}"},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["ok"] is True
            assert data["code"] == code
            assert data["status"] == code
            assert data["scan_complete_emitted"] is False
            assert data["notice"] is None
            assert data["may_acknowledge"] is False

        # Distinct exam_completed emits status.scan_complete ONCE.
        done1 = await http.post(
            f"/nav/v1/threads/{tid}/status",
            headers=headers,
            json={"status": "exam_completed"},
        )
        assert done1.status_code == 200
        d1 = done1.json()
        assert d1["scan_complete_emitted"] is True
        assert d1["notice"]["item_id"] == "status.scan_complete"
        assert d1["notice"]["discloses_result"] is False
        assert d1["may_acknowledge"] is False

        # Duplicate exam_completed does NOT re-emit status.scan_complete.
        done2 = await http.post(
            f"/nav/v1/threads/{tid}/status",
            headers=headers,
            json={"code": "exam_completed"},
        )
        assert done2.status_code == 200
        assert done2.json()["scan_complete_emitted"] is False
        assert done2.json()["notice"] is None

        # Invalid status fails with 422.
        bad = await http.post(
            f"/nav/v1/threads/{tid}/status",
            headers=headers,
            json={"code": "acknowledged"},
        )
        assert bad.status_code == 422


def test_patient_advocate_barrier_extraction_and_red_flag_monotonicity():
    clean = advocate.analyze(
        "I need a ride because I use a wheelchair after knee surgery and I am worried about contrast dye and childcare."
    )
    assert set(clean["barriers"]) == {"transport", "mobility", "caregiving", "contrast_worry"}
    assert clean["discloses_result"] is False
    assert clean["proposal"]["proposal_type"] == "scheduling_checklist"
    assert clean["status"]["code"] == "reminder"
    assert "possible_red_flag" not in clean

    # Red flag in text raises possible_red_flag=True and suppresses non-emergency checklist.
    flagged = advocate.analyze("I have chest pain and need a ride.")
    assert flagged == {"possible_red_flag": True}

    # Monotonicity: once possible_red_flag=True is set, advocate may NEVER clear it!
    preserved = advocate.analyze("Just asking about parking.", possible_red_flag=True)
    assert preserved == {"possible_red_flag": True}


async def test_ws_role_handler_signs_clinical_proposal_and_reminder_with_trace_binding(monkeypatch):
    monkeypatch.delenv("RELAY_URL", raising=False)
    monkeypatch.delenv("HILUM_DB_URL", raising=False)
    monkeypatch.delenv("NAVIGATOR_STATE_DIR", raising=False)
    monkeypatch.setenv("APP_PROFILE", "test")

    service = nav_relay.Service()
    relay_signer = gateway.GatewaySigner(Ed25519PrivateKey.generate(), "hilum-relay")
    tid = str(uuid4())
    msg_id = str(uuid4())
    unsigned_patient_msg = {
        "contract_version": "1.1.0",
        "thread_id": tid,
        "message_id": msg_id,
        "type": "symptom_report",
        "sender": {"participant_id": "patient-casea", "role": "patient", "actor_type": "human"},
        "visibility": {"scope": "all_participants"},
        "sequence": 1,
        "nonce": "n" * 24,
        "idempotency_key": "pat:non-emergency-barrier-1",
        "sent_at": datetime.now(UTC).isoformat(),
        "authn": {
            "issuer": "hilum-relay",
            "subject_sha256": "a" * 64,
            "auth_time": datetime.now(UTC).isoformat(),
            "method": "link+dob",
        },
        "body": {"text": "I need wheelchair assistance and a ride to my appointment.", "possible_red_flag": False},
    }
    signed_patient = relay_signer.sign(unsigned_patient_msg)

    sent_envelopes = []

    class FakeRelayClient:
        async def list_messages(self, thread_id):
            assert thread_id == tid
            return {"messages": [{"envelope": m} for m in [signed_patient, *sent_envelopes]]}

        async def get_thread(self, thread_id):
            return {"thread_id": thread_id, "circuit_breaker_open": False, "state": "OPEN"}

        async def get_jwks(self):
            return {"keys": [relay_signer.public_jwk()]}

        async def list_agents(self):
            return {"agents": []}

        async def send_signed_envelope(self, thread_id, envelope):
            assert thread_id == tid
            sent_envelopes.append(envelope)
            return {"ok": True}

    authn = {
        "issuer": "hilum-relay",
        "subject_sha256": "b" * 64,
        "auth_time": datetime.now(UTC).isoformat(),
        "method": "dev_jwt",
    }
    await service.handle(FakeRelayClient(), {"thread_id": tid, "envelope": signed_patient}, authn)

    assert [env["type"] for env in sent_envelopes] == ["proposal", "status"]
    proposal_env, status_env = sent_envelopes
    assert proposal_env["visibility"] == {"scope": "clinical_only"}
    assert "transport" in proposal_env["body"]["barriers"]
    assert "mobility" in proposal_env["body"]["barriers"]
    assert status_env["visibility"] == {"scope": "clinical_only"}
    assert status_env["body"]["code"] == "reminder"
    assert "provenance" not in proposal_env and "draft_provenance" not in proposal_env
    verify_envelope_or_raise(proposal_env, service.public)
    verify_envelope_or_raise(status_env, service.public)

    traces = await service.traces.list_for_thread(tid)
    proposal_traces = [r for r in traces if r.message_id == proposal_env["message_id"]]
    assert any(r.tool_name == "grounding_gate" and r.status == "UNLOCKED" for r in proposal_traces)
    assert proposal_env["idempotency_key"] == derive_trace_idempotency_key(
        [r.tool_result_sha256 for r in proposal_traces], proposal_env["in_reply_to"]
    )
