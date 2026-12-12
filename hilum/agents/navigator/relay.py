"""Persona-bound relay sessions, clinical dispatch and durable signed delivery."""

import asyncio
import json
import logging
import os
import random
import stat
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from copy import copy
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

import httpx
import psycopg
from websockets.exceptions import WebSocketException

from hilum.agents.radiologist.delivery import Delivery, DeliveryTraces
from hilum.agents.runner import ClinicalGroundingGate, MAX_AUTONOMOUS_A2A_HOPS, count_autonomous_hops
from hilum.agents.traces import AgentTraceRecorder
from hilum.llm import EgressDeniedError, LLMProviderError, ReplayMissError, UnsignedTurnDraft
from hilum.llm.evidence import require
from hilum.llm.spend import LiveBudgetExceeded
from hilum.relay.crypto import session_claims
from hilum.relay.errors import RelayError
from hilum.sdk.py import Ed25519KeyPair, HilumClient, generate_nonce, subject_hash, verify_envelope_or_raise
from .advocate import analyze, flagged, patient_input
from .coordination import (
    PRESETS, STEPS, ConversationRouter, approved_order, clinical_draft, committed_patient_reply, operation,
    step_count,
)
from .sources import Chart

LOG = logging.getLogger(__name__)
SENDER = {"participant_id": "navigator-agent", "role": "care_navigator", "actor_type": "agent"}
TECH = {"participant_id": "technologist-agent", "role": "technologist", "actor_type": "agent"}
CLINICAL = {"scope": "clinical_only"}
CURRENT_CHART = ContextVar("navigator_chart")
MODEL_ERRORS = (LiveBudgetExceeded, LLMProviderError, EgressDeniedError, ReplayMissError, TimeoutError)


class OutreachCancelled(Exception):
    """A committed patient response superseded the in-flight turn."""


async def fhir_verifier(ref):
    return await CURRENT_CHART.get().verify(ref)


def signing_key(db_url, demo, tech=False):
    configured = os.getenv("TECHNOLOGIST_SIGNING_JWK_FILE" if tech else "NAVIGATOR_SIGNING_JWK_FILE")
    if not configured and not demo:
        raise ValueError("A provisioned navigator signing key is required")
    # Keep private navigator keys strictly on the service's local volume, never in shared relay_meta.
    directory = os.getenv("NAVIGATOR_STATE_DIR")
    if not configured and not directory:
        if os.getenv("RELAY_URL"):
            raise ValueError("Relay registration requires persistent navigator identity")
        return Ed25519KeyPair.generate("sandbox-" + uuid4().hex)
    path = Path(configured) if configured else Path(directory) / ("tech-signing.jwk" if tech else "signing.jwk")
    if not configured and not path.exists():
        with NamedTemporaryFile(mode="w", dir=path.parent) as temp:
            prefix = "technologist-" if tech else "navigator-"
            json.dump(Ed25519KeyPair.generate(prefix + uuid4().hex).private_jwk(), temp)
            temp.flush()
            os.fsync(temp.fileno())
            with suppress(FileExistsError):
                os.link(temp.name, path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW)) as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError("Signing JWK must be a private regular file")
        return Ed25519KeyPair.from_private_jwk(json.load(handle))


async def messages(client, tid):
    return [entry["envelope"] for entry in (await client.list_messages(tid))["messages"]]


async def issuer_key(client):
    (key,) = [k for k in (await client.get_jwks())["keys"] if k["kid"] == "hilum-relay" and "d" not in k]
    return key


def emergency(message):
    kind, body = message["type"], message["body"]
    return (
        kind == "safety_net"
        or body.get("item_id") == "pe.symptom_confirm"
        or (message["sender"]["role"] in {"patient", "patient_proxy"} and flagged(body))
    )


