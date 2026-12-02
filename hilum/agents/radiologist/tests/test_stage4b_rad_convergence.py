"""Red-to-green Stage-4B tests for B4-02 catch-up isolation, G4-1 acute_10m recommended removal, and G4-2 CLOCK_SKEW outbox dead-letter."""

import json
from uuid import uuid4

import httpx
import pytest

from hilum.agents.radiologist import consult
from hilum.agents.radiologist.relay import Relay, RoleWorker
from hilum.llm import LLMResponse, ReplayMissError
from hilum.relay import crypto
from hilum.sdk.py import verify_envelope_or_raise

from .conftest import PROVIDER, RAD
from .test_events import envelope


async def test_b4_02_catch_up_isolates_replay_miss_across_threads_and_messages(relay, monkeypatch):
    caught_threads = []
    handled_live = []

    async def fail_on_reconnect(_delay):
        raise AssertionError("Relay.listen tore down WebSocket after catch_up ReplayMissError")

    monkeypatch.setattr("hilum.agents.radiologist.relay.asyncio.sleep", fail_on_reconnect)

    tid_bad = str(uuid4())
    tid_good = relay.tid

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def list_agents(self):
            return {
                "agents": [
                    {
                        "participant_id": "radiologist-agent",
                        "role": "radiologist",
                        "actor_type": "agent",
                        "agent_id": "radiologist-agent",
                        "agent_card": {
                            "participant_id": "radiologist-agent",
                            "role": "radiologist",
                            "actor_type": "agent",
                            "agent_id": "radiologist-agent",
                            "contract_version": "1.1.0",
                            "service": "radiologist-agent",
                        },
                        "public_jwk": relay.rad.public_jwk(),
                    }
                ]
            }

        async def list_threads(self, **_kwargs):
            return {
                "threads": [
                    {"thread_id": tid_bad, "state": "OPENED"},
                    {"thread_id": tid_good, "state": "OPENED"},
                ]
            }

        async def subscribe_role(self):
            yield {"type": "authenticated"}
            live = envelope(
                relay,
                PROVIDER,
                "question",
                {"text": "Live Q", "context_items": [{"label": "to:radiologist", "fhir_refs": []}]},
            )
            yield {"type": "message_emitted", "thread_id": tid_good, "envelope": live}
            raise KeyboardInterrupt

    class StubTurns:
        sender = {"participant_id": "radiologist-agent", "role": "radiologist", "actor_type": "agent"}
        public = relay.rad.public_jwk()
        session_authn = None

    class StubWorker:
        turns = StubTurns()

        def question(self, obj):
            return RoleWorker.question(obj)

        async def catch_up(self, _client, tid, _authn):
            caught_threads.append(tid)
            if tid == tid_bad:
                raise ReplayMissError("No cassette for historical thread")

        async def handle(self, _client, env, _authn):
            handled_live.append(env["body"]["text"])

    class StubRelay(Relay):
        async def agent_session(self, _sender):
            return "tok", {"issuer": "hilum-relay"}

        def client(self, _token):
            return FakeClient()

    with pytest.raises(KeyboardInterrupt):
        await StubRelay(None, "http://relay", "demo").listen(StubWorker())
    assert caught_threads == [tid_bad, tid_good]
    assert handled_live == ["Live Q"]

    # Also prove RoleWorker.catch_up isolates a ReplayMissError on message 1 so message 2 still runs.
    handled_msgs = []
    q1 = envelope(relay, PROVIDER, "question", {"text": "Uncassetted Q1", "context_items": [{"label": "to:radiologist", "fhir_refs": []}]})
    q2 = envelope(relay, PROVIDER, "question", {"text": "Cassetted Q2", "context_items": [{"label": "to:radiologist", "fhir_refs": []}]})

    class MsgClient:
        async def list_messages(self, _tid):
            return {"messages": [{"envelope": q1}, {"envelope": q2}]}

    class LocalTurns:
        sender = {"participant_id": "radiologist-agent", "role": "radiologist", "actor_type": "agent"}
        traces = None

    worker = RoleWorker(LocalTurns())

    async def fake_handle(_client, msg, _authn):
        handled_msgs.append(msg["body"]["text"])
        if msg["message_id"] == q1["message_id"]:
            raise ReplayMissError("No cassette for Q1")

    monkeypatch.setattr(worker, "handle", fake_handle)
    await worker.catch_up(MsgClient(), relay.tid, {"issuer": "hilum-relay"})
    assert handled_msgs == ["Uncassetted Q1", "Cassetted Q2"]


