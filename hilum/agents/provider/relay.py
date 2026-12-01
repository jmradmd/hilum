"""Authenticated relay sessions, receipt-bound signing, and role discovery."""
import asyncio
from collections import OrderedDict
import json
import os
import time
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from hilum.agents.runner import ClinicalGroundingGate
from hilum.agents.traces import AgentTraceRecorder, derive_trace_idempotency_key
from hilum.llm import LLMRouter, UnsignedTurnDraft, evidence
from hilum.llm.evidence import require
from hilum.llm.jcs import sha256_jcs
from hilum.sdk.py import Ed25519KeyPair, HilumClient, b64url_decode, generate_nonce, verify_envelope_or_raise
from .chart import Chart
from .orders import Orders
from .store import Store
from .settings import INSTITUTION, SENDER, ProviderError, forbidden

AUDIENCE = {"scope": "clinical_only"}
current_turn = ContextVar("provider_turn")


async def read_ref(ref):
    chart = current_turn.get().chart
    resource = await chart.read(ref)
    if (
        ref == chart.patient
        and "active_med_search_complete" in getattr(evidence, "ALLOWED_RESOURCE_CHECKS", ())
        and (await chart.absence())[0] == "absent"
    ):
        return {"resource": resource, "checks": {"active_med_search_complete": True}}
    return resource


async def peer_key(envelope):
    return await current_turn.get().peer_key(envelope)


def draft_for(kind, body, trigger=None):
    return UnsignedTurnDraft(kind, body, AUDIENCE, [], [], [], None, [], trigger or str(uuid4()),
                             "deterministic", "", "native")


def variant_label(body):
    labels = {item.get("label") for item in body.get("context_items", [])} & {"variant:3A", "variant:3B"}
    require(len(labels) <= 1, "Conflicting scenario variants")
    return labels.pop()[8:] if labels else None


def demo_key(directory, *, db_url=None):
    # Prefer a private per-service volume over shared relay_meta so private keys stay isolated.
    if directory:
        path = Path(directory) / "signing.jwk"
        if not path.exists():
            with NamedTemporaryFile(dir=directory, mode="w", encoding="utf-8") as temp:
                candidate = Ed25519KeyPair.generate("provider-" + uuid4().hex)
                json.dump(candidate.private_jwk(), temp)
                temp.flush()
                os.fsync(temp.fileno())
                try:
                    os.link(temp.name, path)
                except FileExistsError:
                    return Ed25519KeyPair.from_private_jwk(json.loads(path.read_bytes()))
        return Ed25519KeyPair.from_private_jwk(json.loads(path.read_bytes()))
    return Ed25519KeyPair.generate("provider-" + uuid4().hex)


