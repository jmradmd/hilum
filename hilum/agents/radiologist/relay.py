"""Relay session verification, accountable receipts and authenticated role events."""

import asyncio
import json
import logging
import os
import stat
from contextlib import suppress
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

import httpx
import psycopg
import yaml
from websockets.exceptions import WebSocketException

from hilum.agents.runner import MAX_AUTONOMOUS_A2A_HOPS, count_autonomous_hops
from hilum.llm import EgressDeniedError, LLMProviderError, LLMTimeoutError, ReplayMissError
from hilum.llm.evidence import validator
from hilum.llm.signatures import verify_envelope
from hilum.relay.crypto import session_claims
from hilum.relay.errors import RelayError
from hilum.sdk.py import Ed25519KeyPair, HilumClient, subject_hash, verify_envelope_or_raise

from .delivery import Delivery, VariantStore
from . import consult
from .sources import ROOT, identifiers

LOG = logging.getLogger(__name__)
RELAY_KID = "hilum-relay"
INSTITUTION = yaml.safe_load((ROOT / "config/institution.yaml").read_text())
TEMPLATE = yaml.safe_load((ROOT / "config/question-library/core.v1.yaml").read_text())[
    "joint_commission_report_template"
]


def persistent_key(path, *, db_url=None, demo=False):
    # Keep signing keys isolated on the service's private filesystem rather than shared relay_meta.
    path = Path(path)
    if not path.exists():
        pair = Ed25519KeyPair.generate("radiologist-agent")
        jwk = pair.private_jwk()
        jwk["kid"] += "-" + sha256(jwk["x"].encode()).hexdigest()[:16]
        # Publish only the complete file, even when multiple workers start together.
        with NamedTemporaryFile(mode="w", dir=path.parent) as tmp:
            json.dump(jwk, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
            with suppress(FileExistsError):
                os.link(tmp.name, path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW)) as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise ValueError("Agent key file must be private and owned by the service")
        return Ed25519KeyPair.from_private_jwk(json.load(handle))