async def test_g4_1_acute_10m_never_marks_wait_recommended_while_guideline_card_keeps_recommended(service, relay):
    class ConsultRouter:
        mode = "live"

        async def complete(self, req):
            data = json.loads(req.messages[-1].content)
            kind = data["prompt_kind"]
            if kind == "acute_10m":
                return LLMResponse(
                    json.dumps(
                        {
                            "text": "Urgent PE notification remains unanswered. Page the covering ED clinician now.",
                            "cited_refs": ["ImagingStudy/syn-img-b001"],
                        }
                    ),
                    [],
                    "openai",
                    "gpt-6.2-sol",
                    15,
                    {},
                )
            return LLMResponse(
                json.dumps(
                    {
                        "text": "- Adrenal incidentaloma follow-up per ACR guideline.\n- Contrast allergy and eGFR 54 noted.\n- Prior MRI tolerated despite claustrophobia.",
                        "cited_refs": ["ImagingStudy/syn-img-c001"],
                        "primary_order_key": "adrenal_mri_chemical_shift",
                    }
                ),
                [],
                "openai",
                "gpt-6.2-sol",
                15,
                {},
            )

    with service(router=ConsultRouter(), profile="demo") as client:
        turns = client.app.state.turns
        # 1. Case B Cat 1 acute_10m: option_a is "Wait 5 more minutes" -> MUST NOT be marked recommended.
        relay.thread.update(accession="SYN-ACC-B001", patient_ref="Patient/syn-patient-caseb", category=1)
        finding_b = crypto.sign(
            envelope(relay, RAD, "finding", {"accession": "SYN-ACC-B001", "category": 1, "summary": "Central PE."}),
            relay.key,
            "hilum-relay",
        )
        rem_b = crypto.sign(
            envelope(relay, consult.SYSTEM_SENDER, "status", {"code": "reminder", "note": "milestone:+10m -- Simulated elapsed"}),
            relay.key,
            "hilum-relay",
        )
        task_b = consult.route(rem_b, finding_b, relay.thread, [finding_b, rem_b], turns.sender, None)
        assert task_b and task_b.kind == "acute_10m"
        env_b = await consult.compose(
            turns, rem_b, finding_b, 1, finding_b["authn"], "Patient/syn-patient-caseb",
            task=task_b, variant=None, policy="ACR", history=[],
        )
        verify_envelope_or_raise(env_b, relay.rad.public_jwk())
        assert env_b["body"]["details"]["option_a"] == "Wait 5 more minutes"
        assert "recommended" not in env_b["body"]["details"]

        # 2. Case C guideline incidental_rad_protocol: MUST keep details["recommended"] == "option_a".
        relay.thread.update(accession="SYN-ACC-C001", patient_ref="Patient/syn-patient-casec", category=3)
        finding_c = crypto.sign(
            envelope(relay, RAD, "finding", {"accession": "SYN-ACC-C001", "category": 3, "summary": "Adrenal nodule."}),
            relay.key,
            "hilum-relay",
        )
        q_c = crypto.sign(
            envelope(relay, PROVIDER, "question", {"text": "Adrenal protocol?", "context_items": [{"label": "to:radiologist", "fhir_refs": []}]}),
            relay.key,
            "hilum-relay",
        )
        task_c = consult.route(q_c, finding_c, relay.thread, [finding_c, q_c], turns.sender, None)
        assert task_c and task_c.kind == "incidental_rad_protocol"
        env_c = await consult.compose(
            turns, q_c, finding_c, 2, finding_c["authn"], "Patient/syn-patient-casec",
            task=task_c, variant=None, policy="ACR", history=[],
        )
        verify_envelope_or_raise(env_c, relay.rad.public_jwk())
        assert env_c["body"]["details"]["recommended"] == "option_a"


async def test_g4_2_clock_skew_dead_letters_pending_outbox_while_chaos_offline_retains_it(service, relay):
    with service(profile="demo") as client:
        turns = client.app.state.turns
        worker = RoleWorker(turns)
        pending_env = {
            "thread_id": relay.tid,
            "message_id": str(uuid4()),
            "in_reply_to": str(uuid4()),
            "signature": {"kid": turns.public["kid"]},
        }

        class ChaosClient:
            async def send_signed_envelope(self, _tid, _env):
                raise AssertionError("Must not send during chaos offline")

        # 1. Under chaos offline, pending outbox row MUST be retained.
        worker.delivery.memory[relay.tid] = pending_env
        await turns.traces.set_chaos_offline(True)
        assert await worker.submit(ChaosClient(), pending_env) is False
        assert await worker.delivery.pending(relay.tid) == pending_env

        # 2. Under terminal 401 CLOCK_SKEW, ERROR trace is recorded AND outbox row is released.
        await turns.traces.set_chaos_offline(False)

        class SkewClient:
            async def send_signed_envelope(self, _tid, _env):
                req = httpx.Request("POST", "http://relay/v1/threads/t/messages")
                resp = httpx.Response(401, json={"error": {"code": "CLOCK_SKEW", "message": "Expired"}}, request=req)
                raise httpx.HTTPStatusError("401 CLOCK_SKEW", request=req, response=resp)

        assert await worker.submit(SkewClient(), pending_env) is False
        assert await worker.delivery.pending(relay.tid) is None
        rows = await turns.traces.list_for_thread(relay.tid)
        skew_rows = [r for r in rows if r.tool_name == "relay_delivery" and r.status == "ERROR"]
        assert skew_rows and skew_rows[-1].in_reply_to == pending_env["in_reply_to"]


async def test_sources_chart_excludes_unsigned_proposal_draft_service_requests(service, monkeypatch):
    with service(profile="demo") as client:
        sources = client.app.state.sources
        orig_search = sources.search

        async def search_with_staged_draft(kind, **params):
            rows = await orig_search(kind, **params)
            if kind == "ServiceRequest" and params.get("patient") == "Patient/syn-patient-casec":
                rows = [
                    *rows,
                    {
                        "resourceType": "ServiceRequest",
                        "id": "1427",
                        "status": "draft",
                        "intent": "proposal",
                        "subject": {"reference": "Patient/syn-patient-casec"},
                        "code": {"text": "MR abdomen without IV contrast, chemical-shift adrenal protocol"},
                    },
                    {
                        "resourceType": "ServiceRequest",
                        "id": "1735",
                        "status": "active",
                        "intent": "order",
                        "identifier": [{"system": "urn:hilum:provider:service-request", "value": "prior-episode"}],
                        "subject": {"reference": "Patient/syn-patient-casec"},
                        "code": {"text": "CTA Pulmonary Arteries"},
                    },
                ]
            return rows

        monkeypatch.setattr(sources, "search", search_with_staged_draft)
        chart_rows = await sources.chart("Patient/syn-patient-casec")
        sr_ids = [r["id"] for r in chart_rows if r["resourceType"] == "ServiceRequest"]
        assert "syn-sr-c001" in sr_ids
        assert "1427" not in sr_ids
        assert "1735" not in sr_ids
