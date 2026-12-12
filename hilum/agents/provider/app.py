"""Wave 1 ordering provider HTTP and relay role-event entry points."""
import asyncio
import logging
import os
import random
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Literal
from uuid import UUID

import httpx
import psycopg
from fastapi import Depends, FastAPI, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response, StreamingResponse
from psycopg.rows import dict_row
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator
from websockets.exceptions import WebSocketException

from hilum.agents.runner import DETERMINISTIC_FALLBACK
from hilum.llm import ChaosOfflineError, EgressDeniedError, LLMProviderError, LLMTimeoutError, ReplayMissError
from hilum.llm.jcs import canonicalize
from hilum.llm.spend import LiveBudgetExceeded
from .ask import Ask, a2a_chart_qa
from .chart import patient_first_name
from .followup import PRESETS, activate_order, coordinate, incidental, react
from .relay import SENDER, Service, current_turn
from .settings import ER, ProviderError, forbidden

log = logging.getLogger(__name__)
PREFIX = "/pr/v1/threads/{id}"
_ROLE_ALIASES = {"provider": "ordering_provider", "care_team": "care_navigator", "scheduler": "care_navigator"}


def _canonical_role(role: str) -> str:
    return _ROLE_ALIASES.get(role, role)


def _same_member(identity: dict, participant: dict) -> bool:
    return (
        identity.get("participant_id") == participant.get("participant_id")
        and identity.get("actor_type") == participant.get("actor_type")
        and _canonical_role(str(identity.get("role", ""))) == _canonical_role(str(participant.get("role", "")))
    )


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_request_id: str = Field(min_length=1, max_length=256)
    question: str = Field(min_length=1, max_length=4000)


class A2AChartQARequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question_envelope: dict
    patient_ref: str = Field(min_length=1, max_length=128)
    accession: str | None = Field(default=None, max_length=128)
    question: str = Field(min_length=1, max_length=4000)


class DraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    orderset: Literal["pe", "critical_pe", "adrenal_incidentaloma"]
    only: list[str] | None = Field(default=None)
    client_request_id: str | None = Field(default=None, min_length=1, max_length=256)


class ActivateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_id: UUID
    target_id: str | None = None
    subject_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class VariantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thread_id: UUID | None = None
    accession: str | None = None
    policy_preset: Literal["ACR", "NY", "TX"] | None = None
    scenario_variant: Literal["3A", "3B"] = Field(validation_alias=AliasChoices("scenario_variant", "variant"))

    @field_validator("thread_id", mode="before")
    @classmethod
    def _empty_thread_id(cls, value):
        return None if value == "" else value


class ConsultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topic: Literal["adrenal", "pancreatic_cyst"] = "adrenal"


class SchedulingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy_preset: Literal["ACR", "NY", "TX"] = PRESETS["default_preset"]
    approval_id: UUID | None = None


class ReferrerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["aware_no_call", "available_now", "callback_window"]


async def authorized(request: Request):
    request.state.start = time.monotonic()
    header = request.headers.get("Authorization", "").split()
    if len(header) != 2 or header[0].lower() != "bearer":
        raise forbidden()
    service = request.app.state.provider
    async with service.session(header[1]) as relay:
        identity = await service.identity(relay, header[1])
        yield relay, identity


async def member_thread(relay, identity, id):
    thread = await relay.get_thread(str(id))
    if thread["thread_id"] != str(id) or not any(_same_member(identity, p) for p in thread["participants"]):
        raise forbidden()
    return thread


async def clinical_turn(request: Request, id: UUID, auth=Depends(authorized)):
    relay, identity = auth
    thread = await member_thread(relay, identity, id)
    turn = await request.app.state.provider.scoped_turn(relay, thread, identity)
    token = current_turn.set(turn)
    try:
        yield turn
    finally:
        current_turn.reset(token)


def provider_trigger(message):
    kind, body = message.get("type"), message.get("body", {})
    if kind == "approval":
        return body.get("decision") == "approved" and body.get("gate_type") == "order_draft"
    if kind == "status":
        return body.get("code") in {"report_signed", "reminder"}
    return kind in {"proposal", "answer"} and message["sender"] != SENDER


async def activate_event(service, relay, thread, message):
    if not provider_trigger(message):
        return
    turn = await service.scoped_turn(relay, thread)
    token = current_turn.set(turn)
    try:
        if message["type"] == "approval":
            return await activate_order(turn, message["message_id"], message["body"]["target_id"],
                                        message["body"]["subject_hash"])
        return await react(turn, message)
    finally:
        current_turn.reset(token)


