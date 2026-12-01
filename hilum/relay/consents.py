"""Enrollment capabilities, verified patient sessions, and revocation."""

import hashlib
import hmac
import secrets
from datetime import date
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from . import audit, crypto, db, policy, views
from .engine import Engine
from .errors import RelayError, require


class Enrollment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thread_id: UUID
    party_id: str = Field(min_length=1)
    dob: date


class Redemption(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str
    dob: date


class Consent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thread_id: UUID
    scope: list[str] | dict = Field(default_factory=list)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def dob_hash(token, dob):
    return hmac.digest(token.encode(), dob.isoformat().encode(), "sha256").hex()


def patient(c, thread, party):
    for p in thread["participants_json"]:
        if p["participant_id"] == party and p["actor_type"] == "human":
            if db.role_definition(c, p["role"])["side"] == "patient":
                return p
    raise RelayError(403, "NOT_PERMITTED", "Expected a patient participant in this thread")


def routes(authenticate):
    router = APIRouter()

    @router.post("/v1/enrollments", status_code=201)
    def enroll(body: Enrollment, person=Depends(authenticate)):
        require(person["side"] == "clinical" and person["actor_type"] == "human")
        with db.connect() as c:
            t = db.thread(c, body.thread_id, lock=True)
            views.authorize_read(c, t, person)
            patient(c, t, body.party_id)
            policy.consent_check(c, body.party_id, body.thread_id)
            token, eid = secrets.token_urlsafe(32), uuid4()
            c.execute(
                """INSERT INTO enrollments(enrollment_id,thread_id,party_id,token_hash,dob_hash)
                         VALUES (%s,%s,%s,%s,%s)""",
                (eid, body.thread_id, body.party_id, token_hash(token), dob_hash(token, body.dob)),
            )
            new = c.execute(
                """INSERT INTO consents(party_id,thread_id,status,scope_json) VALUES (%s,%s,'active','[]')
                              ON CONFLICT DO NOTHING RETURNING party_id""",
                (body.party_id, body.thread_id),
            ).fetchone()
            if new:
                audit.append(
                    c,
                    body.thread_id,
                    "consent_updated",
                    {"note": body.party_id, "actor_role": person["role"]},
                )
            return {
                "enrollment_id": str(eid),
                "thread_id": str(body.thread_id),
                "party_id": body.party_id,
                "token": token,
            }

    @router.post("/v1/enrollments/session")
    def redeem(body: Redemption, request: Request):
        with db.connect() as c:
            row = c.execute(
                "SELECT * FROM enrollments WHERE token_hash=%s FOR UPDATE", (token_hash(body.token),)
            ).fetchone()
            if not row or row["status"] != "active":
                raise RelayError(401, "UNAUTHENTICATED", "Invalid enrollment")
            if row["locked"]:
                raise RelayError(423, "LOCKED", "Enrollment locked")
            if hmac.compare_digest(dob_hash(body.token, body.dob), row["dob_hash"]):
                t = db.thread(c, row["thread_id"])
                policy.consent_check(c, row["party_id"], row["thread_id"])
                person = patient(c, t, row["party_id"])
                c.execute(
                    "UPDATE enrollments SET failed_attempts=0 WHERE enrollment_id=%s", (row["enrollment_id"],)
                )
                claims = {
                    **person,
                    "side": "patient",
                    "method": "link+dob",
                    "thread_id": str(row["thread_id"]),
                    "enrollment_id": str(row["enrollment_id"]),
                }
                key, jwk = request.app.state.signing
                return {
                    "token": crypto.issue_session(key, jwk["kid"], claims),
                    "thread_id": claims["thread_id"],
                }
            attempts = row["failed_attempts"] + 1
            c.execute(
                "UPDATE enrollments SET failed_attempts=%s,locked=%s WHERE enrollment_id=%s",
                (attempts, attempts >= 5, row["enrollment_id"]),
            )
        # Commit the attempt before returning the authentication failure.
        if attempts >= 5:
            raise RelayError(423, "LOCKED", "Enrollment locked")
        raise RelayError(401, "UNAUTHENTICATED", "Identity verification failed")

    def manage(c, t, party, person):
        require(
            person["actor_type"] == "human"
            and (person["side"] == "clinical" or person["participant_id"] == party)
        )
        require(policy.allowed_thread(t, person))
        patient(c, t, party)

    @router.put("/v1/consents/{party_id}")
    def grant(party_id: str, body: Consent, request: Request, person=Depends(authenticate)):
        with db.connect() as c:
            eng = Engine(c, body.thread_id, request.app.state.signing)
            manage(c, eng.t, party_id, person)
            # A revoked patient capability cannot reinstate itself.
            if person["side"] == "patient":
                views.authorize_read(c, eng.t, person)
            row = c.execute(
                """INSERT INTO consents(party_id,thread_id,status,scope_json) VALUES (%s,%s,'active',%s)
                 ON CONFLICT(party_id) DO UPDATE SET status='active',revoked_at=NULL,
                 scope_json=excluded.scope_json,updated_at=now() WHERE consents.thread_id=excluded.thread_id
                 RETURNING status""",
                (party_id, body.thread_id, Jsonb(body.scope)),
            ).fetchone()
            require(row, "Consent is already bound to another thread")
            eng.log("consent_updated", actor_role=person["role"], note=party_id)
            return {
                "party_id": party_id,
                "thread_id": str(body.thread_id),
                "status": "active",
                "scope": body.scope,
            }

    def existing(c, party):
        row = c.execute("SELECT * FROM consents WHERE party_id=%s", (party,)).fetchone()
        if not row:
            raise RelayError(404, "NOT_FOUND", "Consent not found")
        return row

    @router.get("/v1/consents/{party_id}")
    def get_consent(party_id: str, person=Depends(authenticate)):
        with db.connect() as c:
            row = existing(c, party_id)
            manage(c, db.thread(c, row["thread_id"]), party_id, person)
            return {
                "party_id": party_id,
                "thread_id": str(row["thread_id"]),
                "status": row["status"],
                "scope": row["scope_json"],
                "revoked_at": row["revoked_at"],
            }

    @router.post("/v1/consents/{party_id}/revoke")
    def revoke(party_id: str, request: Request, person=Depends(authenticate)):
        with db.connect() as c:
            row = existing(c, party_id)
            eng = Engine(c, row["thread_id"], request.app.state.signing)
            manage(c, eng.t, party_id, person)
            if person["side"] == "patient" and row["status"] == "active":
                views.authorize_read(c, eng.t, person)
            changed = c.execute(
                """UPDATE consents SET status='revoked',revoked_at=now(),updated_at=now()
                        WHERE party_id=%s AND status<>'revoked' RETURNING party_id""",
                (party_id,),
            ).fetchone()
            if changed:
                c.execute(
                    "UPDATE enrollments SET status='revoked' WHERE party_id=%s AND thread_id=%s",
                    (party_id, eng.tid),
                )
                c.execute(
                    "UPDATE agent_directory SET revoked_at=now() WHERE participant_id=%s AND revoked_at IS NULL",
                    (party_id,),
                )
                eng.log("consent_revoked", actor_role=person["role"], note=party_id)
                eng.emit(
                    "handoff",
                    {
                        "to_role": "ordering_provider",
                        "reason": "consent_revoked",
                        "summary": policy.ITEMS["notice.handoff_human"]["text"],
                    },
                    "all_participants",
                )
            return {"party_id": party_id, "status": "revoked"}

    return router
