import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hilum.agents.navigator.app import create_app
from hilum.agents.navigator.coordination import ConversationRouter, INSTITUTION
from hilum.agents.navigator.relay import CLINICAL, SENDER, TECH, Service
from hilum.agents.navigator.sources import seed_resources
from hilum.agents.traces import derive_trace_idempotency_key
from hilum.llm import LLMRequest, Message
from hilum.llm.evidence import validator
from hilum.llm.jcs import sha256_jcs
from hilum.relay import crypto
from hilum.sdk.py import verify_envelope_or_raise

HUMAN = {"participant_id": "doctor", "role": "ordering_provider", "actor_type": "human"}
PATIENT = {"participant_id": "patient", "role": "patient", "actor_type": "human"}
SYSTEM = {"participant_id": "relay", "role": "relay", "actor_type": "system"}
RAD = {"participant_id": "radiologist-agent", "role": "radiologist", "actor_type": "agent"}
AUTHN = {"issuer": "hilum-relay", "subject_sha256": "a" * 64, "auth_time": datetime.now(UTC).isoformat(),
         "method": "dev_jwt"}


class World:
    def __init__(self):
        self.tid = str(uuid4())
        self.thread = dict(thread_id=self.tid, state="OPENED", circuit_breaker_open=False,
                           participants=[SENDER, TECH, RAD, HUMAN, PATIENT])
        self.case("B")
        self.issuer = Ed25519PrivateKey.generate()
        self.rad = Ed25519PrivateKey.generate()
        self.dir = [{**RAD, "kid": "rad", "public_jwk": crypto.public_jwk(self.rad, "rad")}]
        self.backlog = []
        self.requests = []
        self.clicks = []
        self.sent = []
        self.model_text = "Still in ED CT Bay 2 with IV access and technologist supervision."
        self.on_completion = None
        self.resources = {}
        self.reads = []
        self.online = False

    def case(self, letter):
        self.thread.update(accession=f"SYN-ACC-{letter}001", patient_ref=f"Patient/syn-patient-case{letter.lower()}")

    def add(self, sender, kind, body, parent=None):
        key, kid = (self.rad, "rad") if sender == RAD else (self.issuer, "hilum-relay")
        envelope = dict(thread_id=self.tid, message_id=str(uuid4()), sender=sender, type=kind, body=body,
                        visibility=CLINICAL, sequence=len(self.backlog) + 1)
        if parent:
            envelope["in_reply_to"] = parent["message_id"]
        signed = crypto.sign(envelope, key, kid)
        self.backlog.append(signed)
        return signed

    def question(self, role, parent=None):
        return self.add(RAD, "question", {"text": "Please check.", "context_items": [
            {"label": "to:" + role, "fhir_refs": []}]}, parent)

    def fhir(self, request):
        ref = request.url.path.removeprefix("/fhir/")
        self.reads.append(ref)
        assert request.method == "GET"
        if not self.online:
            raise httpx.ConnectError("FHIR offline")
        resource = self.resources.get(ref) or seed_resources().get(ref)
        return httpx.Response(200, json=resource) if resource else httpx.Response(404)

    def model(self, request):
        payload = json.loads(request.content)
        self.requests.append(payload)
        assert payload["model"] == "gpt-6.2-sol"
        assert (payload["reasoning_effort"], payload["service_tier"]) == ("low", "priority")
        if payload["messages"][-1]["role"] == "tool":
            if self.on_completion:
                self.on_completion()
            message = {"content": self.model_text}
        else:
            message = {"tool_calls": [{"id": "read-context", "type": "function", "function": {
                "name": payload["tools"][0]["function"]["name"], "arguments": "{}"}}]}
        return httpx.Response(200, json={"model": payload["model"], "choices": [{"message": message}]})

    async def get_jwks(self):
        return {"keys": [crypto.public_jwk(self.issuer, "hilum-relay")]}

    async def list_agents(self):
        return {"agents": self.dir}

    async def register_agent(self, registration):
        self.dir.append({**registration, "kid": registration["public_jwk"]["kid"]})

    async def get_thread(self, tid):
        assert tid == self.tid
        return dict(self.thread)

    async def list_messages(self, tid):
        assert tid == self.tid
        return {"messages": [{"envelope": m} for m in self.backlog]}

    async def human_action(self, tid, action):
        assert tid == self.tid and self.thread["state"] != "CLOSED"
        self.clicks.append(action)
        return self.add(HUMAN, action["type"], action["body"])

    async def send_signed_envelope(self, tid, envelope):
        assert tid == self.tid and self.thread["state"] != "CLOSED"
        validator().validate(envelope)
        verify_envelope_or_raise(envelope, next(r["public_jwk"] for r in self.dir if r["kid"] == envelope["signature"]["kid"]))
        self.sent.append(envelope)
        self.backlog.append(envelope)

    async def authorize(self, token):
        assert token == "human"
        return {**HUMAN, "side": "clinical"}

    @asynccontextmanager
    async def session(self, _token):
        yield self

    async def post(self, action, **opts):
        return await self.http.post(f"/n/v1/threads/{self.tid}/{action}", headers={"Authorization": "Bearer human"}, **opts)


