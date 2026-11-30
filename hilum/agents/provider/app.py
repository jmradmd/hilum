"""Wave 1 ordering provider HTTP and relay role-event entry points."""
import asyncio
import logging
import os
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
from pydantic import BaseModel, ConfigDict, Field
from websockets.exceptions import WebSocketException

from hilum.agents.runner import DETERMINISTIC_FALLBACK
from hilum.llm import ReplayMissError
from hilum.llm.jcs import canonicalize
from .ask import Ask, a2a_chart_qa
from .relay import SENDER, Service, current_turn
from .settings import ER, ProviderError, forbidden

log = logging.getLogger(__name__)
PREFIX = "/pr/v1/threads/{id}"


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
    client_request_id: str | None = Field(default=None, min_length=1, max_length=256)


class ActivateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_id: UUID
    target_id: str | None = None
    subject_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


async def authorized(request: Request):
    request.state.start = time.monotonic()
    header = request.headers.get("Authorization", "").split()
    if len(header) != 2 or header[0].lower() != "bearer":
        raise forbidden()
    service = request.app.state.provider
    async with service.session(header[1]) as relay:
        identity = await service.identity(relay, header[1])
        yield relay, identity


async def clinical_turn(request: Request, id: UUID, auth=Depends(authorized)):
    relay, identity = auth
    thread = await relay.get_thread(str(id))
    if thread["thread_id"] != str(id) or not any(
        all(identity[k] == p[k] for k in SENDER) for p in thread["participants"]
    ):
        raise forbidden()
    turn = request.app.state.provider.turn(relay, thread, identity)
    token = current_turn.set(turn)
    try:
        yield turn
    finally:
        current_turn.reset(token)


async def activate_event(service, relay, thread, message):
    if (message.get("type") == "approval" and message["body"]["decision"] == "approved"
            and message["body"]["gate_type"] == "order_draft"):
        turn = service.turn(relay, thread)
        await service.orders.activate(turn, message["message_id"], message["body"]["target_id"],
                                      message["body"]["subject_hash"])


async def listen(service):
    """Reconcile already committed approvals at each WS authentication, including after disconnection."""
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
                    elif event.get("envelope", {}).get("type") == "approval":
                        thread = await relay.get_thread(event["thread_id"])
                        await handle_event(service, relay, thread, event["envelope"])
        except (WebSocketException, OSError, httpx.HTTPError, psycopg.Error, ValueError) as exc:
            log.warning("Provider role subscription unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(1)


async def handle_event(service, relay, thread, message):
    try:
        await activate_event(service, relay, thread, message)
    except ProviderError as exc:
        log.warning("Order activation declined for %s (%s)", message["message_id"], exc.code)
    except ValueError:
        log.warning("Unverifiable order approval %s", message["message_id"])
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code >= 500:
            raise
        log.warning("Order approval %s rejected upstream (%d)", message["message_id"], exc.response.status_code)


async def summaries(service, thread):
    gates = thread["open_gates"]
    timer = thread.get("active_timer")
    if service.db_url:
        async with await psycopg.AsyncConnection.connect(service.db_url, row_factory=dict_row) as conn:
            cur = await conn.execute("""SELECT gate_type,target_id,subject_hash,category FROM open_gates
                WHERE thread_id=%s AND status='OPEN' ORDER BY created_at,gate_id""", (thread["thread_id"],))
            gates = await cur.fetchall()
            cur = await conn.execute("""SELECT category,timer_kind,level,due_at,status FROM escalation_timers
                WHERE thread_id=%s AND status='ACTIVE' ORDER BY due_at LIMIT 1""", (thread["thread_id"],))
            timer = await cur.fetchone()
    waiting = thread["state"] == "CREATED" and all(
        g["gate_type"] == "finding_ack" and g["target_id"] == thread["thread_id"] for g in gates)
    state = 2
    if waiting:
        state = 0
    elif gates or thread["state"] in {"OPENED", "DELIVERED", "ESCALATED", "EXPIRED"}:
        state = 1
    return dict(open_gates=gates, progressive_state=state, active_timer=timer,
                urgency={"category": thread["category"], "due_at": timer["due_at"] if timer else None})


def create_app(*, service=None):
    http = None
    if service is None:
        http = httpx.AsyncClient(timeout=8, trust_env=False)
        service = Service(http, db_url=os.getenv("HILUM_DB_URL"))

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(listen(service))
        try:
            yield
        finally:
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
        return dict(ok=True, service="provider-agent", contract_version="1.1.0", role=SENDER["role"],
                    agent_id=SENDER["participant_id"], kid=service.gate.kid)

    @app.get("/pr/v1/inbox")
    async def inbox(auth=Depends(authorized)):
        relay, identity = auth
        offline = await service.traces.is_chaos_offline()
        threads = []
        for thread in (await relay.list_threads())["threads"]:
            if thread["state"] == "CLOSED" or not any(all(identity[k] == p[k] for k in SENDER)
                                                       for p in thread["participants"]):
                continue
            patient = await service.turn(relay, thread).chart.open()
            threads.append({**thread, **await summaries(service, thread), "chaos_offline": offline,
                "patient": {k: patient.get(k) for k in ("id", "name", "birthDate", "gender")}})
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
        result = await service.store.ask(turn.id, body.client_request_id, ask_turn.run)
        return Response(canonicalize(result), media_type="application/json")

    @app.post(PREFIX + "/draft-orders", status_code=201)
    async def draft_orders(body: DraftRequest, turn=Depends(clinical_turn)):
        async with service.store.locked(turn.id, "orders"):
            await turn.chart.open()
            return await service.orders.stage(turn, body.orderset)

    @app.post(PREFIX + "/orders/activate")
    async def activate(body: ActivateRequest, turn=Depends(clinical_turn)):
        return await service.orders.activate(turn, str(body.approval_id), body.target_id, body.subject_hash)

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
