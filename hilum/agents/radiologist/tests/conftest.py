import json
from contextlib import contextmanager
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from hilum.agents.radiologist.app import create_app
from hilum.agents.traces import AgentTraceRecorder
from hilum.relay import crypto
from hilum.sdk.py import Ed25519KeyPair

STUDY = "2.25.106828933299230927860245623211830043018"
SERIES = "2.25.293805816332227552931955060229921882078"
PATIENT = "Patient/syn-patient-casea"
ACCESSION = "SYN-ACC-A001"
RAD = {"participant_id": "rad", "role": "radiologist", "actor_type": "human"}
AGENT = {"participant_id": "radiologist-agent", "role": "radiologist", "actor_type": "agent"}
PROVIDER = {"participant_id": "provider-agent", "role": "ordering_provider", "actor_type": "agent"}


class RelayFixture:
    def __init__(self):
        self.key = Ed25519PrivateKey.generate()
        self.provider = Ed25519KeyPair.generate("ordering-key")
        self.rad = Ed25519KeyPair.generate("radiologist-key")
        self.tid, self.ack = str(uuid4()), str(uuid4())
        self.requests, self.messages = [], []
        self.thread = {
            "thread_id": self.tid,
            "patient_ref": PATIENT,
            "category": 2,
            "accession": ACCESSION,
            "participants": [RAD, AGENT, PROVIDER],
        }
        self.proof = {
            "thread_id": self.tid,
            "ack_id": self.ack,
            "message_id": self.ack,
            "category": 2,
            "actor_credential": "NP",
            "actor_display": "Taylor Example",
            "actor_role": "covering_provider",
            "acknowledged_at": "2026-01-02T02:03:04-06:00",
        }
        self.bad_signature = False
        self.lose_reply = False

    def token(self, *, key=None, kid="hilum-relay", side="clinical", ttl=3600, **changes):
        return "Bearer " + crypto.issue_session(
            key or self.key, kid, {**RAD, "side": side, "method": "dev_jwt", **changes}, ttl=ttl
        )

    @property
    def issuer(self):
        return crypto.public_jwk(self.key, "hilum-relay")

    def request(self, r):
        self.requests.append(r)
        path = r.url.path
        if path == "/v1/jwks":
            return httpx.Response(
                200, json={"keys": [self.rad.public_jwk(), self.issuer, self.provider.public_jwk()]}
            )
        if path == "/v1/directory/agents":
            return httpx.Response(
                200,
                json={
                    "agents": [
                        {**PROVIDER, "kid": self.provider.kid, "public_jwk": self.provider.public_jwk()}
                    ]
                },
            )
        if path == "/v1/threads/" + self.tid:
            return httpx.Response(200, json=self.thread)
        if path == "/v1/threads/" + self.tid + "/messages":
            if r.method == "POST":
                self.messages.append(json.loads(r.content))
                if self.lose_reply:
                    self.lose_reply = False
                    raise httpx.ReadTimeout("Lost delivery response")
                return httpx.Response(202, json={"message_id": self.messages[-1]["message_id"]})
            return httpx.Response(
                200,
                json={"messages": [{"relay_seq": i, "envelope": m} for i, m in enumerate(self.messages, 1)]},
            )
        if path == f"/ext/openpacs/v1/threads/{self.tid}/acknowledgment-identity/{self.ack}":
            proof = crypto.sign(self.proof, self.key, "hilum-relay")
            if self.bad_signature:
                proof["actor_display"] = "Modified"
            return httpx.Response(200, json=proof)
        return httpx.Response(404)


@pytest.fixture
def relay():
    return RelayFixture()


@pytest.fixture
def service(tmp_path, monkeypatch, relay):
    monkeypatch.delenv("LLM_CHAOS_OFFLINE", raising=False)
    monkeypatch.delenv("PROVIDER_AGENT_URL", raising=False)
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "ollama")
    monkeypatch.setenv("DEMO_MODE", "live")
    monkeypatch.setenv("LIVE_LLM_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://model.test/v1")

    @contextmanager
    def start(**options):
        defaults = dict(
            profile="test",
            listen=False,
            traces=AgentTraceRecorder(None),
            keypair=relay.rad,
            fhir_base="",
            orthanc_url="",
            skills_path=tmp_path / "skills.sqlite3",
            transport=httpx.MockTransport(relay.request),
        )
        config = defaults | options
        upstream = config["transport"]

        async def route(req):
            if req.url.host != "model.test":
                return await upstream.handle_async_request(req)
            payload = json.loads(req.content)
            messages = payload["messages"]
            if messages[-1]["role"] == "tool":
                row = next(json.loads(m["content"])["series"][0] for m in messages if m.get("name") == "dicomweb_list_series")
                text = f"Series {row['number']} ({row['description']})"
            else:
                data = json.loads(messages[-1]["content"])
                term = "creatinine" if "creatinine" in data["question"].lower() else "enoxaparin"
                text = next((ref for ref, snippet in data["records"].items() if term in snippet.lower()), "NONE")
            return httpx.Response(200, json={"model": "fixture", "choices": [{"message": {"content": text}}]})

        config["transport"] = httpx.MockTransport(route)
        app = create_app(**config)
        with TestClient(app) as client:
            yield client

    return start
