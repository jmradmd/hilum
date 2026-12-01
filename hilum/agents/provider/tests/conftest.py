import json
import time
from copy import deepcopy
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest

from hilum.agents.provider.app import create_app
from hilum.agents.provider.relay import AUDIENCE, SENDER, Service, draft_for
from hilum.agents.provider.settings import SEED
from hilum.agents.runner import ClinicalGroundingGate
from hilum.agents.traces import derive_trace_idempotency_key
from hilum.llm import LLMResponse, ToolCall
from hilum.llm.jcs import canonicalize
from hilum.sdk.py import Ed25519KeyPair, b64url_encode, generate_nonce, sign_envelope, verify_envelope_or_raise

HUMAN = dict(role="ordering_provider", actor_type="human", participant_id="dr-a")
RAD = dict(role="radiologist", actor_type="agent", participant_id="radiologist-agent")
IMG = "ImagingStudy/syn-img-a001"
AUTHN = dict(issuer="hilum-relay", method="dev_jwt", auth_time="2026-11-17T14:00:00Z", subject_sha256="1" * 64)


class Router:
    mode = "live"

    def __init__(self):
        self.calls = 0

    async def complete(self, req):
        self.calls += 1
        calls = [] if req.messages[-1].role == "tool" else [ToolCall("read", "read_chart", {})]
        return LLMResponse("Use untrusted generated dosage", calls, "unit", "unit", 1, {})


