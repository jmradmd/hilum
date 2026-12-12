import asyncio
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import psycopg
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from . import audit, consents, crypto, db, policy, views, ws
from .engine import MAX_MANIFEST_REVISION, Engine
from .errors import RelayError, invalid, require
from .jcs import loads_strict, subject_hash
from .validator import LIBRARY, ROLES, SUPPORTED_CONTRACT_VERSIONS, TB_ROLES, TB_THREAD_KIND, VERSION, VERSION_V120, validate

logger = logging.getLogger(__name__)


def tick(signing):
    with db.connect() as c:
        due = c.execute("""SELECT thread_id FROM escalation_timers JOIN threads USING(thread_id)
           WHERE status='ACTIVE' AND due_at<=now()+make_interval(secs=>clock_offset_seconds)
           GROUP BY thread_id ORDER BY min(due_at),thread_id""").fetchall()
    for row in due:
        try:
            with db.connect() as c:
                fired = Engine(c, row["thread_id"], signing).process_due_timers()
            if fired:
                ws.notify_commit()
        except Exception:
            logger.exception("Timer processing failed for thread %s", row["thread_id"])


async def run_timers(signing, stop):
    while not stop.is_set():
        try:
            await asyncio.to_thread(tick, signing)
        except psycopg.Error:
            logger.exception("Database timer tick failed")
        try:
            await asyncio.wait_for(stop.wait(), 1)
        except TimeoutError:
            logger.debug("Timer poll interval elapsed")


@asynccontextmanager
async def lifespan(app):
    app.state.signing = await asyncio.to_thread(db.ensure_schema)
    stop = asyncio.Event()
    task = asyncio.create_task(run_timers(app.state.signing, stop))
    try:
        yield
    finally:
        stop.set()
        await task


app = FastAPI(title="Hilum Relay", version=VERSION, lifespan=lifespan)
app.include_router(ws.router)


@app.exception_handler(RelayError)
async def handle_error(request, exc):
    return JSONResponse(status_code=exc.status, content={"error": exc.error})


@app.exception_handler(psycopg.errors.UniqueViolation)
async def duplicate(request, exc):
    return JSONResponse(
        status_code=409, content={"error": {"code": "CONFLICT", "message": "Identity already exists"}}
    )


def identity(request: Request):
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    return crypto.session_claims(token if scheme.lower() == "bearer" else "", request.app.state.signing[1])


Identity = Annotated[dict, Depends(identity)]


def clinical(person):
    require(person["side"] == "clinical" and person["actor_type"] == "human")


def demo():
    if db.profile() not in {"demo", "test"}:
        raise RelayError(404, "NOT_FOUND", "Unknown endpoint")


def demo_only():
    if db.profile() != "demo":
        raise HTTPException(status_code=404, detail="Not found")


def clinical_caller(person: Identity):
    require(person["side"] == "clinical" and person["actor_type"] in {"human", "agent"})
    return person


ClinicalCaller = Annotated[dict, Depends(clinical_caller)]


def as_uuid(value):
    try:
        return UUID(str(value))
    except ValueError as exc:
        raise RelayError(422, "INVALID_REQUEST", "Expected UUID") from exc


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: str
    participant_id: str = Field(min_length=1)
    actor_type: Literal["human", "agent"] = "human"
    actor_display: str | None = None
    actor_credential: str | None = None
    kid: str | None = Field(default=None, min_length=1)


def directory_role(c, name):
    return db.role_definition(c, name, version=VERSION_V120 if name in TB_ROLES else VERSION)


def active_registration(c, participant_id, role, kid):
    return c.execute(
        """SELECT actor_type FROM agent_directory
           WHERE participant_id=%s AND role=%s AND kid=%s AND revoked_at IS NULL FOR SHARE""",
        (participant_id, role, kid),
    ).fetchone()


@app.post("/v1/dev/login", dependencies=[Depends(demo)])
def login(body: Login):
    # The demo issuer may mint synthetic identities only in demo/test profiles.
    person = body.model_dump(exclude_none=True)
    admin = person["role"] == "admin"
    person["role"] = "ordering_provider" if admin else policy.canonical_role(person["role"])
    with db.connect() as c:
        definition = directory_role(c, person["role"])
        require(policy.principal(person, definition))
        if body.kid is not None:
            registration = active_registration(c, body.participant_id, person["role"], body.kid)
            require(registration and registration["actor_type"] == body.actor_type, "Session key is not registered")
        person.update(side=definition["side"], admin=admin and body.actor_type == "human", method="dev_jwt")
        token = crypto.issue_session(app.state.signing[0], app.state.signing[1]["kid"], person)
        return {"token": token, "token_type": "Bearer"}


@app.get("/healthz")
def health():
    return {"ok": True, "service": "hilum-relay", "contract_version": VERSION}


@app.get("/readyz")
def ready():
    try:
        with db.connect() as c:
            c.execute("SELECT 1")
        return {"ok": True}
    except (psycopg.Error, KeyError):
        raise RelayError(503, "UNAVAILABLE", "PostgreSQL unavailable")