class Service:
    def __init__(self, http, *, key=None, router=None, relay_transport=None, db_url=None):
        self.http = http
        self.relay_url = os.getenv("RELAY_URL", "http://relay:8100")
        self.fhir_base = os.getenv("WINTEHR_FHIR_BASE", "http://localhost:8888/fhir")
        self.demo = os.getenv("APP_PROFILE", "demo") in {"demo", "test"}
        self.db_url = db_url
        self.transport = relay_transport
        self.traces = AgentTraceRecorder(db_url)
        self.store = Store(db_url)
        self.orders = Orders(self.store)
        self.router = router or LLMRouter(
            mode="replay" if os.getenv("AGENT_RUNTIME", "").strip() == "replay" else None,
            chaos_check=self.traces.is_chaos_offline,
            http_client=http,
        )
        self.registration_lock = asyncio.Lock()
        self.registered = False
        self._seen_a2a_questions: OrderedDict[str, None] = OrderedDict()
        # Production deployments provision the registered private JWK through a secret mount.
        if key is None and (path := os.getenv("PROVIDER_SIGNING_JWK_FILE")):
            with open(path, encoding="utf-8") as secret:
                key = Ed25519KeyPair.from_private_jwk(json.load(secret))
        if key is None:
            if not self.demo:
                raise ValueError("Provider signing identity is required")
            key = demo_key(os.getenv("PROVIDER_STATE_DIR"), db_url=db_url)
        self.public_key = key.public_jwk()
        self.gate = ClinicalGroundingGate(key.private_jwk(), key.kid, fhir_verifier=read_ref,
            peer_answer_verifier=peer_key, trace_recorder=self.traces)

    def session(self, token):
        return HilumClient(self.relay_url, token, transport=self.transport, timeout=3)

    async def login(self, role, actor):
        async with self.session(None) as relay:
            response = await relay._http.post(
                "/v1/dev/login",
                json=dict(
                    role=role,
                    participant_id=SENDER["participant_id"] if actor == "agent" else "provider-bootstrap",
                    actor_type=actor,
                ),
            )
            response.raise_for_status()
            return response.json()["token"]

    async def service_token(self):
        token = os.getenv("PROVIDER_AGENT_TOKEN")
        if token:
            return token
        if not self.demo:
            raise ValueError("Provider relay session is required")
        return await self.login(SENDER["role"], "agent")

    async def register(self):
        async with self.registration_lock:
            if not self.registered:
                await self.register_key()
                self.registered = True

    async def register_key(self):
        async with self.session(None) as relay:
            agents = (await relay.list_agents())["agents"]
        if any(a["public_jwk"] == self.public_key and all(a[k] == v for k, v in SENDER.items()) for a in agents):
            return
        if not self.demo:
            raise ValueError("Provider signing identity is not registered")
        async with self.session(await self.login("admin", "human")) as admin:
            await admin.register_agent({**SENDER, "agent_id": SENDER["participant_id"], "public_jwk": self.public_key})

    async def identity(self, relay, token):
        try:
            header, payload, sig = token.split(".")
            meta = json.loads(b64url_decode(header))
            require(meta == {"alg": "EdDSA", "typ": "JWT", "kid": "hilum-relay"}, "Unknown session issuer")
            key, = [k for k in (await relay.get_jwks())["keys"] if k["kid"] == meta["kid"]]
            Ed25519PublicKey.from_public_bytes(b64url_decode(key["x"])).verify(
                b64url_decode(sig), (header + "." + payload).encode("ascii"))
            claims = json.loads(b64url_decode(payload))
            require(claims["iss"] == "hilum-relay" and claims["aud"] == "hilum-session"
                    and claims["iat"] <= time.time() < claims["exp"] and claims["side"] == "clinical"
                    and claims["actor_type"] == "human", "Invalid clinical session")
            return claims
        except (TypeError, KeyError, ValueError, InvalidSignature) as exc:
            raise forbidden() from exc

    def turn(self, relay, thread, identity=None, *, scenario_variant=None):
        chart = Chart(self.http, self.fhir_base, thread["patient_ref"], self.demo and not self.db_url,
                      self.orders.proposals, scenario_variant if self.demo else None)
        return Turn(self, relay, thread, chart, identity)

    async def scoped_turn(self, relay, thread, identity=None, *, request_variant=None):
        variant = None
        if self.demo and thread["patient_ref"] == "Patient/syn-patient-cased":
            variant = (request_variant or await self.store.variant(thread["thread_id"])
                       or thread.get("scenario_variant") or variant_label(thread))
            if not variant and relay:
                messages = (await relay.list_messages(thread["thread_id"]))["messages"]
                variant = next((v for entry in reversed(messages) if
                                entry["envelope"]["visibility"] == AUDIENCE and
                                (v := variant_label(entry["envelope"]["body"]))), None)
            if not variant and thread.get("accession"):
                variant = await self.store.variant(thread["accession"], by_accession=True)
        return self.turn(relay, thread, identity, scenario_variant=variant)