async def verify_source(client, source):
    kid = source["signature"]["kid"]
    if kid == "hilum-relay":
        require(source["sender"]["actor_type"] != "agent", "Agent requires its registered key")
        key = await issuer_key(client)
    else:
        (record,) = [a for a in (await client.list_agents())["agents"]
                     if a["kid"] == kid and all(a[k] == v for k, v in source["sender"].items())]
        key = record["public_jwk"]
    verify_envelope_or_raise(source, key)


def preset_for(source):
    body = source.get("body", {})
    found = [i["label"][7:] for i in body.get("context_items", []) if i.get("label", "").startswith("policy:")]
    if body.get("proposal_type") == "request_scheduling" and (detail := body.get("details", {}).get("policy_preset")):
        found.append(detail)
    require(len(set(found)) <= 1, "Ambiguous scheduling policy")
    return found[0] if found else PRESETS["default_preset"]


class Service:
    def __init__(self, sender=SENDER, *, router=None, fhir_transport=None):
        require(sender in (SENDER, TECH), "Unknown clinical persona")
        self.url = os.getenv("RELAY_URL")
        self.db_url = os.getenv("HILUM_DB_URL")
        self.demo = os.getenv("APP_PROFILE", "demo") in {"demo", "test"}
        self.sender = sender
        self.agent_token = "TECHNOLOGIST_AGENT_TOKEN" if sender == TECH else "NAVIGATOR_AGENT_TOKEN"
        self.registered = False
        self.traces = DeliveryTraces(self.db_url) if self.db_url else AgentTraceRecorder(None)
        key = signing_key(self.db_url, self.demo, sender == TECH)
        self.public = key.public_jwk()
        self.gate = ClinicalGroundingGate(key.private_jwk(), key.kid, trace_recorder=self.traces,
                                          fhir_verifier=fhir_verifier)
        self.router = router or ConversationRouter(mode="replay" if os.getenv("AGENT_RUNTIME") == "replay" else None,
                                                   chaos_check=self.traces.is_chaos_offline)
        self.fhir_transport = fhir_transport
        self.delivery = Delivery(self)
        self.local = {}

    @asynccontextmanager
    async def session(self, token):
        if self.url:
            async with HilumClient(self.url, token, timeout=5) as client:
                yield client
        else:
            yield None

    async def token(self, env, role, actor):
        if token := os.getenv(env):
            return token
        if not self.demo:
            raise PermissionError(f"Missing {env}")
        pid = self.sender["participant_id"] if actor == "agent" else "navigator-bootstrap"
        async with httpx.AsyncClient(base_url=self.url, timeout=5, trust_env=False) as http:
            result = await http.post(
                "/v1/dev/login", json=dict(role=role, participant_id=pid, actor_type=actor)
            )
            result.raise_for_status()
            return result.json()["token"]

    async def register(self, client):
        card = {**self.sender, "may_acknowledge": False}
        if any(
            a["public_jwk"] == self.public
            and a["agent_card"] == card
            and all(a[k] == v for k, v in self.sender.items())
            for a in (await client.list_agents())["agents"]
        ):
            self.registered = True
            return
        token = await self.token("NAVIGATOR_REGISTRY_TOKEN", "admin", "human")
        async with self.session(token) as registry:
            await registry.register_agent(
                {
                    **self.sender,
                    "agent_id": self.sender["participant_id"],
                    "agent_card": card,
                    "public_jwk": self.public,
                }
            )
        self.registered = True

    @asynccontextmanager
    async def agent_session(self):
        token = await self.token(self.agent_token, self.sender["role"], "agent")
        async with self.session(token) as client:
            claims = session_claims(token, await issuer_key(client))
            require(claims["side"] == "clinical" and all(claims[k] == v for k, v in self.sender.items()),
                    "Mismatched clinical agent identity")
            await self.register(client)
            yield client, dict(issuer=claims["iss"], subject_sha256=subject_hash(claims["participant_id"]),
                               auth_time=datetime.fromtimestamp(claims["iat"], UTC).isoformat(),
                               method=claims["method"])

    async def paused(self, client, tid):
        if self.db_url:
            # One connection reads the thread breaker and the shared chaos switch together.
            async with self.traces._connect() as conn:
                cur = await conn.execute(
                    "SELECT t.circuit_breaker_open AS breaker, m.key IS NOT NULL AS has_chaos, m.value_json AS chaos "
                    "FROM threads t LEFT JOIN relay_meta m ON m.key='llm_chaos_offline' WHERE t.thread_id=%s",
                    (tid,),
                )
                row = await cur.fetchone()
            if row is None:
                raise ValueError("Thread safety state unavailable")
            return (row["breaker"] is not False or os.getenv("LLM_CHAOS_OFFLINE") == "1"
                    or (row["has_chaos"] and row["chaos"] not in (False, 0, "0", "false")))
        # A local test relay may expose the state; the v1 wire projection does not.
        thread = await client.get_thread(tid)
        return thread.get("circuit_breaker_open") is not False or await self.traces.is_chaos_offline()

    async def handle(self, client, event, authn):
        source = event.get("envelope", {})
        if not source or source["thread_id"] != event["thread_id"] or source["sender"] == self.sender:
            return
        if action := operation(source, self.sender["role"]):
            return await self.coordinate(client, source["thread_id"], authn, action, source=source)
        if self.sender == SENDER and committed_patient_reply([source]):
            tid = source["thread_id"]
            async with self.delivery.lock(tid):
                pending = await self.delivery.pending(tid)
                if pending and pending["body"].get("proposal_type") == "unreachable_patient_ladder":
                    if source in await messages(client, tid):
                        await verify_source(client, source)
                        await self.delivery.delivered(tid)
        if self.sender != SENDER or not patient_input(source) or flagged(source["body"]):
            return
        tid = source["thread_id"]
        async with self.delivery.lock(tid):
            backlog = await messages(client, tid)
            if source not in backlog or any(map(emergency, backlog)) or await self.paused(client, tid):
                return
            await verify_source(client, source)
            result = analyze(source["body"]["text"])
            trigger = source["message_id"]
            for kind in ("proposal", "status"):
                if pending := await self.delivery.pending(tid):
                    await self.deliver_pending(client, pending)
                    backlog = await messages(client, tid)
                existing = next(
                    (
                        m
                        for m in backlog
                        if m["sender"] == SENDER and m["type"] == kind and m.get("in_reply_to") == trigger
                    ),
                    None,
                )
                if not existing:
                    if await self.paused(client, tid):
                        return
                    if any(
                        r.message_id
                        for r in await self.traces.list_for_thread(tid)
                        if r.role == SENDER["role"] and r.in_reply_to == trigger
                    ):
                        LOG.warning("Undelivered navigator binding requires human follow-up")
                        return
                    sequence = 1 + max(
                        (
                            m["sequence"]
                            for m in backlog
                            if m["sender"] == SENDER and m["visibility"] == CLINICAL
                        ),
                        default=0,
                    )
                    existing = await self.prepare(tid, trigger, kind, result, sequence, authn)
                    if await self.paused(client, tid):
                        return
                    accepted = await self.submit(client, existing)
                    await self.delivery.delivered(tid)
                    if not accepted:
                        return
                    backlog.append(existing)
                # Each trigger has exactly one receipt binding. The reminder replies to its proposal.
                trigger = existing["message_id"]

    async def deliver_pending(self, client, envelope):
        tid = envelope["thread_id"]
        backlog = await messages(client, tid)
        if envelope in backlog:
            await self.delivery.delivered(tid)
            return envelope
        require(not any(map(emergency, backlog)) and not await self.paused(client, tid),
                "Non-emergency coordination paused")
        if (await client.get_thread(tid))["state"] != "CLOSED":
            if (envelope["body"].get("proposal_type") == "unreachable_patient_ladder"
                    and committed_patient_reply(await messages(client, tid))):
                await self.delivery.delivered(tid)
                return {"status": "cancelled"}
            try:
                accepted = await self.submit(client, envelope)
            except httpx.HTTPStatusError as exc:
                if (exc.response.status_code != 409 or exc.response.json().get("error", {}).get("code") != "THREAD_CLOSED"):
                    raise
            else:
                await self.delivery.delivered(tid)
                require(accepted, "Clinical reply expired before delivery")
                return envelope
        # A concurrent order signature can close the communication loop during generation.
        # Keep the bound readiness card in the durable outbox for subsequent read-only requests.
        if envelope["body"].get("proposal_type") == "scheduling_readiness":
            return envelope
        await self.delivery.delivered(tid)
        raise ValueError("Thread is closed")

    async def sign_clinical(self, client, thread, source, backlog, action, preset, authn, *, enqueue):
        tid, trigger, role = thread["thread_id"], source["message_id"], self.sender["role"]
        seq = 1 + max((m["sequence"] for m in backlog if m["sender"] == self.sender and m["visibility"] == CLINICAL),
                      default=0)

        async def sign(traces):
            async with httpx.AsyncClient(transport=self.fhir_transport, timeout=3, trust_env=False) as http:
                chart = Chart(http, thread["patient_ref"], allow_seed=self.demo)
                draft = await clinical_draft(self, traces, chart, thread, source, backlog, action, preset)
                if action == "unreachable-step" and committed_patient_reply(await messages(client, tid)):
                    raise OutreachCancelled
                require(not await self.paused(client, tid), "Non-emergency coordination paused")
                gate = copy(self.gate)
                gate.traces = traces
                context = CURRENT_CHART.set(chart)
                try:
                    decision = await gate.verify_and_sign(draft, thread_id=tid, sender=self.sender, authn=authn,
                                                          sequence=seq, nonce=generate_nonce())
                finally:
                    CURRENT_CHART.reset(context)
                require(decision.unlocked, "Grounding gate refused coordination reply")
                return decision.signed_envelope

        if not enqueue:
            # An uncommitted read-only card never reaches the relay, so its receipts stay out of agent_traces.
            envelope = await sign(AgentTraceRecorder(None))
        elif self.delivery.store:
            async with self.traces.signing_transaction(tid, trigger, role) as tx:
                envelope = await sign(tx)
                await tx.enqueue(envelope)
        else:
            envelope = await sign(self.traces)
            self.delivery.memory[tid] = envelope
        return envelope

    def committed_readiness(self, backlog, source, preset):
        """Return the latest committed readiness card if it already covers this approved order and policy."""
        cards = [m for m in backlog if m["sender"] == self.sender and m["type"] == "proposal"
                 and m["body"].get("proposal_type") == "scheduling_readiness"]
        if not cards or cards[-1]["body"].get("details", {}).get("policy_preset") != preset:
            return None
        order = approved_order(source or {}, backlog)
        cited = {r for item in cards[-1]["body"].get("context_items", []) for r in item.get("fhir_refs", [])
                 if r.startswith("ServiceRequest/") and "/_history/" in r}
        if cited != ({order} if order else set()):
            return None
        verify_envelope_or_raise(cards[-1], self.public)
        return cards[-1]

    async def human_trigger(self, client, human, tid, action, preset, index):
        if action == "unreachable-step":
            kind = "status"
            body = {"code": "reminder", "note": "unreachable_patient_ladder:" + STEPS[index][0]}
            key = "unreachable:" + STEPS[index][0]
        else:
            kind = "question"
            items = [{"label": "to:" + self.sender["role"], "fhir_refs": []}]
            if action == "schedule-readiness":
                items.append({"label": "policy:" + preset, "fhir_refs": []})
            body = {"text": action.replace("-", " "), "context_items": items}
            key = str(uuid4())
        receipt = await human.human_action(tid, dict(action="post", type=kind, visibility=CLINICAL,
                                                     body=body, idempotency_key=key))
        backlog = await messages(client, tid)
        source = next((m for m in backlog if m["message_id"] == receipt["message_id"]), None)
        require(source is not None, "Clinical request was not committed")
        return source, backlog

    async def coordinate(self, client, tid, authn, action, *, source=None, human=None, preset=None):
        role = self.sender["role"]
        async with self.delivery.lock(tid):
            thread = await client.get_thread(tid)
            require(thread["thread_id"] == tid and self.sender in thread["participants"], "Agent is not a member")
            backlog = await messages(client, tid)
            if source is not None:
                require(source in backlog, "Uncommitted coordination request")
            if action == "unreachable-step":
                if committed_patient_reply(backlog):
                    if (pending := await self.delivery.pending(tid)) and pending["body"].get(
                        "proposal_type") == "unreachable_patient_ladder":
                        await self.delivery.delivered(tid)
                    return {"status": "cancelled"}
                require(any(p["role"] in {"patient", "patient_proxy"} for p in thread["participants"]),
                        "No patient outreach on this thread")
            require(not any(map(emergency, backlog)) and not await self.paused(client, tid),
                    "Non-emergency coordination paused")
            closed = thread["state"] == "CLOSED"
            require(not closed or action == "schedule-readiness", "Thread is closed")
            if action == "schedule-readiness":
                require(thread["accession"] == "SYN-ACC-C001", "Not an incidental scheduling thread")
            preset = preset or (preset_for(source) if source else PRESETS["default_preset"])
            require(preset in PRESETS["presets"], "Unknown institution policy")
            pending = await self.delivery.pending(tid)
            if pending:
                result = await self.deliver_pending(client, pending)
                if (closed and pending["body"].get("proposal_type") == "scheduling_readiness"
                        and pending["body"]["details"]["policy_preset"] == preset
                        and (source is None or pending["in_reply_to"] == source["message_id"])):
                    return result
                backlog = await messages(client, tid)

            if not source and action != "unreachable-step":
                latest = next((m for m in reversed(backlog) if operation(m, role) == action), None)
                if latest and (action != "schedule-readiness" or preset_for(latest) == preset):
                    source = latest
            if source:
                await verify_source(client, source)
                existing = next((m for m in backlog if m["sender"] == self.sender
                                 and m.get("in_reply_to") == source["message_id"]), None)
                if existing:
                    verify_envelope_or_raise(existing, self.public)
                    if action != "tech-location-check" or human is None:
                        return existing
                    # A human asking again needs a current location, not the last signed observation.
                    source = None
                if closed and pending and human is not None:
                    source = None
            if action == "schedule-readiness" and (card := self.committed_readiness(backlog, source, preset)):
                return card
            index = step_count(backlog, self.sender) if action == "unreachable-step" else 0
            if index == len(STEPS):
                return {"status": "complete"}
            ephemeral = False
            if not source:
                require(human is not None, "Missing clinical trigger")
                if closed:
                    # A direct read of a closed thread is a new HTTP turn, not a fictional relay event.
                    source = {"message_id": str(uuid4()), "body": {}}
                    ephemeral = True
                else:
                    source, backlog = await self.human_trigger(client, human, tid, action, preset, index)
                    await verify_source(client, source)
            if not ephemeral:
                require(source["thread_id"] == tid and operation(source, role) == action, "Trigger mismatch")
                hops = count_autonomous_hops(backlog, source["message_id"])
                if hops >= MAX_AUTONOMOUS_A2A_HOPS:
                    await self.halt_loop(client, tid, source["message_id"], hops)
                    raise ValueError("Six autonomous hops reached; clinician review required")
            enqueue = not ephemeral and not (closed and pending)
            try:
                envelope = await self.sign_clinical(client, thread, source, backlog, action, preset, authn, enqueue=enqueue)
            except OutreachCancelled:
                return {"status": "cancelled"}
            if not enqueue:
                require(not await self.paused(client, tid), "Non-emergency coordination paused")
                return envelope
            return await self.deliver_pending(client, envelope)

    async def halt_loop(self, client, tid, trigger, hops):
        role = self.sender["role"]
        if any(r.in_reply_to == trigger and r.role == role and r.tool_name == "hop_limit"
               for r in await self.traces.list_for_thread(tid)):
            return
        review = dict(thread_id=tid, kind="runaway_loop_halted", actor_role=role, hops=hops,
                      summary="Autonomous reply limit reached; clinician review required.")
        if os.getenv("APP_PROFILE", "demo") == "demo" and self.url:
            await client._request("POST", "/v1/demo/near-misses", body=review)
        await self.traces.record(thread_id=tid, in_reply_to=trigger, role=role, runtime="native", model="",
                                 tool_name="hop_limit", result=review, status="DENIED")
        LOG.warning("%s halted a six-hop conversation for human review", role)

    async def submit(self, client, envelope):
        try:
            await client.send_signed_envelope(envelope["thread_id"], envelope)
        except httpx.HTTPStatusError as exc:
            if (
                exc.response.status_code != 401
                or exc.response.json().get("error", {}).get("code") != "CLOCK_SKEW"
            ):
                raise
            await self.traces.record(
                thread_id=envelope["thread_id"],
                in_reply_to=envelope["in_reply_to"],
                role=self.sender["role"],
                runtime="native",
                model="",
                tool_name="relay_delivery",
                result={"error": "CLOCK_SKEW", "message_id": envelope["message_id"]},
                status="ERROR",
            )
            LOG.warning("Navigator message expired before delivery; a new request is required")
            return False
        return True

    async def prepare(self, tid, trigger, kind, result, sequence, authn):
        require(self.sender == SENDER, "Patient barrier handling requires the navigator persona")

        async def sign(traces):
            receipt = await traces.record(
                thread_id=tid,
                in_reply_to=trigger,
                role=SENDER["role"],
                runtime="native",
                model="",
                tool_name="navigator_" + kind,
                result=result,
            )
            draft = UnsignedTurnDraft(
                kind,
                result[kind],
                CLINICAL,
                [],
                [],
                [],
                None,
                [receipt.tool_result_sha256],
                trigger,
                "",
                "deterministic",
                "native",
            )
            gate = copy(self.gate)
            gate.traces = traces
            decision = await gate.verify_and_sign(
                draft, thread_id=tid, sender=SENDER, authn=authn, sequence=sequence, nonce=generate_nonce()
            )
            if not decision.unlocked:
                raise ValueError("Navigator grounding gate refused publication")
            return decision.signed_envelope

        if self.delivery.store:
            async with self.traces.signing_transaction(tid, trigger, SENDER["role"]) as tx:
                envelope = await sign(tx)
                await tx.enqueue(envelope)
        else:
            envelope = await sign(self.traces)
            self.delivery.memory[tid] = envelope
        return envelope

    async def listen(self):
        delay = 1
        while True:
            try:
                async with self.agent_session() as (client, authn):
                    async for event in client.subscribe_role():
                        if event["type"] == "authenticated":
                            for thread in (await client.list_threads())["threads"]:
                                if thread["state"] != "CLOSED":
                                    for m in await messages(client, thread["thread_id"]):
                                        await self.dispatch(
                                            client, {"thread_id": thread["thread_id"], "envelope": m}, authn
                                        )
                            delay = 1
                        else:
                            await self.dispatch(client, event, authn)
            except (
                httpx.HTTPError,
                WebSocketException,
                OSError,
                psycopg.Error,
                ValueError,
                RelayError,
            ) as exc:
                LOG.warning("Navigator subscription interrupted (%s)", type(exc).__name__)
            await asyncio.sleep(min(20, delay * random.uniform(0.8, 1.2)))
            delay = min(delay * 2, 20)

    async def dispatch(self, client, event, authn):
        try:
            await self.handle(client, event, authn)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 403:
                raise
            LOG.info("Navigator event outside authorized membership")
        except ValueError as exc:
            LOG.warning("Unverifiable %s event (%s)", self.sender["role"], type(exc).__name__)
        except MODEL_ERRORS as exc:
            LOG.warning("%s clinical turn unavailable (%s)", self.sender["role"], type(exc).__name__)