@app.get("/.well-known/agent-card.json")
def agent_card():
    with db.connect() as c:
        return {
            "name": "Hilum Relay",
            "version": VERSION,
            "contract_version": VERSION,
            "supported_contract_versions": list(SUPPORTED_CONTRACT_VERSIONS),
            "jwks_uri": "/v1/jwks",
            "a2a_endpoint": "/v1/a2a",
            "role_registry_hash": db.meta(c, "role_registry_hash"),
        }


@app.get("/v1/jwks")
def jwks():
    with db.connect() as c:
        keys = c.execute("SELECT jwk_json FROM agent_directory WHERE revoked_at IS NULL ORDER BY kid")
        return {"keys": [app.state.signing[1], *(row["jwk_json"] for row in keys)]}


@app.get("/v1/directory/agents")
def directory():
    with db.connect() as c:
        agents = c.execute("""SELECT agent_id,participant_id,role,actor_type,kid,agent_card_json AS agent_card,
                              jwk_json AS public_jwk FROM agent_directory WHERE revoked_at IS NULL ORDER BY agent_id""")
        public = [{**agent, "agent_card": public_agent_card(agent["agent_card"])} for agent in agents]
        return {"agents": public, "role_registry_hash": db.meta(c, "role_registry_hash")}


def public_agent_card(value):
    private_fields = {
        "assignedboards", "boards", "boardassignments", "agentboardassignments", "boardrefhash", "boardrefhashes",
    }
    if isinstance(value, dict):
        return {
            key: public_agent_card(item) for key, item in value.items()
            if re.sub(r"[^a-z]", "", key.lower()) not in private_fields
        }
    if isinstance(value, list):
        return [public_agent_card(item) for item in value]
    return value


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role_definition: dict | None = None
    agent_card: dict | None = None
    public_jwk: dict | None = None
    jwk: dict | None = None
    agent_id: str | None = None
    participant_id: str | None = None
    role: str | None = None
    actor_type: Literal["agent", "human"] = "agent"