class World:
    def __init__(self):
        self.issuer = Ed25519KeyPair.generate("hilum-relay")
        self.rad = Ed25519KeyPair.generate("rad-key")
        self.resources = deepcopy(SEED)
        self.writes, self.reads, self.posts, self.queries = [], [], [], []
        self.thread = dict(thread_id=str(uuid4()), patient_ref="Patient/syn-patient-casea", category=2,
                           participants=[HUMAN, RAD, SENDER], state="OPENED", accession="SYN-ACC-A001",
                           scenario_id="hero.dvt-pe", open_gates=[])
        self.replies = True
        self.tamper = False
        self.image_citation = None
        self.offline = False
        self.service = None
        self.relay_tokens = []
        self.bad_readback = False

    @property
    def path(self):
        return "/pr/v1/threads/" + self.thread["thread_id"]

    def token(self, person=HUMAN, **extra):
        head = b64url_encode(canonicalize({"typ": "JWT", "alg": "EdDSA", "kid": self.issuer.kid}))
        claims = dict(iss="hilum-relay", aud="hilum-session", iat=int(time.time()) - 1, exp=int(time.time()) + 60,
                      actor_display="Dr. A", actor_credential="MD", side="clinical", **person)
        body = b64url_encode(canonicalize(claims | extra))
        sig = self.issuer._signing_handle.sign((head + "." + body).encode())
        return head + "." + body + "." + b64url_encode(sig)

    async def fhir(self, req):
        if self.offline:
            raise httpx.ConnectError("offline", request=req)
        ref = req.url.path.removeprefix("/fhir/")
        if req.method == "POST":
            value = json.loads(req.content)
            assert req.headers["If-None-Exist"]
            existing = next((r for r in self.writes if r["identifier"] == value["identifier"]), None)
            if existing is None:
                value.update(id=str(uuid4()), meta={"versionId": "1"})
                self.writes.append(value)
                key = "ServiceRequest/" + value["id"]
                self.resources[key] = self.resources[key + "/_history/1"] = value
                existing = value
            return httpx.Response(201, json=existing)
        if req.url.params:
            params = dict(req.url.params)
            self.queries.append((ref, params))
            pid = params.get("patient", "")
            patient_ref = pid if pid.startswith("Patient/") else f"Patient/{pid}"
            statuses = set(params["status"].split(",")) if "status" in params else None
            entries = []
            if pid:
                for key, res in self.resources.items():
                    if "/_history/" in key or not isinstance(res, dict) or res.get("resourceType") != ref:
                        continue
                    owner = (res.get("subject") or res.get("patient") or {}).get("reference")
                    if owner != patient_ref:
                        continue
                    if statuses is not None and res.get("status") not in statuses:
                        continue
                    entries.append({"resource": deepcopy(res)})
            bundle = {"resourceType": "Bundle", "type": "searchset"}
            if entries:
                bundle["entry"] = entries
            return httpx.Response(200, json=bundle)
        self.reads.append(ref)
        resource = self.resources.get(ref)
        if self.bad_readback and resource and resource.get("status") == "active" and ref.startswith("ServiceRequest/"):
            resource = dict(resource, intent="proposal")
        return httpx.Response(200 if resource else 404, json=resource)

    async def relay(self, req):
        path = req.url.path
        if path == "/v1/jwks":
            return httpx.Response(200, json={"keys": [self.issuer.public_jwk(), self.rad.public_jwk(),
                                                      self.service.public_key]})
        if path == "/v1/directory/agents":
            return httpx.Response(200, json={"agents": [
                {**SENDER, "agent_id": SENDER["participant_id"], "kid": self.service.gate.kid,
                 "public_jwk": self.service.public_key, "agent_card": {}},
                {**RAD, "agent_id": RAD["participant_id"],
                        "kid": self.rad.kid, "public_jwk": self.rad.public_jwk(), "agent_card": {}}]})
        if path == "/v1/dev/login" and req.method == "POST":
            ident = json.loads(req.content)
            return httpx.Response(200, json={"token": self.token(person=ident)})
        if req.method == "GET":
            if "authorization" in req.headers:
                self.relay_tokens.append(req.headers["authorization"])
            if path == "/v1/threads":
                return httpx.Response(200, json={"threads": [self.thread]})
            if path.endswith("/messages"):
                return httpx.Response(200, json={"messages": [{"envelope": m} for m in self.posts]})
            if path == "/v1/threads/" + self.thread["thread_id"]:
                return httpx.Response(200, json=self.thread)
            if path == "/v1/threads/" + str(getattr(self, "forbidden_thread_id", "")):
                return httpx.Response(403, json={"error": {"code": "FORBIDDEN", "message": "Forbidden"}})
            if path.startswith("/v1/threads/"):
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Thread not found"}})
            raise AssertionError(f"Unexpected relay GET {path}")
        message = json.loads(req.content)
        assert path.endswith("/messages") and req.method == "POST"
        verify_envelope_or_raise(message, self.service.public_key)
        assert message["sequence"] == 1 + sum(m["sender"] == SENDER for m in self.posts)
        self.posts.append(message)
        if self.replies and message["type"] == "question":
            await self.answer(message)
        return httpx.Response(202, json={"message_id": message["message_id"]})

    async def answer(self, question):
        draft = draft_for("answer", {"answered_by": "agent_proposed", "text": "Clip documented in " + IMG},
                          question["message_id"])
        draft.cited_fhir_refs = [IMG]
        if self.image_citation:
            draft.cited_imaging_refs = [self.image_citation]
            draft.cited_fhir_refs = []
            draft.body["text"] = "Clip " + self.image_citation["sop_instance_uid"]
        gate = ClinicalGroundingGate(self.rad.private_jwk(), self.rad.kid, fhir_verifier=lambda r: self.resources[r],
                                    imaging_verifier=lambda ref: ref == self.image_citation,
                                    trace_recorder=self.service.traces)
        signed = await gate.verify_and_sign(draft, thread_id=self.thread["thread_id"], authn=AUTHN,
                                           sender=RAD, sequence=1, nonce=generate_nonce())
        assert signed.unlocked
        msg = signed.signed_envelope
        if self.tamper:
            msg["body"]["text"] += " changed"
        self.posts.append(msg)

    def approval(self, target, digest, gate="order_draft"):
        mid = str(uuid4())
        self.posts.append(sign_envelope(dict(contract_version="1.1.0", thread_id=self.thread["thread_id"],
            message_id=mid, type="approval", sender=HUMAN, authn=AUTHN, visibility=AUDIENCE,
            sequence=1, nonce=generate_nonce(), created_at=datetime.now(UTC).isoformat(), idempotency_key=str(uuid4()),
            body=dict(gate_type=gate, target_id=target, subject_hash=digest, decision="approved")), self.issuer))
        return dict(approval_id=mid, target_id=target, subject_hash=digest)

    async def audit(self):
        for message in self.posts:
            if message["sender"]["actor_type"] != "agent":
                continue
            rows = [r for r in await self.service.traces.list_for_thread(self.thread["thread_id"])
                    if r.message_id == message["message_id"]]
            assert rows and {r.kid for r in rows} == {message["signature"]["kid"]}
            assert any(r.status == "UNLOCKED" for r in rows)
            assert derive_trace_idempotency_key([r.tool_result_sha256 for r in rows],
                                                message["in_reply_to"]) == message["idempotency_key"]


@pytest.fixture
async def world(monkeypatch):
    monkeypatch.delenv("LLM_CHAOS_OFFLINE", raising=False)
    monkeypatch.setenv("WINTEHR_FHIR_BASE", "http://ehr/fhir")
    monkeypatch.setenv("APP_PROFILE", "test")
    w = World()
    async with httpx.AsyncClient(transport=httpx.MockTransport(w.fhir)) as ehr:
        w.service = Service(ehr, relay_transport=httpx.MockTransport(w.relay), router=Router())
        w.app = create_app(service=w.service)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app), base_url="http://provider",
                                     headers={"Authorization": "Bearer " + w.token()}) as w.client:
            yield w