class Relay:
    def __init__(self, http, url, profile, transport=None):
        self.http, self.url, self.profile, self.transport = http, url.rstrip("/"), profile, transport

    async def read(self, path, bearer=None):
        headers = {"Authorization": bearer} if bearer else {}
        response = await self.http.get(self.url + path, headers=headers)
        response.raise_for_status()
        return response.json()

    async def issuer_key(self):
        keys = (await self.read("/v1/jwks"))["keys"]
        (issuer,) = [k for k in keys if k.get("kid") == RELAY_KID and "d" not in k]
        return issuer

    async def human(self, bearer):
        scheme, _, token = (bearer or "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise PermissionError("Clinician session required")
        try:
            claims = session_claims(token, await self.issuer_key())
            if (
                claims["side"] != "clinical"
                or claims["actor_type"] != "human"
                or not claims["participant_id"]
            ):
                raise ValueError("Expected clinical human")
            return claims
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, RelayError) as exc:
            raise PermissionError("Invalid clinician session") from exc

    async def thread(self, tid, bearer):
        claims = await self.human(bearer)
        try:
            thread = await self.read(f"/v1/threads/{UUID(tid)}", bearer)
            if thread["thread_id"] == tid and any(
                all(p[k] == claims[k] for k in ("participant_id", "actor_type", "role"))
                for p in thread["participants"]
            ):
                return thread
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise PermissionError("Thread access denied") from exc
        raise PermissionError("Thread access denied")

    async def statement(self, study_uid, request, bearer, sources):
        if not request.thread_id or not request.ack_id or not bearer:
            return None
        try:
            tid, ack = str(UUID(request.thread_id)), str(UUID(request.ack_id))
            thread = await self.thread(tid, bearer)
            proof = await self.read(f"/ext/openpacs/v1/threads/{tid}/acknowledgment-identity/{ack}", bearer)
            if not verify_envelope(proof, await self.issuer_key()):
                return None
            if (
                proof["thread_id"] != tid
                or proof["ack_id"] != ack
                or proof.get("message_id", ack) != ack
                or proof["actor_role"] not in INSTITUTION["accountable_roles"]
                or proof["actor_credential"] not in INSTITUTION["accountable_credentials"]
                or not proof["actor_display"].strip()
                or "rad_noted:" in json.dumps(proof).casefold()
                or type(proof["category"]) is not int
                or proof["category"] not in (1, 2, 3)
                or proof["category"] != thread["category"]
                or proof.get("study_instance_uid", study_uid) != study_uid
                or (request.accession and request.accession != thread["accession"])
            ):
                return None
            # The current relay receipt identifies its thread, whose accession must resolve uniquely.
            study = await sources.study(accession=thread["accession"], patient_ref=thread["patient_ref"])
            stamp = datetime.fromisoformat(proof["acknowledged_at"])
            if stamp.tzinfo is None or identifiers(study)[0] != study_uid:
                return None
            stamp = stamp.astimezone(UTC)
            return TEMPLATE.format(
                cat=proof["category"],
                name=proof["actor_display"],
                credential=proof["actor_credential"],
                role=proof["actor_role"],
                time=stamp.strftime("%H:%M:%S UTC"),
                date=stamp.date(),
                ack_id=ack,
            )
        except (ValueError, KeyError, TypeError, AttributeError, httpx.HTTPError, PermissionError):
            return None

    async def token(self, identity, env):
        if token := os.getenv(env):
            return token
        if self.profile not in {"demo", "test"}:
            raise PermissionError("Configured relay session required")
        response = await self.http.post(self.url + "/v1/dev/login", json=identity)
        response.raise_for_status()
        return response.json()["token"]

    def client(self, token):
        return HilumClient(self.url, token, transport=self.transport, timeout=4)

    async def agent_session(self, sender):
        token = await self.token(sender, "RAD_AGENT_TOKEN")
        claims = session_claims(token, await self.issuer_key())
        if any(claims[k] != v for k, v in sender.items()) or claims["side"] != "clinical":
            raise PermissionError("Wrong relay agent identity")
        return token, {
            "issuer": claims["iss"], "subject_sha256": subject_hash(claims["participant_id"]),
            "auth_time": datetime.fromtimestamp(claims["iat"], UTC).isoformat(), "method": claims["method"],
        }

    async def listen(self, worker):
        delay = 0.5
        sender = worker.turns.sender
        binding = {**sender, "agent_id": sender["participant_id"]}
        card = {**binding, "contract_version": "1.1.0", "service": "radiologist-agent"}
        while True:
            try:
                token, authn = await self.agent_session(sender)
                worker.turns.session_authn = authn
                async with self.client(token) as client:
                    registration = {**binding, "agent_card": card, "public_jwk": worker.turns.public}
                    existing = (await client.list_agents())["agents"]
                    if not any(all(a.get(k) == v for k, v in registration.items()) for a in existing):
                        admin = await self.token(
                            {
                                "role": "admin",
                                "participant_id": "radiologist-registry",
                                "actor_type": "human",
                            },
                            "RAD_REGISTRY_TOKEN",
                        )
                        async with self.client(admin) as registry:
                            await registry.register_agent(registration)
                    async for event in client.subscribe_role():
                        delay = 0.5
                        if event["type"] == "authenticated":
                            # The role socket starts at the current head. Recover the interval before subscription.
                            threads = (await client.list_threads(participant_id=sender["participant_id"]))[
                                "threads"
                            ]
                            for thread in threads:
                                if thread["state"] != "CLOSED":
                                    try:
                                        await worker.catch_up(client, thread["thread_id"], authn)
                                    except (
                                        EgressDeniedError,
                                        ReplayMissError,
                                        LLMProviderError,
                                        LLMTimeoutError,
                                        httpx.HTTPStatusError,
                                    ) as exc:
                                        LOG.warning(
                                            "Catch-up failed for thread %s (%s); continuing",
                                            thread["thread_id"],
                                            type(exc).__name__,
                                        )
                        elif (envelope := event.get("envelope")) and worker.question(envelope):
                            if envelope.get("thread_id") == event["thread_id"]:
                                try:
                                    await worker.handle(client, envelope, authn)
                                except httpx.HTTPStatusError as exc:
                                    if exc.response.status_code == 403:
                                        LOG.info("Role event is outside this agent's accessible threads")
                                    else:
                                        LOG.warning(
                                            "Role event rejected (%d); keeping subscription alive",
                                            exc.response.status_code,
                                        )
                                except (EgressDeniedError, ReplayMissError, LLMProviderError, LLMTimeoutError) as exc:
                                    LOG.warning("Role event model error (%s); keeping subscription alive", type(exc).__name__)
            except (
                httpx.HTTPError,
                OSError,
                TimeoutError,
                WebSocketException,
                PermissionError,
                RelayError,
                psycopg.Error,
                EgressDeniedError,
                ReplayMissError,
                LLMProviderError,
                ValueError,
                KeyError,
            ) as exc:
                LOG.warning(
                    "Role subscription interrupted (%s). Retrying in %.1fs", type(exc).__name__, delay
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, 20)