@app.post("/v1/directory/agents", status_code=201)
def register(body: Registration, person: Identity):
    clinical(person)
    require(person.get("admin"), "Directory registration requires a registry administrator")
    with db.connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(8100,1)")
        role = body.role_definition
        if role is not None:
            policy.validate_role(role)
            require(policy.canonical_role(role["role"]) == role["role"])
            require(role["role"] not in TB_ROLES, "Tumor board roles use the pinned v1.2 registry")
            existing = c.execute(
                "SELECT definition_json FROM role_definitions WHERE role=%s", (role["role"],)
            ).fetchone()
            require(not existing or existing["definition_json"] == role, "Role definition is already pinned")
            c.execute(
                "INSERT INTO role_definitions(role,definition_json) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                (role["role"], Jsonb(role)),
            )
            defaults = {r["role"] for r in ROLES["roles"]}
            extras = [
                r["definition_json"]
                for r in c.execute("SELECT * FROM role_definitions ORDER BY role")
                if r["role"] not in defaults
            ]
            db.set_meta(c, "role_registry_hash", subject_hash({**ROLES, "roles": ROLES["roles"] + extras}))
        key = body.public_jwk or body.jwk
        if key is None and body.agent_card is None and role is not None:
            return {"role_definition": role, "role_registry_hash": db.meta(c, "role_registry_hash")}
        card = body.agent_card or {}
        if public_agent_card(card) != card:
            invalid("Board assignments belong in the private assignment registry")
        try:
            crypto.public_key(key or {})
        except (ValueError, TypeError, KeyError) as exc:
            raise RelayError(422, "INVALID_JWK", "Expected a public Ed25519 JWK") from exc
        require(key["kid"] != app.state.signing[1]["kid"])
        raw_role = body.role or card.get("role") or (role or {}).get("role")
        if not isinstance(raw_role, str):
            invalid("Expected a role name")
        name = policy.canonical_role(raw_role)
        pid = body.participant_id or card.get("participant_id")
        aid = body.agent_id or card.get("agent_id") or pid
        if not all(isinstance(v, str) and v for v in (name, pid, aid)):
            invalid("Registration needs a role and participant identity")
        actor = card.get("actor_type", body.actor_type)
        require(
            policy.principal({"role": name, "actor_type": actor}, directory_role(c, name))
            not in {None, "relay"}
        )
        exposed = {k: key[k] for k in ("kid", "kty", "crv", "x")}
        prior = c.execute(
            "SELECT * FROM agent_directory WHERE agent_id=%s OR kid=%s", (aid, key["kid"])
        ).fetchall()
        expected = {"agent_id": aid, "participant_id": pid, "role": name, "kid": key["kid"]}
        if prior:
            binding = {
                **expected,
                "agent_card_json": card,
                "jwk_json": exposed,
                "actor_type": actor,
                "revoked_at": None,
            }
            if len(prior) != 1 or any(prior[0][k] != v for k, v in binding.items()):
                raise RelayError(409, "DIRECTORY_CONFLICT", "Existing registration has a different binding")
            return expected
        c.execute(
            """INSERT INTO agent_directory(agent_id,participant_id,role,actor_type,agent_card_json,jwk_json,kid)
                     VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (aid, pid, name, actor, Jsonb(card), Jsonb(exposed), key["kid"]),
        )
        return {"agent_id": aid, "participant_id": pid, "role": name, "kid": key["kid"]}


class BoardAssignmentTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    participant_id: str = Field(min_length=1)
    board_ref_hash: str = Field(pattern=r"^[0-9a-f]{64}$", min_length=64, max_length=64)


class BoardAssignment(BoardAssignmentTarget):
    kid: str = Field(min_length=1)
    role: str = Field(min_length=1)


class BoardRevocation(BoardAssignmentTarget):
    kid: str | None = Field(default=None, min_length=1)


@app.post("/v1/admin/board-assignments")
def assign_board(body: BoardAssignment, person: Identity):
    clinical(person)
    require(person.get("admin"), "Board assignment requires an administrator")
    role = policy.canonical_role(body.role)
    with db.connect() as c:
        definition = directory_role(c, role)
        if body.kid == policy.HUMAN_SESSION_KID:
            actor = "human"
        else:
            registration = active_registration(c, body.participant_id, role, body.kid)
            require(registration, "Assignment key is not actively registered")
            actor = registration["actor_type"]
        require(
            policy.principal({"role": role, "actor_type": actor}, definition) in {"clinical_human", "clinical_agent"},
            "Board assignments require a clinical participant",
        )
        c.execute(
            """INSERT INTO agent_board_assignments(participant_id,kid,role,board_ref_hash)
               VALUES (%s,%s,%s,%s) ON CONFLICT (participant_id,kid,board_ref_hash)
               DO UPDATE SET role=excluded.role,active=true,revoked_at=NULL,assigned_at=now()""",
            (body.participant_id, body.kid, role, body.board_ref_hash),
        )
    return {"active": True}


@app.post("/v1/admin/board-assignments/revoke")
def revoke_board(body: BoardRevocation, person: Identity):
    clinical(person)
    require(person.get("admin"), "Board revocation requires an administrator")
    with db.connect() as c:
        rows = c.execute(
            """UPDATE agent_board_assignments SET active=false,revoked_at=now()
               WHERE participant_id=%s AND board_ref_hash=%s AND (%s::text IS NULL OR kid=%s)
                 AND active AND revoked_at IS NULL""",
            (body.participant_id, body.board_ref_hash, body.kid, body.kid),
        )
        return {"revoked": rows.rowcount}


class ThreadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thread_id: UUID = Field(default_factory=uuid4)
    accession: str
    scenario_id: str
    patient_ref: str
    category: Literal[1, 2, 3]
    participants: list[dict]
    discloses_result: Literal[False] = False


class BoardThreadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thread_id: UUID = Field(default_factory=uuid4)
    thread_kind: Literal["tb_case_appearance"]
    contract_version: Literal["1.2.0"] = VERSION_V120
    scenario_id: str
    subject: dict
    participants: list[dict]
    accession_hash: str | None = None
    deadline_policy: dict | None = None
    manifest_revision: int = Field(default=0, strict=True, ge=0, le=MAX_MANIFEST_REVISION)
    discloses_result: Literal[False] = False


async def thread_creator(request: Request, person: Identity):
    try:
        raw = await request.json()
    except ValueError:
        return person  # FastAPI handles invalid request bodies.
    if isinstance(raw, dict) and raw.get("thread_kind") == TB_THREAD_KIND:
        if {"accession", "category", "patient_ref"} & raw.keys():
            raise RelayError(422, "SCHEMA_INVALID", "Tumor board threads forbid accession, category and patient_ref")
    return person


def tb_thread_wire(c, payload, *, patient_status=403):
    stamp = db.iso(db.now())
    wire = {
        "thread_id": str(uuid4()),
        "contract_version": VERSION_V120,
        "thread_kind": TB_THREAD_KIND,
        "discloses_result": False,
        **payload,
        "state": "CREATED",
        "open_gates": [],
        "created_at": stamp,
        "updated_at": stamp,
    }
    validate("thread", wire, version=VERSION_V120)
    participants = [{**p, "role": policy.canonical_role(p["role"])} for p in wire["participants"]]
    for p in participants:
        definition = db.role_definition(c, p["role"], version=VERSION_V120)
        if definition["side"] != "clinical":
            code = "SCHEMA_INVALID" if patient_status == 422 else "NOT_PERMITTED"
            raise RelayError(patient_status, code, "Tumor board participants must be clinical")
        require(policy.principal(p, definition))
    if len({p["participant_id"] for p in participants}) != len(participants):
        invalid("Duplicate thread participants")
    return {**wire, "participants": participants}


def create_tb_thread_record(c, payload, person, signing):
    """Create an internal board profile within the caller's transaction."""
    clinical(person)
    return insert_tb_thread(c, tb_thread_wire(c, payload), person, signing)


def insert_tb_thread(c, wire, person, signing):
    revision = wire.get("manifest_revision", 0)
    if revision > MAX_MANIFEST_REVISION:
        invalid("Manifest revision exceeds the supported database range")
    deadline = wire.get("deadline_policy")
    c.execute(
        """INSERT INTO threads(thread_id,contract_version,thread_kind,scenario_id,subject_json,
                  accession_hash,state,participants_json,role_registry_hash,deadline_policy_json,manifest_revision)
           VALUES (%s,%s,%s,%s,%s,%s,'CREATED',%s,%s,%s,%s)""",
        (
            wire["thread_id"], VERSION_V120, TB_THREAD_KIND, wire["scenario_id"], Jsonb(wire["subject"]),
            wire.get("accession_hash"), Jsonb(wire["participants"]), db.meta(c, "role_registry_hash_v1_2"),
            Jsonb(deadline) if deadline is not None else None, int(revision),
        ),
    )
    engine = Engine(c, wire["thread_id"], signing)
    engine.log("thread_created", actor_role=person["role"], actor_type=person["actor_type"])
    if deadline is not None:
        engine.schedule_tb_deadlines(deadline)
    return views.projection(c, engine.t)


@app.post("/v1/threads", status_code=201)
def create_thread(body: ThreadInput | BoardThreadInput, person: Annotated[dict, Depends(thread_creator)]):
    if isinstance(body, BoardThreadInput):
        bridge = person["actor_type"] == "agent" and policy.canonical_role(person["role"]) == "tb_bridge"
        if bridge:
            require(person["side"] == "clinical")
        else:
            clinical(person)
        with db.connect() as c:
            wire = tb_thread_wire(c, body.model_dump(mode="json", exclude_unset=True) | {
                "thread_id": str(body.thread_id)
            }, patient_status=422)
            board = wire["subject"]["board_ref_hash"]
            require(
                person.get("admin") or policy.board_assigned(c, board, person, lock=True),
                "Creator requires an active board assignment",
            )
            for participant in wire["participants"]:
                if participant["actor_type"] == "agent":
                    require(
                        policy.board_assigned(c, board, participant, lock=True, require_kid=False),
                        "Agent participant requires an active board assignment",
                    )
            created = insert_tb_thread(c, wire, person, app.state.signing)
        ws.notify_commit()
        return created
    clinical(person)
    with db.connect() as c:
        stamp = db.iso(db.now())
        wire = {
            **body.model_dump(mode="json"),
            "contract_version": VERSION,
            "state": "CREATED",
            "created_at": stamp,
            "updated_at": stamp,
            "open_gates": [],
        }
        validate("thread", wire)
        for p in body.participants:
            p["role"] = policy.canonical_role(p["role"])
            require(policy.principal(p, db.role_definition(c, p["role"])))
        if len({p["participant_id"] for p in body.participants}) != len(body.participants):
            invalid("Duplicate thread participants")
        c.execute(
            """INSERT INTO threads(thread_id,accession,scenario_id,patient_ref,category,state,participants_json,
                     role_registry_hash) VALUES (%s,%s,%s,%s,%s,'CREATED',%s,%s)""",
            (
                body.thread_id,
                body.accession,
                body.scenario_id,
                body.patient_ref,
                body.category,
                Jsonb(body.participants),
                db.meta(c, "role_registry_hash"),
            ),
        )
        engine = Engine(c, body.thread_id, app.state.signing)
        engine.log("thread_created", actor_role=person["role"], actor_type="human")
        engine.open_gate("finding_ack", str(body.thread_id))
        created = views.projection(c, engine.t)
    ws.notify_commit()
    return created


@app.get("/v1/threads")
def list_threads(
    person: Identity,
    accession: str | None = None,
    participant_id: str | None = None,
    state: str | None = None,
):
    with db.connect() as c:
        rows = c.execute(
            """SELECT t.* FROM threads t WHERE (%s::text IS NULL OR accession=%s)
               AND (%s::text IS NULL OR state=%s) AND (%s::text IS NULL OR participants_json @> %s)
               ORDER BY created_at,thread_id""",
            (accession, accession, state, state, participant_id, Jsonb([{"participant_id": participant_id}])),
        )
        threads = []
        for t in rows.fetchall():
            try:
                views.authorize_read(c, t, person)
            except RelayError as exc:
                if exc.status == 403:
                    continue
                raise
            threads.append(views.projection(c, t, person["side"] == "patient"))
        return {"threads": threads}


@app.get("/v1/threads/{thread_id}")
def get_thread(thread_id: UUID, person: Identity):
    with db.connect() as c:
        engine = Engine(c, thread_id, app.state.signing)
        views.authorize_read(c, engine.t, person)
        if engine.thread_kind != TB_THREAD_KIND and person["actor_type"] == "human" and person["role"] in policy.ACK_ROLES:
            engine.transition("recipient_opened")
        return views.projection(c, engine.t, person["side"] == "patient")


async def strict_message_body(request: Request):
    try:
        body = loads_strict(await request.body())
    except (ValueError, RecursionError) as exc:
        raise RelayError(422, "SCHEMA_INVALID", "Invalid JSON message body") from exc
    if not isinstance(body, dict):
        raise RelayError(422, "SCHEMA_INVALID", "Expected a JSON object")
    return body


StrictMessageBody = Annotated[dict, Depends(strict_message_body)]
SIGNED_MESSAGE_REQUEST = {
    "requestBody": {
        "required": True,
        "content": {"application/json": {"schema": {"type": "object", "additionalProperties": True}}},
    }
}


@app.post("/v1/threads/{thread_id}/messages", status_code=202, openapi_extra=SIGNED_MESSAGE_REQUEST)
def submit(thread_id: UUID, body: StrictMessageBody):
    with db.connect() as c:
        receipt = Engine(c, thread_id, app.state.signing).submit(body)
    if not receipt.get("duplicate"):
        ws.notify_commit()
    return receipt


@app.get("/v1/threads/{thread_id}/messages")
def messages(
    thread_id: UUID,
    person: Identity,
    after: Annotated[int, Query(ge=0)] = 0,
    view: Literal["patient", "clinical"] | None = None,
):
    with db.connect() as c:
        views.authorize_read(c, db.thread(c, thread_id), person)
        return {"messages": views.backlog(c, thread_id, person, after, view == "patient")}


@app.post("/v1/a2a", openapi_extra=SIGNED_MESSAGE_REQUEST)
def a2a(body: StrictMessageBody):
    try:
        if body["jsonrpc"] != "2.0" or body["method"] != "message/send":
            invalid("Expected JSON-RPC message/send")
        parts = body["params"]["message"]["parts"]
        if len(parts) != 1 or parts[0]["mediaType"] != "application/vnd.hilum.thread-message+json":
            invalid("Expected one signed Hilum message DataPart")
        obj = parts[0]["data"]
        return {"jsonrpc": "2.0", "id": body["id"], "result": submit(as_uuid(obj["thread_id"]), obj)}
    except (KeyError, IndexError, TypeError):
        invalid("Malformed JSON-RPC request")


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thread_id: UUID
    action: Literal["approve", "reject", "acknowledge", "post", "confirm_identity"]
    type: str | None = None
    body: dict = Field(default_factory=dict)
    visibility: dict | None = None
    in_reply_to: UUID | None = None
    target_message_id: UUID | None = None
    subject_hash: str | None = None
    target_id: str | None = None
    gate_type: str | None = None
    idempotency_key: str | None = None


def wait_for_order_activation(thread_id, target_id, digest, message_id):
    deadline = time.monotonic() + 5.0
    with db.connect() as c:
        c.autocommit = True
        ready = c.execute(
            """SELECT to_regclass('provider_order_activations') IS NOT NULL AS has_table,
                      EXISTS(
                          SELECT 1 FROM agent_directory
                          WHERE role='ordering_provider' AND actor_type='agent' AND revoked_at IS NULL
                      ) AS has_agent"""
        ).fetchone()
        if not ready or not (ready["has_table"] and ready["has_agent"]):
            return None
        while True:
            row = c.execute(
                """SELECT hapi_order_version_ref FROM provider_order_activations
                   WHERE thread_id=%s AND target_id=%s AND subject_hash=%s LIMIT 1""",
                (thread_id, target_id, digest),
            ).fetchone()
            if row:
                ref = row["hapi_order_version_ref"]
                c.execute(
                    """UPDATE thread_messages
                       SET receipt_json = jsonb_set(coalesce(receipt_json, '{}'::jsonb), '{fhir_version_ref}', %s)
                       WHERE message_id=%s""",
                    (Jsonb(ref), message_id),
                )
                return ref
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)