class Turn:
    def __init__(self, service, relay, thread, chart, identity):
        self.service, self.relay, self.thread, self.chart = service, relay, thread, chart
        self.id, self.identity = thread["thread_id"], identity
        self.peer = None

    async def messages(self):
        return [entry["envelope"] for entry in (await self.relay.list_messages(self.id))["messages"]]

    async def record(self, draft, tool, result, refs, *, duration_ms=0):
        ms = max(0, int(duration_ms or getattr(draft, "llm_latency_ms", 0) or getattr(draft, "latency_ms", 0) or 0))
        receipt = await self.service.traces.record(thread_id=self.id, in_reply_to=draft.trigger_id,
            role=SENDER["role"], runtime=draft.runtime, model=draft.model, tool_name=tool,
            result=result, duration_ms=ms, cited_refs=refs)
        draft.trace_hashes.append(receipt.tool_result_sha256)

    async def sign(self, draft, *, publish=True):
        await self.service.register()
        async with self.service.store.locked(self.id, "sign:clinical_only"):
            backlog = await self.messages()
            seq = max((m["sequence"] for m in backlog if m["sender"] == SENDER and m["visibility"] == AUDIENCE),
                      default=0) + 1
            authn = dict(issuer="hilum-provider", subject_sha256=sha256_jcs(SENDER["participant_id"]),
                         auth_time=datetime.now(UTC).isoformat(), method="dev_jwt")
            result = await self.service.gate.verify_and_sign(draft, thread_id=self.id, sender=SENDER,
                authn=authn, sequence=seq, nonce=generate_nonce())
            if not result.unlocked:
                raise ProviderError(503, "GROUNDING_REFUSED", "Unable to verify cited evidence")
            signed = result.signed_envelope
            if publish:
                deterministic_staging = (
                    draft.model == "deterministic" and draft.message_type in {"order_draft", "approval_request"}
                )
                if not deterministic_staging and await self.service.traces.is_chaos_offline():
                    raise ProviderError(503, "LLM_CHAOS_OFFLINE", "Signing suspended")
                try:
                    await self.relay.send_signed_envelope(self.id, signed)
                except httpx.TransportError:
                    # Re-check chaos offline before retrying non-deterministic envelopes.
                    if not deterministic_staging and await self.service.traces.is_chaos_offline():
                        raise ProviderError(503, "LLM_CHAOS_OFFLINE", "Signing suspended")
                    await self.relay.send_signed_envelope(self.id, signed)
            return signed

    async def publish(self, kind, body, *, refs=(), tool, result, trigger=None, duration_ms=0):
        draft = draft_for(kind, body, trigger)
        draft.cited_fhir_refs.extend(refs)
        await self.record(draft, tool, result, refs, duration_ms=duration_ms)
        return await self.sign(draft)

    async def discover(self):
        agents = (await self.relay.list_agents())["agents"]
        peers = [a for a in agents if a["role"] == "radiologist" and a["actor_type"] == "agent"
                 and a["kid"] != self.service.gate.kid]
        designated = [p for p in self.thread["participants"] if p["role"] == "radiologist"]
        if any(p["actor_type"] == "agent" for p in designated):
            peers = [a for a in peers if any(all(p[k] == a[k] for k in SENDER) for p in designated)]
        if not designated or len(peers) != 1:
            raise ProviderError(503, "PEER_UNAVAILABLE", "Radiologist agent unavailable or ambiguous")
        self.peer = peers[0]
        return self.peer

    async def peer_key(self, envelope):
        require(self.peer is not None and envelope in await self.messages(), "Peer answer missing from relay")
        peer = self.peer
        require(all(envelope["sender"][k] == peer[k] for k in SENDER)
                and envelope["signature"]["kid"] == peer["kid"], "Unexpected peer identity")
        key, = [k for k in (await self.relay.get_jwks())["keys"] if k == peer["public_jwk"]]
        verify_envelope_or_raise(envelope, key)
        rows = [r for r in await self.service.traces.list_for_thread(self.id) if r.message_id == envelope["message_id"]]
        require(any(r.tool_name == "grounding_gate" and r.status == "UNLOCKED" for r in rows)
                and all(r.kid == peer["kid"] and r.role == peer["role"] and r.in_reply_to == envelope["in_reply_to"]
                        for r in rows) and envelope["idempotency_key"] ==
                derive_trace_idempotency_key([r.tool_result_sha256 for r in rows], envelope["in_reply_to"]),
                "Unbound peer evidence")
        return key

    async def verify_approval(self, message, backlog):
        keys = (await self.relay.get_jwks())["keys"]
        key, = [k for k in keys if k["kid"] == message["signature"]["kid"]]
        verify_envelope_or_raise(message, key)
        sender = message["sender"]
        require(any(p == sender for p in self.thread["participants"]), "Approver is not a thread participant")
        directory = (await self.relay.list_agents())["agents"]
        cards = [a for a in directory if all(a[k] == sender[k] for k in SENDER)]
        if key["kid"] != "hilum-relay":
            require(any(a["public_jwk"] == key for a in cards), "Unbound approver signature")
        identities = [a["agent_card"] for a in cards]
        if self.identity and all(self.identity[k] == sender[k] for k in SENDER):
            identities.append(self.identity)
        for m in backlog:
            if (m["sender"] == sender and m["type"] == "status" and m["body"].get("code") == "acknowledged"
                    and m["thread_id"] == self.id and m["signature"]["kid"] == "hilum-relay"):
                relay_key, = [k for k in keys if k["kid"] == "hilum-relay"]
                verify_envelope_or_raise(m, relay_key)
                identities.append(m["body"])
        if identities:
            if not any(i.get("actor_credential") in INSTITUTION["accountable_credentials"]
                       and (i.get("actor_display") or "").strip() for i in identities):
                raise forbidden()
        elif not (key["kid"] == "hilum-relay" and sender["actor_type"] == "human"
                  and sender["role"] in INSTITUTION["accountable_roles"]):
            raise forbidden()

    def verify_provider_message(self, envelope):
        require(envelope["sender"] == SENDER and envelope["thread_id"] == self.id
                and envelope["visibility"] == AUDIENCE, "Message is outside the provider lane")
        verify_envelope_or_raise(envelope, self.service.public_key)