@pytest.fixture
async def world(monkeypatch, tmp_path):
    w = World()
    monkeypatch.setenv("NAVIGATOR_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("APP_PROFILE", "test")
    monkeypatch.setenv("WINTEHR_FHIR_BASE", "http://fhir.test/fhir")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    monkeypatch.setenv("LIVE_LLM_PROVIDER", "openai")
    monkeypatch.setenv("LIVE_LLM_MODEL", "gpt-6.2-sol")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("HILUM_DB_URL", raising=False)
    monkeypatch.delenv("RELAY_URL", raising=False)
    monkeypatch.setenv("NAVIGATOR_REGISTRY_TOKEN", "registry")
    async with httpx.AsyncClient(transport=httpx.MockTransport(w.model)) as http:
        router = ConversationRouter(mode="live", http_client=http)
        w.nav, w.tech = [Service(p, router=router, fhir_transport=httpx.MockTransport(w.fhir)) for p in (SENDER, TECH)]
        for s in (w.nav, w.tech):
            s.session = w.session
            token = crypto.issue_session(w.issuer, "hilum-relay", {**s.sender, "side": "clinical", "method": "dev_jwt"})
            monkeypatch.setenv(s.agent_token, token)
        app = create_app(service=w.nav, technologist=w.tech, authorizer=w.authorize)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as w.http:
            yield w


async def test_two_persistent_keys_registrations_and_subscriptions(world, tmp_path):
    w = world
    for service, file in [(w.nav, "signing.jwk"), (w.tech, "tech-signing.jwk")]:
        assert Service(service.sender).public == service.public
        assert (tmp_path / file).stat().st_mode & 0o077 == 0
    started = set()
    ready = asyncio.Event()

    def socket(persona):
        @asynccontextmanager
        async def session(_token):
            class Feed:
                def __getattr__(self, attr):
                    return getattr(w, attr)

                async def subscribe_role(self):
                    started.add(persona.sender["role"])
                    if len(started) == 2:
                        ready.set()
                    await asyncio.Event().wait()
                    yield {"type": "authenticated"}
            yield Feed()
        return session

    for persona in (w.nav, w.tech):
        persona.url = "http://test"
        persona.session = socket(persona)
    app = create_app(service=w.nav, technologist=w.tech)
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(ready.wait(), 2)
        health = (await w.http.get("/healthz")).json()
        assert health["personas"] == ["navigator-agent", "technologist-agent"]
        assert health["registered"] == {"navigator-agent": True, "technologist-agent": True}
        assert health["kid"] != health["tech_kid"] and w.nav.public["x"] != w.tech.public["x"]
        assert {a["agent_id"]: a["public_jwk"] for a in w.dir if "agent_id" in a} == {
            "navigator-agent": w.nav.public, "technologist-agent": w.tech.public}


@pytest.mark.parametrize(("case", "text", "ref"), [
    ("A", "The outpatient encounter is finished; the patient departed for home.", "Encounter/syn-enc-outpt-us"),
    ("B", "Still in ED CT Bay 2 with IV access and tech supervision.", "Observation/syn-obs-b-patient-location"),
])
async def test_tech_peer_answer_and_fresh_http_check(world, case, text, ref):
    w = world
    w.case(case)
    w.online = True
    w.model_text = text
    question = w.question("technologist", w.add(HUMAN, "question", {"text": "Check location"}))
    async with w.tech.agent_session() as (client, authn):
        await w.tech.handle(client, {"thread_id": w.tid, "envelope": question}, authn)
    answer, = w.sent
    assert answer["sender"] == TECH and answer["in_reply_to"] == question["message_id"]
    assert answer["type"] == "answer" and answer["visibility"] == CLINICAL
    assert answer["body"]["text"] == text and answer["body"]["answered_by"] == "agent_proposed"
    item, = answer["body"]["context_items"]
    assert item["label"] == "to:radiologist" and ref in item["fhir_refs"]
    assert w.reads.count(ref) == 2 and len(w.requests) == 2
    rows = await w.tech.traces.list_for_thread(w.tid)
    assert [(r.tool_name, r.status) for r in rows] == [("read_coordination_context", "OK"), ("grounding_gate", "UNLOCKED")]
    assert answer["idempotency_key"] == derive_trace_idempotency_key([r.tool_result_sha256 for r in rows], question["message_id"])
    resp = await w.post("tech-location-check")
    assert resp.status_code == 200 and resp.json() == w.sent[1]
    assert resp.json()["in_reply_to"] != question["message_id"] and w.reads.count(ref) == 4
    traces_resp = await w.http.get(f"/n/v1/threads/{w.tid}/traces", headers={"Authorization": "Bearer human"})
    assert traces_resp.status_code == 200
    trace_rows = traces_resp.json()["traces"]
    assert any(r["role"] == "technologist" and r["model"] == "gpt-6.2-sol" and r["grounding_gate"] == "UNLOCKED"
               for r in trace_rows if r["tool_name"] == "grounding_gate")


@pytest.mark.parametrize("failure", ["wrong_patient", "changed_observation", "invented_citation", "protocol", "404"])
async def test_location_fails_closed_even_when_seed_contains_a_valid_answer(world, failure):
    w = world
    ref = "Observation/syn-obs-b-patient-location"
    w.online = True
    if failure == "wrong_patient":
        w.resources[ref] = {**seed_resources()[ref], "subject": {"reference": "Patient/syn-patient-casea"}}
    elif failure == "changed_observation":
        w.on_completion = lambda: w.resources.update({ref: {**seed_resources()[ref], "valueString": "Departed"}})
    elif failure == "404":
        w.tech.fhir_transport = httpx.MockTransport(lambda req: httpx.Response(404))
    elif failure == "protocol":
        w.model_text = "The patient remains in ED CT Bay 2. Order a contrast-enhanced chest protocol."
    else:
        w.model_text = "The bay was verified via Patient/syn-patient-casea."
    assert (await w.post("tech-location-check")).status_code != 200
    assert not w.sent


@pytest.mark.parametrize(("preset", "closed"), [("ACR", False), ("NY", True), ("TX", False)])
async def test_scheduling_policy_preoffers_and_closed_thread(world, preset, closed):
    w = world
    w.case("C")
    w.model_text = "Staff can review the tentative windows and the prior authorization draft."
    if closed:
        w.thread["state"] = "CLOSED"
    response = await w.post("schedule-readiness", json={"policy_preset": preset})
    assert response.status_code == 200, response.text
    envelope = response.json()
    verify_envelope_or_raise(envelope, w.nav.public)
    assert envelope["type"] == "proposal" and envelope["body"]["summary"] == w.model_text
    assert envelope["body"]["proposal_type"] == "scheduling_readiness" and envelope["visibility"] == CLINICAL
    details = envelope["body"]["details"]
    assert details["prompt_kind"] == "scheduler_slot_preauth" and details["policy_preset"] == preset
    assert details["radiology_responsibility_rule"] == (
        "referrer_and_patient_letter_queued" if preset == "NY" else "verified_referrer_receipt")
    assert "Open-Bore MRI" in details["option_a"] and details["option_a"] != details["option_b"]
    for term in ("staff sign-off", "iohexol", "egfr 54", "2024", "tolerated"):
        assert term in details["prior_auth_status"].lower()
    assert "Same-Day FOV Exam Consolidation" in details["fov_roadmap_note"]
    refs = envelope["body"]["context_items"][0]["fhir_refs"]
    assert {r.split("/")[0] for r in refs} >= {
        "Patient", "ServiceRequest", "AllergyIntolerance", "Condition", "Procedure", "Observation", "PractitionerRole"}
    assert len(w.sent) == len(w.clicks) == (0 if closed else 1)


async def test_order_approval_binds_version_and_survives_close_during_generation(world):
    w = world
    w.case("C")
    w.online = True
    ref = "ServiceRequest/selected/_history/2"
    w.resources[ref] = {"resourceType": "ServiceRequest", "id": "selected", "subject": {"reference": w.thread["patient_ref"]},
                        "meta": {"versionId": "2"}, "code": {"text": "CT abdomen without contrast"}}
    draft = w.add(HUMAN, "order_draft", {"order_key": "followup_ct", "fhir_draft_ref": ref})
    approval = w.add(HUMAN, "approval", {"gate_type": "order_draft", "target_id": draft["body"]["order_key"],
                                        "subject_hash": sha256_jcs(draft["body"]), "decision": "approved"})
    w.model_text = "Two tentative CT windows are available for staff review."
    w.on_completion = lambda: w.thread.update(state="CLOSED")
    card = await w.nav.handle(w, {"thread_id": w.tid, "envelope": approval}, AUTHN)
    assert card["in_reply_to"] == approval["message_id"] and "CT Suite" in card["body"]["details"]["option_a"]
    assert ref in card["body"]["context_items"][0]["fhir_refs"]
    assert card == (await w.post("schedule-readiness")).json()
    assert len(w.requests) == 2 and not w.sent and not w.clicks


async def test_unreachable_ladder_uses_distinct_committed_milestones(world):
    w = world
    w.case("A")
    w.model_text = "Please coordinate this contact attempt with the clinical team."
    failed = w.add(SYSTEM, "status", {"code": "delivery_failed"})
    async with w.nav.agent_session() as (client, authn):
        await w.nav.handle(client, {"thread_id": w.tid, "envelope": failed}, authn)
        await w.nav.handle(client, {"thread_id": w.tid, "envelope": failed}, authn)
    for _ in range(5):
        response = await w.post("unreachable-step")
        assert response.status_code == 200, response.text
    assert [m["body"]["details"]["step"] for m in w.sent] == [
        "retry_same_channel_1", "retry_same_channel_2", "alternate_channel", "notify_ordering_provider",
        "care_navigator_proxy_outreach", "human_handoff"]
    proxy = w.sent[4]["body"]
    assert proxy["details"]["proxy_name"] == "Carlos Rivera" and proxy["details"]["proxy_phone"] == "555-0119"
    assert proxy["details"]["discloses_diagnosis"] is False
    assert "RelatedPerson/syn-rel-a-spouse" in proxy["context_items"][0]["fhir_refs"]
    assert len({m["in_reply_to"] for m in w.sent}) == 6 and len(w.requests) == 12
    assert (await w.post("unreachable-step")).json() == {"status": "complete"}


@pytest.mark.parametrize("deny", ["policy", "negated_consent", "inactive"])
async def test_proxy_contact_withheld_without_positive_permission(world, monkeypatch, deny):
    w = world
    w.case("A")
    w.online = True
    w.model_text = "Staff consent review is needed."
    ref = "RelatedPerson/syn-rel-a-spouse"
    row = dict(seed_resources()[ref])
    if deny == "policy":
        monkeypatch.setitem(INSTITUTION["proxy_contact_policy"], "allow_consented_related_person", False)
    elif deny == "negated_consent":
        row["relationship"] = [{"text": "Spouse (NOT a consented emergency proxy)"}]
    else:
        row["active"] = False
    w.resources[ref] = row
    w.resources["RelatedPerson"] = {"resourceType": "Bundle", "type": "searchset", "entry": [{"resource": row}]}
    for _ in range(5):
        response = await w.post("unreachable-step")
        assert response.status_code == 200, response.text
    details = response.json()["body"]["details"]
    assert details["step"] == "care_navigator_proxy_outreach" and details["discloses_diagnosis"] is False
    assert "review" in details["proxy_status"].lower() and "proxy_phone" not in details and "proxy_name" not in details


@pytest.mark.parametrize("kind", ["answer", "symptom_report"])
async def test_patient_reply_cancels_inflight_and_future_steps(world, kind):
    w = world
    w.case("A")
    w.model_text = "Please retry the original contact channel."
    w.on_completion = lambda: w.add(PATIENT, kind, {"selected_option_id": "no"})
    for _ in range(2):
        assert (await w.post("unreachable-step")).json() == {"status": "cancelled"}
    assert len(w.clicks) == 1 and len(w.requests) == 2 and not w.sent
    assert not await w.nav.delivery.pending(w.tid)


@pytest.mark.parametrize(("role", "path"), [("technologist", "tech-location-check"), ("care_navigator", "schedule-readiness")])
async def test_no_seventh_hop_or_clinical_data_for_nonmember(world, role, path):
    w = world
    w.case("C" if role == "care_navigator" else "B")
    parent = w.add(HUMAN, "question", {"text": "Review"})
    for _ in range(6):
        parent = w.question(role, parent)
    res = await w.post(path)
    assert res.status_code == 409 and "Six autonomous hops" in res.text
    w.thread["participants"].remove(HUMAN)
    assert (await w.post(path)).status_code == 403
    assert not w.requests and not w.sent and not w.reads


async def test_anthropic_only_installation_uses_live_messages_adapter(monkeypatch):
    monkeypatch.setenv("LIVE_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "anthropic")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-test")

    def provider(request):
        assert request.url.host == "api.anthropic.com" and json.loads(request.content)["model"] == "claude-sonnet-4-6"
        return httpx.Response(200, json={"model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "Reviewed."}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
        router = ConversationRouter(mode="live", http_client=http)
        reply = await router.complete(LLMRequest([Message("user", "Review the synthetic scheduling request.")]))
    assert (reply.provider, reply.model, reply.from_replay) == ("anthropic", "claude-sonnet-4-6", False)