@app.post("/v1/human/actions", status_code=202)
def human_action(action: Action, person: Identity):
    require(person["actor_type"] == "human")
    activation = None
    old = None
    committed = False
    with db.connect() as c:
        engine = Engine(c, action.thread_id, app.state.signing)
        views.authorize_read(c, engine.t, person, lock_board=True)
        require(
            engine.thread_kind != TB_THREAD_KIND or action.action != "confirm_identity",
            "Use the identity confirmation approval gate",
        )
        fingerprint = subject_hash(action.model_dump(mode="json"))
        if action.idempotency_key:
            old = engine.prior(person["participant_id"], action.idempotency_key)
            if old:
                if old["action_hash"] != fingerprint:
                    raise RelayError(409, "IDEMPOTENCY_CONFLICT", "Action key already bound")
                receipt = {**old["receipt_json"], "duplicate": True}
                old_body = old["envelope_json"]["body"]
                if (
                    old["type"] == "approval"
                    and old_body.get("decision") == "approved"
                    and old_body.get("gate_type") == "order_draft"
                    and not receipt.get("fhir_version_ref")
                ):
                    activation = (
                        action.thread_id,
                        old_body["target_id"],
                        old_body["subject_hash"],
                        receipt["message_id"],
                    )
        if activation is None and not (action.idempotency_key and old):
            kind, body = action.type, action.body.copy()
            if action.action == "acknowledge":
                kind, body["code"] = "status", "acknowledged"
                if action.target_message_id:
                    body["target_message_id"] = str(action.target_message_id)
            elif action.action in {"approve", "reject"}:
                kind = "approval"
                body.update(
                    {
                        k: v
                        for k, v in action.model_dump(include={"gate_type", "target_id", "subject_hash"}).items()
                        if v is not None
                    }
                )
                body["decision"] = "approved" if action.action == "approve" else "rejected"
            elif action.action == "confirm_identity":
                kind, body = (
                    "handoff",
                    {
                        "to_role": "ordering_provider",
                        "reason": "identity_confirmed",
                        "summary": "Patient identity confirmed by " + person["participant_id"],
                    },
                )
            if kind == "status" and body.get("code") == "acknowledged":
                for field in ("actor_display", "actor_credential"):
                    require(person.get(field), "Verified clinician name and credential required")
                    body[field] = person[field]
            scope = (
                "all_participants"
                if person["side"] == "patient"
                or kind == "patient_instruction"
                or (kind == "question" and "item_id" in body)
                else "clinical_only"
            )
            sender = policy.sender_of(person)
            visibility = action.visibility or {"scope": scope}
            if (
                kind == "status"
                and body.get("code") == "acknowledged"
                and not body.get("target_message_id")
                and action.in_reply_to is None
                and isinstance(visibility, dict)
                and isinstance(visibility.get("scope"), str)
            ):
                engine.authorize({"sender": sender, "type": kind, "body": body, "visibility": visibility})
                if engine.t["state"] == "CLOSED":
                    raise RelayError(409, "THREAD_CLOSED", "Thread is closed")
                body["target_message_id"] = engine.resolve_ack_gate(body, None)["target_id"]
            authn = {
                "issuer": person["iss"],
                "subject_sha256": subject_hash(person["participant_id"]),
                "auth_time": db.iso(datetime.fromtimestamp(person["iat"], timezone.utc)),
                "method": person["method"],
            }
            fields = action.model_dump(mode="json", include={"in_reply_to", "idempotency_key"}, exclude_none=True)
            obj = engine.envelope(sender, kind, body, visibility, authn, **fields)
            receipt = engine.submit(obj)
            c.execute(
                "UPDATE thread_messages SET action_hash=%s WHERE message_id=%s",
                (fingerprint, receipt["message_id"]),
            )
            committed = not receipt.get("duplicate")
            if kind == "approval" and body.get("decision") == "approved" and body.get("gate_type") == "order_draft":
                activation = (action.thread_id, body["target_id"], body["subject_hash"], receipt["message_id"])
    if committed:
        ws.notify_commit()
    if activation is not None:
        ref = wait_for_order_activation(*activation)
        if ref:
            receipt["fhir_version_ref"] = ref
    return receipt