class RoleWorker:
    def __init__(self, turns, variants=None):
        self.turns = turns
        self.delivery = Delivery(turns)
        self.variants = variants if variants is not None else VariantStore()

    @staticmethod
    def question(obj):
        vis, actor, kind, body = obj["visibility"], obj["sender"], obj["type"], obj["body"]
        if vis.get("scope") != "clinical_only" or (vis.get("roles") and "radiologist" not in vis["roles"]):
            return False
        target = consult.addressed(obj)
        if kind in {"proposal", "question"} and target == "radiologist":
            return actor["role"] == "ordering_provider" or (actor["role"] == "radiologist" and actor["actor_type"] == "human")
        if kind == "question" and not target:
            return actor["role"] == "ordering_provider" and bool(body.get("text"))
        if kind == "answer":
            return bool(obj.get("in_reply_to")) and (actor["role"], actor["actor_type"]) in {
                ("radiologist", "human"), ("technologist", "agent")}
        if kind == "finding":
            return actor["role"] == "radiologist" and actor["actor_type"] == "human" and body["category"] in (1, 2)
        return kind == "status" and (
            (body["code"] == "reminder" and actor == consult.SYSTEM_SENDER and consult.milestone(obj) is not None)
            or (body["code"] == "report_signed" and actor["role"] == "radiologist" and actor["actor_type"] == "human"))

    @staticmethod
    async def verify(client, envelope):
        kid = envelope["signature"]["kid"]
        if kid == RELAY_KID:
            if envelope["sender"]["actor_type"] != "human" and envelope["sender"] != consult.SYSTEM_SENDER:
                raise ValueError("Unexpected relay-signed agent question")
            (key,) = [k for k in (await client.get_jwks())["keys"] if k["kid"] == kid]
        else:
            (record,) = [
                a
                for a in (await client.list_agents())["agents"]
                if a["kid"] == kid and all(a[k] == v for k, v in envelope["sender"].items())
            ]
            key = record["public_jwk"]
        verify_envelope_or_raise(envelope, key)

    async def catch_up(self, client, tid, authn):
        async with self.delivery.lock(tid):
            messages = await self.backlog(client, tid)
        answered = {m.get("in_reply_to") for m in messages if self.own_answer(m)}
        for question in messages:
            if self.question(question) and question["message_id"] not in answered:
                try:
                    await self.handle(client, question, authn)
                except (
                    EgressDeniedError,
                    ReplayMissError,
                    LLMProviderError,
                    LLMTimeoutError,
                    httpx.HTTPStatusError,
                ) as exc:
                    LOG.warning(
                        "Catch-up question %s on thread %s failed (%s); continuing",
                        question["message_id"],
                        tid,
                        type(exc).__name__,
                    )

    async def backlog(self, client, tid):
        rows = [r["envelope"] for r in (await client.list_messages(tid))["messages"]]
        pending = await self.delivery.pending(tid)
        if pending:
            if any(m["message_id"] == pending["message_id"] for m in rows):
                await self.delivery.delivered(tid)
            elif await self.submit(client, pending):
                rows.append(pending)
                await self.delivery.delivered(tid)
        return rows

    async def submit(self, client, envelope):
        if await self.turns.traces.is_chaos_offline():
            return False
        try:
            await client.send_signed_envelope(envelope["thread_id"], envelope)
        except httpx.HTTPStatusError as exc:
            # The original binding is immutable. An expired, unaccepted envelope must
            # not occupy the next sequence indefinitely or be silently signed again.
            if (
                exc.response.status_code != 401
                or exc.response.json().get("error", {}).get("code") != "CLOCK_SKEW"
            ):
                raise
            await self.turns.traces.record(
                thread_id=envelope["thread_id"],
                in_reply_to=envelope["in_reply_to"],
                role="radiologist",
                runtime="native",
                model="",
                tool_name="relay_delivery",
                result={"error": "CLOCK_SKEW", "message_id": envelope["message_id"]},
                status="ERROR",
                kid=envelope["signature"]["kid"],
            )
            await self.delivery.delivered(envelope["thread_id"])
            LOG.warning("Relay refused an expired answer. A new question is required for a fresh binding.")
            return False
        return True

    def own_answer(self, msg):
        return msg["sender"] == self.turns.sender

    async def scenario(self, tid, accession, rows):
        stored = await self.variants.get(tid, accession) if isinstance(self.variants, VariantStore) else self.variants.get((tid, accession))
        variant, policy = stored if stored is not None else (None, "ACR")
        if accession == "SYN-ACC-D002" and not variant:
            variant = next((i["label"][8:] for m in reversed(rows) for i in m["body"].get("context_items", [])
                            if i.get("label") in {"variant:3A", "variant:3B"}), None)
        return variant, policy

    async def handle(self, client, question, authn):
        if not self.question(question):
            return
        tid, trigger = question["thread_id"], question["message_id"]
        async with self.delivery.lock(tid):
            rows = await self.backlog(client, tid)
            existing = next((m for m in rows if self.own_answer(m) and m.get("in_reply_to") == trigger), None)
            if existing:
                return existing
            if question not in rows:
                return
            prior = rows[: rows.index(question)]
            finding = next(
                (
                    m
                    for m in reversed([*prior, question])
                    if m["type"] == "finding"
                    and m["thread_id"] == tid
                    and m["sender"]["role"] == "radiologist"
                    and m["sender"]["actor_type"] == "human"
                    and m["visibility"] == {"scope": "clinical_only"}
                ),
                None,
            )
            if not finding:
                return
            sequence = 1 + max(
                (
                    m["sequence"]
                    for m in rows
                    if m["sender"]["participant_id"] == self.turns.sender["participant_id"]
                    and m["visibility"] == {"scope": "clinical_only"}
                ),
                default=0,
            )
            try:
                await self.verify(client, question)
                await self.verify(client, finding)
                thread = await client.get_thread(tid)
                if thread["accession"] != finding["body"]["accession"]:
                    return
                if not any(p["role"] == self.turns.sender["role"] for p in thread["participants"]):
                    return
                legacy = question["type"] == "question" and (
                    not consult.addressed(question) or question["body"].get("text") == consult.STRINGS["judge_presets"]["Imaging"])
                if not legacy:
                    # Do not let unsigned context, a stale finding, or another thread drive a proposal.
                    if any(m["thread_id"] != tid for m in rows):
                        raise ValueError("Mixed thread history")
                    if question["type"] == "finding" and not any(p["role"] == "technologist" for p in thread["participants"]):
                        return
                    await self.verify_history(client, rows)
                    variant, policy = await self.scenario(tid, thread["accession"], [*prior, question])
                    task = consult.route(question, finding, thread, rows[rows.index(finding):], self.turns.sender, variant)
                    if not task:
                        return
                hops = count_autonomous_hops(rows, trigger)
                context = {}
                if hops >= MAX_AUTONOMOUS_A2A_HOPS:
                    context = dict(compose=consult.degraded, hops=hops)
                elif not legacy:
                    clinical_prior = [m for m in prior if m["visibility"] == {"scope": "clinical_only"}]
                    pos = {m["message_id"]: i for i, m in enumerate(clinical_prior)}
                    clinical_prior.sort(
                        key=lambda m: (
                            pos[m["in_reply_to"]] + 0.5
                            if m["sender"]["actor_type"] == "agent" and m.get("in_reply_to") in pos
                            else pos[m["message_id"]],
                            m["sender"]["role"],
                            m["type"],
                            pos[m["message_id"]],
                        )
                    )
                    history = [
                        {
                            "sender": consult.verified_sender(m),
                            "type": m["type"],
                            "verified_signed": True,
                            "body": m["body"],
                        }
                        for m in clinical_prior[-8:]
                    ]
                    context = dict(compose=consult.compose, task=task, variant=variant, policy=policy, history=history)
                answer = await self.delivery.prepare(question, finding, sequence, authn, thread["patient_ref"], **context)
            except (ValueError, KeyError) as exc:
                LOG.warning("Clinical turn refused (%s)", type(exc).__name__)
                return
            if answer and await self.submit(client, answer):
                await self.delivery.delivered(tid)
                if hops >= MAX_AUTONOMOUS_A2A_HOPS and self.turns.profile == "demo":
                    await client._request("POST", "/v1/demo/near-misses", body={
                        "thread_id": tid, "actor_role": "radiologist", "kind": "runaway_loop_halted",
                        "summary": answer["body"]["note"], "hops": hops})
                return answer

    async def verify_history(self, client, rows):
        jwks = (await client.get_jwks())["keys"]
        agents = (await client.list_agents())["agents"]
        for m in rows:
            validator().validate(m)
            kid, sender = m["signature"]["kid"], m["sender"]
            if kid == RELAY_KID and (sender["actor_type"] == "human" or sender == consult.SYSTEM_SENDER):
                (key,) = [k for k in jwks if k["kid"] == kid]
            elif sender == self.turns.sender and kid == self.turns.public["kid"]:
                key = self.turns.public
            else:
                (key,) = [a["public_jwk"] for a in agents if a["kid"] == kid and
                          all(a.get(k) == v for k, v in sender.items())]
            verify_envelope_or_raise(m, key)