async def listen(service):
    """Reconcile committed triggers on reconnect, then consume new role events."""
    delay = 0.5
    while True:
        try:
            await service.register()
            async with service.session(await service.service_token()) as relay:
                async for event in relay.subscribe_role():
                    if event["type"] == "authenticated":
                        threads = (await relay.list_threads())["threads"]
                        for thread in threads:
                            backlog = (await relay.list_messages(thread["thread_id"]))["messages"]
                            for entry in backlog:
                                await handle_event(service, relay, thread, entry["envelope"])
                        delay = 0.5
                    elif provider_trigger(event.get("envelope", {})):
                        try:
                            thread = await relay.get_thread(event["thread_id"])
                        except httpx.HTTPStatusError as exc:
                            if exc.response.status_code != 403:
                                raise
                            log.info("Provider is not enrolled in role-feed thread %s", event["thread_id"])
                            continue
                        await handle_event(service, relay, thread, event["envelope"])
        except (WebSocketException, OSError, httpx.HTTPError, psycopg.Error, ValueError) as exc:
            log.warning("Provider role subscription unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(min(20, delay * random.uniform(0.8, 1.2)))
        delay = min(delay * 2, 20)


async def handle_event(service, relay, thread, message):
    try:
        await activate_event(service, relay, thread, message)
    except ProviderError as exc:
        log.warning("Provider action declined for %s (%s)", message["message_id"], exc.code)
    except ValueError:
        log.warning("Unverifiable provider trigger %s", message["message_id"])
    except ReplayMissError:
        log.warning("Missing replay exchange for provider trigger %s", message["message_id"])
    except (LiveBudgetExceeded, ChaosOfflineError, LLMProviderError, LLMTimeoutError, EgressDeniedError) as exc:
        log.warning("Provider model unavailable for trigger %s (%s)", message["message_id"], type(exc).__name__)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code >= 500:
            raise
        log.warning("Provider trigger %s rejected upstream (%d)", message["message_id"], exc.response.status_code)


def _summary_from_rows(thread, gates, timer):
    waiting = thread["state"] == "CREATED" and all(
        g["gate_type"] == "finding_ack" and g["target_id"] == thread["thread_id"] for g in gates)
    state = 2
    if waiting:
        state = 0
    elif gates or thread["state"] in {"OPENED", "DELIVERED", "ESCALATED", "EXPIRED"}:
        state = 1
    return dict(open_gates=gates, progressive_state=state, active_timer=timer,
                urgency={"category": thread["category"], "due_at": timer["due_at"] if timer else None})


async def batch_summaries(service, threads):
    if not threads:
        return []
    gates_by_tid = {str(t["thread_id"]): list(t.get("open_gates") or []) for t in threads}
    timer_by_tid = {str(t["thread_id"]): t.get("active_timer") for t in threads}
    if service.db_url:
        tids = [UUID(str(t["thread_id"])) for t in threads]
        gates_by_tid = {str(t["thread_id"]): [] for t in threads}
        timer_by_tid = {str(t["thread_id"]): None for t in threads}
        async with await psycopg.AsyncConnection.connect(service.db_url, row_factory=dict_row) as conn:
            cur = await conn.execute(
                """SELECT thread_id, gate_type, target_id, subject_hash, category FROM open_gates
                   WHERE thread_id = ANY(%s::uuid[]) AND status='OPEN'
                   ORDER BY created_at, gate_id""",
                (tids,),
            )
            for row in await cur.fetchall():
                tid = str(row["thread_id"])
                if tid in gates_by_tid:
                    gates_by_tid[tid].append({k: v for k, v in row.items() if k != "thread_id"})
            cur = await conn.execute(
                """SELECT DISTINCT ON (thread_id) thread_id, category, timer_kind, level, due_at, status
                   FROM escalation_timers
                   WHERE thread_id = ANY(%s::uuid[]) AND status='ACTIVE'
                   ORDER BY thread_id, due_at""",
                (tids,),
            )
            for row in await cur.fetchall():
                tid = str(row["thread_id"])
                if tid in timer_by_tid:
                    timer_by_tid[tid] = {k: v for k, v in row.items() if k != "thread_id"}
    return [
        _summary_from_rows(t, gates_by_tid[str(t["thread_id"])], timer_by_tid[str(t["thread_id"])])
        for t in threads
    ]


async def summaries(service, thread):
    return (await batch_summaries(service, [thread]))[0]


def create_app(*, service=None):
    http = None
    if service is None:
        http = httpx.AsyncClient(timeout=8, trust_env=False)
        service = Service(http, db_url=os.getenv("HILUM_DB_URL"))

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(listen(service))
        app.state.listener_tasks = [task]
        app.state.shutting_down = False
        try:
            yield
        finally:
            app.state.shutting_down = True
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if http is not None:
                await http.aclose()

    app = FastAPI(title="Ordering Provider Agent", version="1.1.0", lifespan=lifespan)
    app.state.provider = service

    def error(status, code, message):
        return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)

    @app.exception_handler(ProviderError)
    async def provider_error(request, exc):
        return error(exc.status, exc.code, str(exc))

    @app.exception_handler(LiveBudgetExceeded)
    async def budget_exceeded(request, exc):
        return error(503, "LLM_BUDGET_EXCEEDED", "Live model call budget exceeded")

    @app.exception_handler(ReplayMissError)
    async def replay_miss(request, exc):
        return error(503, "REPLAY_MISS", str(exc))

    @app.exception_handler(httpx.HTTPError)
    async def upstream_error(request, exc):
        if isinstance(exc, httpx.HTTPStatusError):
            if exc.response.status_code in {401, 403}:
                return error(403, "NOT_PERMITTED", "Clinical access denied")
            if exc.response.status_code == 409:
                return JSONResponse(exc.response.json(), status_code=409)
        return error(503, "UPSTREAM_UNAVAILABLE", "A required service is unavailable")

    @app.exception_handler(ValueError)
    async def invalid_evidence(request, exc):
        return error(503, "EVIDENCE_UNVERIFIED", "Evidence verification failed")

    @app.get("/healthz")
    async def health():
        mode = getattr(service.router, "mode", None)
        payload = dict(
            ok=True, service="provider-agent", contract_version="1.1.0", role=SENDER["role"],
            demo_mode="replay" if mode == "replay" else "live",
            agent_runtime="replay" if mode == "replay" else (os.getenv("AGENT_RUNTIME", "").strip() or "native"),
            agent_id=SENDER["participant_id"], kid=service.gate.kid,
        )
        if not getattr(app.state, "shutting_down", False) and any(
            t.done() for t in getattr(app.state, "listener_tasks", ())
        ):
            return JSONResponse({**payload, "ok": False}, status_code=503)
        return payload

    @app.get("/pr/v1/inbox")
    async def inbox(auth=Depends(authorized)):
        relay, identity = auth
        offline = await service.traces.is_chaos_offline()
        matched = [
            thread
            for thread in (await relay.list_threads())["threads"]
            if thread["state"] != "CLOSED" and any(_same_member(identity, p) for p in thread["participants"])
        ]
        by_patient: dict[str, dict] = {}
        for thread in matched:
            by_patient.setdefault(thread["patient_ref"], thread)
        patients_loaded, metas = await asyncio.gather(
            asyncio.gather(*(service.turn(relay, t).chart.open() for t in by_patient.values())),
            batch_summaries(service, matched),
        )
        patients_by_ref = dict(zip(by_patient, patients_loaded, strict=True))
        threads = [
            {
                **thread,
                **meta,
                "chaos_offline": offline,
                "patient_first_name": patient_first_name(patients_by_ref[thread["patient_ref"]], thread["accession"]),
                "patient": {k: patients_by_ref[thread["patient_ref"]].get(k)
                            for k in ("id", "name", "birthDate", "gender", "identifier")},
            }
            for thread, meta in zip(matched, metas, strict=True)
        ]
        return {"threads": threads, "chaos_offline": offline, "llm_chaos_offline": offline}

    @app.get(PREFIX + "/context")
    async def context(turn=Depends(clinical_turn)):
        patient = await turn.chart.open()
        offline = await service.traces.is_chaos_offline()
        meta = await summaries(service, turn.thread)
        claims = await turn.chart.claims()
        source = "seed" if turn.chart.offline else "fhir"
        matches = [
            {
                "ref": claim["fhir_refs"][0],
                "template_key": claim["template"],
                "slots": claim.get("fields", {}),
                "display": claim.get("text", ""),
            }
            for claim in claims
            if claim.get("fhir_refs")
        ]
        return {**turn.thread, **meta, "patient": patient,
                "patient_first_name": patient_first_name(patient, turn.thread["accession"]),
                "chart_source": source, "fhir_source": source,
                "nearest_er": ER, "claims": claims, "record_matches": matches,
                "chaos_offline": offline, "llm_chaos_offline": offline,
                "chaos_offline_badge": DETERMINISTIC_FALLBACK if offline else None,
                "due_at": meta["urgency"]["due_at"],
                "timer_status": meta["active_timer"]["status"] if meta["active_timer"] else None}

    @app.post("/pr/v1/a2a/chart-qa")
    async def a2a_chart(body: A2AChartQARequest):
        result = await a2a_chart_qa(
            service,
            question_envelope=body.question_envelope,
            patient_ref=body.patient_ref,
            accession=body.accession,
            question=body.question,
        )
        return Response(canonicalize(result), media_type="application/json")

    @app.post(PREFIX + "/ask")
    async def ask(body: AskRequest, request: Request, turn=Depends(clinical_turn)):
        ask_turn = Ask(turn, body.question, body.client_request_id, request.state.start)
        result = await service.store.cached_response(turn.id, body.client_request_id, ask_turn.run)
        return Response(canonicalize(result), media_type="application/json")

    @app.post(PREFIX + "/draft-orders", status_code=201)
    async def draft_orders(body: DraftRequest, turn=Depends(clinical_turn)):
        async with service.store.locked(turn.id, "orders"):
            await turn.chart.open()
            return await service.orders.stage(turn, body.orderset, only=body.only)

    @app.post(PREFIX + "/orders/activate")
    async def activate(body: ActivateRequest, turn=Depends(clinical_turn)):
        return await activate_order(turn, str(body.approval_id), body.target_id, body.subject_hash)

    @app.post("/pr/v1/demo/scenario-variant")
    async def scenario_variant(body: VariantRequest, auth=Depends(authorized)):
        if not service.demo:
            raise ProviderError(404, "NOT_FOUND", "Demo endpoint unavailable")
        accession = "SYN-ACC-D002"
        if body.accession not in (None, accession):
            raise ProviderError(409, "VARIANT_MISMATCH", "Scenario variants require Case D")
        if body.thread_id is None:
            if body.accession:
                await service.store.variant(accession, body.scenario_variant, by_accession=True)
        else:
            thread = await member_thread(*auth, body.thread_id)
            if thread["patient_ref"] != "Patient/syn-patient-cased" or thread["accession"] != accession:
                raise ProviderError(409, "VARIANT_MISMATCH", "Scenario variants require Case D")
            await service.store.variant(thread["thread_id"], body.scenario_variant)
        return {"thread_id": body.thread_id, "scenario_variant": body.scenario_variant}

    @app.post(PREFIX + "/incidental-review")
    async def incidental_review(turn=Depends(clinical_turn)):
        trigger = next((m for m in reversed(await turn.messages()) if m["type"] == "status"
                        and m["body"]["code"] == "report_signed"), None)
        return await coordinate(turn, "incidental_provider", message=trigger)

    @app.post(PREFIX + "/consult-radiology")
    async def consult_radiology(body: ConsultRequest | None = None, turn=Depends(clinical_turn)):
        return await coordinate(turn, "consult_radiology", topic=(body or ConsultRequest()).topic)

    @app.post(PREFIX + "/request-scheduling")
    async def request_scheduling(body: SchedulingRequest | None = None, turn=Depends(clinical_turn)):
        request = body or SchedulingRequest()
        if not incidental(turn.thread):
            raise ProviderError(409, "SCENARIO_MISMATCH", "Not the incidental follow-up thread")
        if turn.thread["state"] == "CLOSED":
            raise ProviderError(409, "THREAD_CLOSED", "The communication thread is closed")
        if body is not None:
            await service.store.policy_preset(turn.id, request.policy_preset)
        approval = next((m for m in reversed(await turn.messages()) if m["type"] == "approval" and
                         m["body"]["decision"] == "approved" and m["body"]["gate_type"] == "order_draft" and
                         (not request.approval_id or m["message_id"] == str(request.approval_id))), None)
        if not approval:
            raise ProviderError(409, "APPROVAL_REQUIRED", "Scheduling requires an approved order version")
        return await activate_order(turn, approval["message_id"], approval["body"]["target_id"],
                                    approval["body"]["subject_hash"], request.policy_preset)

    @app.post(PREFIX + "/referrer-response")
    async def referrer_response(body: ReferrerRequest, turn=Depends(clinical_turn)):
        if turn.identity["role"] not in {"ordering_provider", "covering_provider"}:
            raise forbidden()
        return await coordinate(turn, "referrer_response", mode=body.mode)

    @app.get(PREFIX + "/traces")
    async def traces(stream: int = Query(0, ge=0, le=1), turn=Depends(clinical_turn)):
        def render(row):
            data = jsonable_encoder(asdict(row))
            if row.tool_name == "grounding_gate":
                data["grounding_gate"] = row.status
            return data

        if not stream:
            return {"thread_id": turn.id, "traces": [render(row) for row in await service.traces.list_for_thread(turn.id)]}

        async def events():
            yield ": connected\n\n"
            async for row in service.traces.subscribe(turn.id):
                if time.time() >= turn.identity["exp"]:
                    return
                await turn.relay.get_thread(turn.id)
                yield b"data: " + canonicalize(render(row)) + b"\n\n"

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app


app = create_app()