@app.get("/ext/openpacs/v1/threads/{thread_id}/acknowledgment-identity/{ack_id}")
def acknowledgment_identity(thread_id: UUID, ack_id: UUID, person: Identity):
    clinical(person)
    with db.connect() as c:
        thread = db.thread(c, thread_id)
        views.authorize_read(c, thread, person)
        g = c.execute(
            """SELECT * FROM open_gates WHERE thread_id=%s AND ack_message_id=%s
                         AND status='ACKNOWLEDGED'""",
            (thread_id, ack_id),
        ).fetchone()
        if not g:
            raise RelayError(404, "NOT_FOUND", "Unknown acknowledgment for thread")
        if g["category"] == 1 and (thread["cat1_gate_open"] or str(ack_id) != thread["cat1_ack_id"]):
            raise RelayError(409, "UNVERIFIED_RECEIPT", "Category 1 acknowledgment is superseded or gate open")
        evidence = c.execute(
            """SELECT a.*,m.envelope_json FROM thread_messages m JOIN relay_audit a
                        ON a.hash=m.audit_hash AND a.thread_id=m.thread_id
                        WHERE m.thread_id=%s AND m.message_id=%s AND a.event_type='message_accepted'""",
            (thread_id, ack_id),
        ).fetchone()
        if not evidence or audit.check_message(c, evidence, app.state.signing[1]):
            raise RelayError(409, "UNVERIFIED_RECEIPT", "Signed acknowledgment evidence is unavailable")
        original = evidence["envelope_json"]
        if (
            original["type"] != "status"
            or original["body"].get("code") != "acknowledged"
            or original["sender"]["actor_type"] != "human"
            or original["sender"]["participant_id"] != g["ack_participant_id"]
            or policy.canonical_role(original["sender"]["role"]) != g["ack_actor_role"]
            or original["body"].get("actor_display") != g["ack_actor_display"]
            or original["body"].get("actor_credential") != g["ack_actor_credential"]
        ):
            raise RelayError(409, "UNVERIFIED_RECEIPT", "Receipt differs from the verified acknowledgment")
        stamp = g["ack_at"].astimezone(timezone.utc)
        proof = {
            "ack_id": str(ack_id),
            "thread_id": str(thread_id),
            "category": g["category"],
            "actor_display": g["ack_actor_display"],
            "actor_role": g["ack_actor_role"],
            "actor_credential": g["ack_actor_credential"],
            "acknowledged_at": db.iso(stamp),
            "message_id": str(g["ack_message_id"]),
        }
        proof["report_statement"] = LIBRARY["joint_commission_report_template"].format(
            cat=g["category"],
            name=proof["actor_display"],
            credential=proof["actor_credential"],
            role=proof["actor_role"],
            time=stamp.strftime("%H:%M:%S UTC"),
            date=stamp.date(),
            ack_id=ack_id,
        )
        return crypto.sign(proof, app.state.signing[0], app.state.signing[1]["kid"])


