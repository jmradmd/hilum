"""Human-authorized imaging milestones and care coordination on port 8160."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict
from typing import Literal
from uuid import UUID, uuid4

import httpx
import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from hilum.llm.spend import LiveBudgetExceeded
from hilum.relay.crypto import session_claims
from hilum.relay.errors import RelayError
from .advocate import SCAN_COMPLETE, analyze
from .arsenal import FAMILIES, Sandbox, spawn_sandbox
from .relay import CLINICAL, MODEL_ERRORS, SENDER, TECH, Service, emergency, issuer_key, messages

LOG = logging.getLogger(__name__)
PREFIX = "/nav/v1/threads/{id}"
QUEUE_FETCHES = 8
OPERATORS = {"care_navigator", "technologist"}
Status = Literal["arrived", "exam_started", "exam_completed", "appointment_booked", "no_show"]
TRANSITIONS = {
    "appointment_booked": {"arrived", "exam_started", "exam_completed", "no_show"},
    "arrived": {"exam_started", "exam_completed"},
    "exam_started": {"exam_completed"},
    "no_show": {"appointment_booked", "arrived"},
    "exam_completed": {"appointment_booked"},
}


class EventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: UUID | None = None
    note: str | None = Field(default=None, max_length=2000)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    client_request_id: str | None = Field(default=None, min_length=1, max_length=128)


class Milestone(EventRequest):
    status: Status = Field(validation_alias=AliasChoices("code", "status"))


class AdvocateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=4000)
    possible_red_flag: bool = False


class ReadinessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy_preset: Literal["ACR", "NY", "TX"] | None = None


def sender(claims):
    return {k: claims[k] for k in SENDER}


def active_status(backlog):
    return next(
        (m for m in reversed(backlog) if m["type"] == "status" and m["body"]["code"] in TRANSITIONS), None
    )


def queue_item(thread, backlog):
    state = "pending"
    barriers = []
    checklist = {}
    handoff_accepted = False
    for msg in backlog:
        body = msg["body"]
        if msg["type"] == "handoff" and body["to_role"] in OPERATORS:
            if body.get("status") == "accepted":
                state = "handoff_accepted"
                handoff_accepted = True
            else:
                state = "handoff_requested"
                handoff_accepted = False
        elif msg["type"] == "proposal" and msg["sender"] == SENDER:
            barriers = body.get("barriers", [])
            if isinstance(body.get("details"), dict):
                checklist = body["details"]
            state = "scheduling_review"
        elif msg["type"] == "status" and body["code"] in TRANSITIONS:
            state = body["code"]
    return dict(
        thread_id=thread["thread_id"],
        accession=thread["accession"],
        patient_ref=thread.get("patient_ref"),
        category=thread.get("category"),
        state=thread.get("state", "OPEN"),
        status=state,
        handoff_accepted=handoff_accepted,
        barriers=barriers,
        checklist=checklist,
        may_acknowledge=False,
    )


async def queue_backlogs(client, threads):
    """Read every queue thread at once, at most QUEUE_FETCHES in flight; None marks a thread to leave out."""
    gate = asyncio.Semaphore(QUEUE_FETCHES)

    async def fetch(thread):
        async with gate:
            try:
                return await messages(client, thread["thread_id"])
            except httpx.HTTPStatusError as exc:
                # Membership or the thread itself can change between the listing and this read.
                if exc.response.status_code not in {403, 404}:
                    raise
                LOG.info("Queue thread left out (HTTP %s)", exc.response.status_code)
                return None

    tasks = [asyncio.create_task(fetch(thread)) for thread in threads]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        # Any other failure fails the whole queue. Stop the remaining reads before the session closes.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def create_app(*, service=None, technologist=None, authorizer=None):
    service = service or Service()
    technologist = technologist or Service(TECH)
    if service.public["x"] == technologist.public["x"] or service.gate.kid == technologist.gate.kid:
        raise ValueError("Clinical personas must have independent signing identities")
    personas = (service, technologist)

    @asynccontextmanager
    async def lifespan(app):
        tasks = [asyncio.create_task(persona.listen()) for persona in personas if persona.url]
        app.state.listener_tasks = tasks
        app.state.shutting_down = False
        try:
            yield
        finally:
            app.state.shutting_down = True
            for task in tasks:
                task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(title="Care Navigator", version="1.1.0", lifespan=lifespan)
    app.state.navigator = service
    app.state.technologist = technologist

    @app.exception_handler(LiveBudgetExceeded)
    async def budget_exceeded(request, exc):
        return JSONResponse({"detail": "Clinical model unavailable"}, status_code=503)

    @app.exception_handler(httpx.HTTPError)
    async def upstream_error(request, exc):
        code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 503
        return JSONResponse({"detail": "Relay request failed"}, status_code=code)

    @app.exception_handler(psycopg.Error)
    async def db_error(request, exc):
        return JSONResponse({"detail": "Navigator storage unavailable"}, status_code=503)

    async def authorize(request):
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if not token or scheme.lower() != "bearer":
            raise HTTPException(401, "Clinical human session required")
        if authorizer is not None:
            claims = await authorizer(token)
        elif service.url:
            async with service.session(token) as client:
                try:
                    claims = session_claims(token, await issuer_key(client))
                except RelayError as exc:
                    raise HTTPException(401, "Invalid clinical session") from exc
        else:
            raise HTTPException(503, "No clinical session issuer configured")
        if (
            not claims
            or claims.get("actor_type") != "human"
            or claims.get("side") != "clinical"
            or not claims.get("role")
            or not claims.get("participant_id")
        ):
            raise HTTPException(403, "Clinical human session required")
        return token, claims

    async def authorized(request: Request):
        token, claims = await authorize(request)
        async with service.session(token) as client:
            yield client, sender(claims)

    async def thread_context(client, tid, person):
        if client:
            thread = await client.get_thread(tid)
        elif tid in service.local:
            thread = service.local[tid]["thread"]
        else:
            raise HTTPException(404, "Thread not found")
        if (
            thread["thread_id"] != tid
            or person not in thread["participants"]
            or person["role"] not in OPERATORS
        ):
            raise HTTPException(403, "Navigator or technologist membership required")
        if thread.get("state") == "CLOSED":
            raise HTTPException(409, "Thread is closed")
        return await messages(client, tid) if client else service.local[tid]["messages"]

    @app.get("/healthz")
    async def health():
        payload = dict(
            ok=True,
            service="navigator-agent",
            contract_version="1.1.0",
            role=SENDER["role"],
            may_acknowledge=False,
            demo_mode="replay" if any(persona.router.mode == "replay" for persona in personas) else "live",
            agent_runtime=os.getenv("AGENT_RUNTIME", "").strip().lower() or "native",
            agent_id=SENDER["participant_id"],
            kid=service.gate.kid,
            tech_kid=technologist.gate.kid,
            personas=[persona.sender["participant_id"] for persona in personas],
            registered={persona.sender["participant_id"]: persona.registered for persona in personas},
        )
        if not getattr(app.state, "shutting_down", False) and any(
            t.done() for t in getattr(app.state, "listener_tasks", ())
        ):
            return JSONResponse({**payload, "ok": False}, status_code=503)
        return payload

    @app.get("/nav/v1/arsenal/roles")
    async def roles():
        return {
            "families": FAMILIES,
            "roles": [{"family": name, **spec} for name, spec in FAMILIES.items()],
        }

    @app.post("/nav/v1/arsenal/spawn-sandbox", status_code=201)
    async def sandbox(spec: Sandbox, request: Request):
        authenticated = spec.create_on_relay or "authorization" in request.headers
        token, claims = await authorize(request) if authenticated else (None, None)
        if spec.create_on_relay and not service.url:
            raise HTTPException(503, "Relay unavailable")
        caller = sender(claims) if claims else None
        auth_method = claims.get("method") if claims else None
        async with service.session(token) as client:
            try:
                manifest = await spawn_sandbox(spec, client, caller=caller, auth_method=auth_method)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        # Anonymous manifests are stateless and cannot add work to another clinician's queue.
        if not service.url and claims and sender(claims) in manifest["thread"]["participants"]:
            service.local[manifest["thread_id"]] = {"thread": manifest["thread"], "messages": []}
        return manifest

    @app.get("/nav/v1/queue")
    async def queue(auth=Depends(authorized)):
        client, person = auth
        items = []
        if client:
            threads = [
                thread
                for thread in (await client.list_threads())["threads"]
                if person in thread["participants"]
                and thread["state"] != "CLOSED"
                and any(p["role"] in OPERATORS for p in thread["participants"])
            ]
            backlogs = await queue_backlogs(client, threads)
            items = [queue_item(t, backlog) for t, backlog in zip(threads, backlogs) if backlog is not None]
        for item in service.local.values():
            if person in item["thread"]["participants"]:
                items.append(queue_item(item["thread"], item["messages"]))
        active = [item for item in items if item["status"] != "exam_completed"]
        return {"items": active, "queue": active}

    async def transition(tid, auth, code, req):
        client, person = auth
        event_id = req.event_id if req else None
        raw_key = (req.idempotency_key or req.client_request_id) if req else None
        async with service.delivery.lock(tid):
            backlog = await thread_context(client, tid, person)
            handoff = code == "handoff_accepted"
            kind = "handoff" if handoff else "status"
            body = (
                dict(
                    to_role=person["role"],
                    status="accepted",
                    reason="care_coordination",
                    summary=(req.note.strip() if req and req.note and req.note.strip() else "Accepted follow-up responsibility."),
                )
                if handoff
                else {"code": code}
            )
            scope = CLINICAL
            if code == "exam_completed":
                # The approved notice travels with the human completion, not as a second exam event.
                body["note"] = SCAN_COMPLETE["text"]
                scope = {"scope": "all_participants"}
            elif not handoff and req and req.note and req.note.strip():
                body["note"] = req.note.strip()
            key = raw_key if raw_key and len(raw_key) >= 16 else "nav:" + str(event_id or raw_key or uuid4())
            existing = next((m for m in backlog if m.get("idempotency_key") == key), None)
            if existing and (
                existing["type"] != kind or existing["sender"] != person or existing["body"] != body
            ):
                raise HTTPException(409, "Event ID already bound")
            latest = active_status(backlog)
            if not existing and not handoff and latest:
                previous = latest["body"]["code"]
                if previous == code:
                    existing = latest
                elif code not in TRANSITIONS[previous]:
                    raise HTTPException(409, "Invalid exam status transition")
            if not existing and handoff:
                prior = next(
                    (
                        m
                        for m in reversed(backlog)
                        if m["type"] == "handoff" and m["body"]["to_role"] == person["role"]
                    ),
                    None,
                )
                if prior and prior["body"].get("status") == "accepted" and prior["sender"] == person:
                    existing = prior
            if existing:
                receipt = {"message_id": existing["message_id"], "duplicate": True}
            elif client:
                receipt = await client.human_action(
                    tid, dict(action="post", type=kind, body=body, visibility=scope, idempotency_key=key)
                )
            else:
                mid = str(uuid4())
                backlog.append(
                    dict(
                        thread_id=tid,
                        message_id=mid,
                        sender=person,
                        type=kind,
                        body=body,
                        visibility=scope,
                        idempotency_key=key,
                    )
                )
                receipt = {"message_id": mid, "duplicate": False}
            notice = (
                {"item_id": "status.scan_complete", **SCAN_COMPLETE}
                if code == "exam_completed" and not receipt["duplicate"]
                else None
            )
            return {
                "ok": True,
                "thread_id": tid,
                "code": code,
                "status": code,
                "accepted_by": person["participant_id"] if handoff else None,
                "role": person["role"],
                "scan_complete_emitted": notice is not None,
                "receipt": receipt,
                "notice": notice,
                "may_acknowledge": False,
            }

    @app.post(PREFIX + "/handoff-accept")
    async def handoff(id: UUID, body: EventRequest | None = None, auth=Depends(authorized)):
        return await transition(str(id), auth, "handoff_accepted", body)

    @app.post(PREFIX + "/status")
    async def status(id: UUID, body: Milestone, auth=Depends(authorized)):
        return await transition(str(id), auth, body.status, body)

    @app.post(PREFIX + "/advocate")
    async def checklist(id: UUID, body: AdvocateRequest, auth=Depends(authorized)):
        client, person = auth
        backlog = await thread_context(client, str(id), person)
        if any(map(emergency, backlog)) or (client and await service.paused(client, str(id))):
            raise HTTPException(409, "Non-emergency coordination paused")
        return {"visibility": CLINICAL, **analyze(body.text, possible_red_flag=body.possible_red_flag)}

    async def clinical_action(persona, tid, auth, action, preset=None):
        human, person = auth
        if human is None:
            raise HTTPException(503, "Authenticated relay connection required")
        thread = await human.get_thread(tid)
        if (thread["thread_id"] != tid or person not in thread["participants"]
                or persona.sender not in thread["participants"]):
            raise HTTPException(403, "Clinical thread membership required")
        try:
            async with persona.agent_session() as (client, authn):
                return await persona.coordinate(client, tid, authn, action, human=human, preset=preset)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except MODEL_ERRORS as exc:
            raise HTTPException(503, "Clinical model unavailable") from exc

    @app.post("/n/v1/threads/{tid}/schedule-readiness")
    async def scheduling(tid: UUID, body: ReadinessRequest | None = None, auth=Depends(authorized)):
        return await clinical_action(service, str(tid), auth, "schedule-readiness", body.policy_preset if body else None)

    @app.post("/n/v1/threads/{tid}/tech-location-check")
    async def location(tid: UUID, auth=Depends(authorized)):
        return await clinical_action(technologist, str(tid), auth, "tech-location-check")

    @app.post("/n/v1/threads/{tid}/unreachable-step")
    async def unreachable(tid: UUID, auth=Depends(authorized)):
        return await clinical_action(service, str(tid), auth, "unreachable-step")

    @app.get("/n/v1/threads/{tid}/traces")
    async def traces(tid: UUID, auth=Depends(authorized)):
        human, person = auth
        key = str(tid)
        if human is not None:
            thread = await human.get_thread(key)
        elif key in service.local:
            thread = service.local[key]["thread"]
        else:
            raise HTTPException(404, "Thread not found")
        if thread["thread_id"] != key or person not in thread["participants"]:
            raise HTTPException(403, "Clinical thread membership required")
        seen, rows = set(), []
        for persona in personas:
            for row in await persona.traces.list_for_thread(key):
                if row.trace_id in seen:
                    continue
                seen.add(row.trace_id)
                data = jsonable_encoder(asdict(row))
                if row.tool_name == "grounding_gate":
                    data["grounding_gate"] = row.status
                rows.append(data)
        return {"thread_id": key, "traces": rows}

    return app


app = create_app()