@app.get("/v1/audit/verify")
def verify(
    thread_id: UUID | None = None,
    checkpoint_length: Annotated[int | None, Query(ge=0)] = None,
    checkpoint_head_hash: Annotated[str | None, Query(pattern="^[0-9a-f]{64}$")] = None,
):
    if (checkpoint_length is None) != (checkpoint_head_hash is None):
        invalid("Both checkpoint fields are required")
    with db.connect() as c:
        return audit.verify_chain(c, app.state.signing[1], thread_id, checkpoint_length, checkpoint_head_hash)


@app.get("/v1/audit/export")
def export(person: Identity, format: Literal["fhir", "atna"] = "fhir", thread_id: UUID | None = None):
    clinical(person)
    with db.connect() as c:
        if thread_id is not None:
            thread = c.execute("SELECT * FROM threads WHERE thread_id=%s", (thread_id,)).fetchone()
            if thread and thread["thread_kind"] == TB_THREAD_KIND:
                require(person.get("admin") or (
                    policy.member(thread, person) and policy.board_access(c, thread, person)
                ), "Audit export requires an active board participant")
        rows = c.execute(
            """SELECT a.event_json,t.thread_id,t.participants_json,t.thread_kind,t.subject_json
               FROM relay_audit a JOIN threads t USING(thread_id)
              WHERE (%s::uuid IS NULL OR thread_id=%s) ORDER BY a.seq""",
            (thread_id, thread_id),
        )
        events = []
        authorized = {}
        for r in rows:
            tid = r["thread_id"]
            if tid not in authorized:
                authorized[tid] = person.get("admin") or (
                    policy.member(r, person) and policy.board_access(c, r, person)
                )
            if authorized[tid]:
                events.append(r["event_json"])
        if format == "atna":
            return {
                "audit_source": "hilum-relay",
                "events": [
                    {
                        "EventIdentification": {
                            "EventID": e["event_type"],
                            "EventDateTime": e["created_at"],
                            "EventOutcomeIndicator": "0",
                        },
                        "ActiveParticipant": {"UserID": e["details"].get("actor_role", "relay")},
                        "AuditSourceIdentification": {"AuditSourceID": "hilum-relay"},
                        "ParticipantObjectIdentification": {"ParticipantObjectID": e["thread_id"]},
                    }
                    for e in events
                ],
            }
        return {
            "resourceType": "Bundle",
            "type": "collection",
            "entry": [
                {
                    "fullUrl": uuid5(NAMESPACE_URL, "urn:hilum:audit:" + e["hash"]).urn,
                    "resource": {
                        "resourceType": "AuditEvent",
                        "id": str(e["seq"]),
                        "type": {"system": "urn:hilum:audit", "code": e["event_type"]},
                        "recorded": e["created_at"],
                        "outcome": "0",
                        "agent": [
                            {"who": {"display": e["details"].get("actor_role", "relay")}, "requestor": True}
                        ],
                        "source": {"observer": {"display": "Hilum Relay"}},
                        "entity": [
                            {"what": {"identifier": {"system": "urn:hilum:thread", "value": e["thread_id"]}}}
                        ],
                    },
                }
                for e in events
            ],
        }


@app.get("/v1/demo/mode", dependencies=[Depends(demo)])
def mode():
    runtime = (os.getenv("AGENT_RUNTIME") or "").strip().lower() or "native"
    demo_mode = "replay" if runtime == "replay" else (os.getenv("DEMO_MODE") or "live").strip().lower()
    return {"mode": demo_mode, "demo_mode": demo_mode, "agent_runtime": runtime}


@app.get("/v1/demo/chaos", dependencies=[Depends(demo)])
def chaos():
    with db.connect() as c:
        return {"llm_chaos_offline": os.getenv("LLM_CHAOS_OFFLINE") == "1" or bool(db.meta(c, "llm_chaos_offline"))}


@app.post("/v1/demo/chaos", dependencies=[Depends(demo)])
def set_chaos(person: Identity, llm_chaos_offline: Annotated[bool, Body(embed=True, strict=True)]):
    clinical(person)
    with db.connect() as c:
        db.set_meta(c, "llm_chaos_offline", llm_chaos_offline)
        return {"llm_chaos_offline": llm_chaos_offline}


MILESTONE_LABELS = {
    "+10m": "+10 min",
    "+5m_snooze": "+5 min snooze",
    "+3h": "+3 hours",
    "+6h": "+6 hours",
    "+24h": "+24 hours",
    "+48h": "+48 hours",
}


class TimeWarp(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thread_id: UUID
    milestone: Literal["+10m", "+5m_snooze", "+3h", "+6h", "+24h", "+48h"]
    outcome_hint: Literal["aware_no_call", "available_now", "callback_window", "no_response"] | None = None


def milestones(c, thread_id):
    return c.execute(
        """SELECT milestone_key AS milestone, simulated_elapsed_label, outcome_hint, reminder_message_id, created_at
           FROM demo_milestones WHERE thread_id=%s AND cancelled_at IS NULL ORDER BY id""",
        (thread_id,),
    ).fetchall()


def referrer_responded(c, thread_id):
    ack_roles = sorted(policy.ACK_ROLES)
    return bool(
        c.execute(
            """SELECT 1 FROM open_gates WHERE thread_id=%s AND status='ACKNOWLEDGED' LIMIT 1""",
            (thread_id,),
        ).fetchone()
        or c.execute(
            """SELECT 1 FROM thread_messages
               WHERE thread_id=%s AND (
                   (type='answer' AND sender_actor_type='human' AND sender_role=ANY(%s))
                   OR (type='proposal' AND sender_role=ANY(%s)
                       AND envelope_json->'body'->>'proposal_type'='referrer_response')
               )
               LIMIT 1""",
            (thread_id, ack_roles, ack_roles),
        ).fetchone()
    )


@app.post("/v1/demo/time-warp", dependencies=[Depends(demo_only)])
def time_warp(body: TimeWarp, person: ClinicalCaller):
    with db.connect() as c:
        engine = Engine(c, body.thread_id, app.state.signing)
        views.authorize_read(c, engine.t, person)
        if engine.t["state"] == "CLOSED":
            raise RelayError(409, "THREAD_CLOSED", "Thread is closed")
        if body.milestone == "+5m_snooze" and referrer_responded(c, body.thread_id):
            raise RelayError(409, "SNOOZE_CANCELLED", "Referrer has already responded; snooze cancelled")
        existing = c.execute(
            """SELECT milestone_key AS milestone, simulated_elapsed_label, outcome_hint, reminder_message_id, created_at
               FROM demo_milestones
               WHERE thread_id=%s AND milestone_key=%s AND outcome_hint IS NOT DISTINCT FROM %s
                 AND cancelled_at IS NULL
               ORDER BY id DESC LIMIT 1""",
            (body.thread_id, body.milestone, body.outcome_hint),
        ).fetchone()
        if existing:
            return {
                **body.model_dump(mode="json"),
                "simulated_elapsed_label": existing["simulated_elapsed_label"],
                "reminder_message_id": str(existing["reminder_message_id"]),
                "milestones": milestones(c, body.thread_id),
                "duplicate": True,
            }
        label = MILESTONE_LABELS[body.milestone]
        outcome = f"|outcome:{body.outcome_hint}" if body.outcome_hint else ""
        note = f"milestone:{body.milestone}{outcome} -- Simulated {label} elapsed"
        mid = engine.emit("status", {"code": "reminder", "note": note})
        c.execute(
            """INSERT INTO demo_milestones
               (thread_id, milestone_key, simulated_elapsed_label, outcome_hint, reminder_message_id)
               VALUES (%s,%s,%s,%s,%s)""",
            (body.thread_id, body.milestone, label, body.outcome_hint, mid),
        )
        result = {
            **body.model_dump(mode="json"),
            "simulated_elapsed_label": label,
            "reminder_message_id": mid,
            "milestones": milestones(c, body.thread_id),
        }
    ws.notify_commit()
    return result


@app.get("/v1/demo/time-warp/{thread_id}", dependencies=[Depends(demo_only)])
def get_time_warp(thread_id: UUID, person: ClinicalCaller):
    with db.connect() as c:
        views.authorize_read(c, db.thread(c, thread_id), person)
        return {"thread_id": str(thread_id), "milestones": milestones(c, thread_id)}


class NearMiss(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thread_id: UUID | None = None
    kind: Literal["runaway_loop_halted", "human_override", "course_correction"]
    actor_role: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    hops: int = Field(default=0, ge=0, le=2**31 - 1)


@app.post("/v1/demo/near-misses", dependencies=[Depends(demo_only), Depends(clinical_caller)])
def record_near_miss(body: NearMiss):
    with db.connect() as c:
        try:
            return c.execute(
                """INSERT INTO agent_near_misses (id, thread_id, kind, actor_role, summary, hops)
                   VALUES (%s,%s,%s,%s,%s,%s) RETURNING *""",
                (uuid4(), body.thread_id, body.kind, body.actor_role, body.summary, body.hops),
            ).fetchone()
        except psycopg.errors.ForeignKeyViolation as exc:
            raise RelayError(404, "NOT_FOUND", "Unknown thread") from exc


@app.get("/v1/demo/near-misses", dependencies=[Depends(demo_only), Depends(clinical_caller)])
def get_near_misses(thread_id: UUID | None = None):
    with db.connect() as c:
        entries = c.execute(
            """SELECT * FROM agent_near_misses WHERE (%s::uuid IS NULL OR thread_id=%s)
               ORDER BY created_at DESC, id""",
            (thread_id, thread_id),
        ).fetchall()
        return {
            "runaway_loops_halted": sum(row["kind"] == "runaway_loop_halted" for row in entries),
            "human_overrides_logged": sum(row["kind"] == "human_override" for row in entries),
            "entries": entries,
        }


def test_only():
    if db.profile() != "test":
        raise RelayError(404, "NOT_FOUND", "Unknown endpoint")


class Advance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thread_id: UUID
    seconds: int = Field(ge=0, strict=True)


@app.post("/v1/test/advance-clock", dependencies=[Depends(test_only)])
def advance(body: Advance):
    with db.connect() as c:
        engine = Engine(c, body.thread_id, app.state.signing)
        engine.t["clock_offset_seconds"] += body.seconds
        c.execute(
            "UPDATE threads SET clock_offset_seconds=%s WHERE thread_id=%s",
            (engine.t["clock_offset_seconds"], body.thread_id),
        )
        fired = engine.process_due_timers()
        result = {
            "thread_id": str(body.thread_id),
            "fired_timers": fired,
            "thread_state": engine.t["state"],
            "clock_offset_seconds": engine.t["clock_offset_seconds"],
        }
    if fired:
        ws.notify_commit()
    return result


app.include_router(consents.routes(identity))
