"""HTTP adapter for the deterministic patient gateway."""

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import socket
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import psycopg
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from . import companion, gateway
from .local import LocalStore, PatientError, digest, unauthenticated

LOGGER = logging.getLogger(__name__)
SESSION_COOKIE = "hilum_patient_session"
PATIENT_ROLES = {"patient", "patient_proxy", "caregiver"}


class VerifyDOB(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dob: date

    @field_validator("dob", mode="before")
    @classmethod
    def calendar_date(cls, value):
        if not isinstance(value, str) or len(value) != 10:
            raise ValueError("Expected YYYY-MM-DD")
        parsed = date.fromisoformat(value)
        if value != parsed.isoformat():
            raise ValueError("Expected YYYY-MM-DD")
        return parsed


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["answer", "symptom_report", "question"] | None = None
    item_id: str | None = None
    selected_option_id: str | None = None
    selected_option_ids: list[str] | None = Field(default=None, min_length=1, max_length=6)
    text: str | None = Field(default=None, max_length=10000)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    # Client-side hints from apps/patient OutboxQueue; server-side gateway remains authoritative.
    red_flag: bool | None = None
    possible_red_flag: bool | None = None
    matched_terms: list[str] | None = None


class CompanionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=4000, validation_alias=AliasChoices("text", "question"))
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class InactiveThreadConsent(PatientError):
    pass


class Relay:
    def __init__(self, base_url, db_url, transport):
        self.base_url = base_url
        self.db_url = db_url
        self.transport = transport

    @asynccontextmanager
    async def lifespan(self, _app):
        async with httpx.AsyncClient(
            base_url=self.base_url or "http://relay:8100", timeout=5, transport=self.transport, trust_env=False,
        ) as client:
            self.client = client
            yield

    async def request(self, method, path, *, session=None, payload=None):
        if not self.base_url and self.transport is None:
            raise PatientError(503, "UNAVAILABLE", "Enrollment service unavailable")
        headers = {"Authorization": f"Bearer {session}"} if session else None
        try:
            response = await self.client.request(method, path, headers=headers, json=payload)
            if response.is_success:
                return response.json()
            if response.status_code == 423:
                raise PatientError(423, "LOCKED", "Enrollment locked")
            if response.status_code == 403 and path == "/v1/enrollments":
                error = response.json()["error"]
                if error["code"] == "NOT_PERMITTED" and error["message"] == "Patient consent is inactive for this thread":
                    raise InactiveThreadConsent(403, error["code"], error["message"])
            if response.status_code in (401, 403):
                raise unauthenticated()
            if response.status_code in (404, 409, 422):
                error = response.json()["error"]
                raise PatientError(response.status_code, error["code"], error["message"])
        except (httpx.HTTPError, ValueError, TypeError, KeyError, UnicodeError) as exc:
            raise PatientError(503, "UNAVAILABLE", "Care team service unavailable") from exc
        raise PatientError(503, "UNAVAILABLE", "Care team service unavailable")

    async def redeem(self, token, dob):
        return await self.request("POST", "/v1/enrollments/session", payload={"token": token, "dob": dob.isoformat()})

    @staticmethod
    def _claims(session):
        try:
            _, payload, _ = session.split(".")
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            if (
                claims["side"] == "patient" and claims["method"] == "link+dob"
                and claims["actor_type"] == "human" and claims["role"] in PATIENT_ROLES
            ):
                return UUID(claims["thread_id"]), UUID(claims["enrollment_id"]), claims["participant_id"]
        except (ValueError, TypeError, KeyError, AttributeError):
            raise unauthenticated() from None
        raise unauthenticated()

    async def _binding(self, token, tid, eid, participant):
        try:
            async with await psycopg.AsyncConnection.connect(self.db_url, connect_timeout=3) as connection:
                cursor = await connection.execute(
                    """SELECT t.circuit_breaker_open,
                              (SELECT value_json FROM relay_meta WHERE key='llm_chaos_offline')
                       FROM enrollments e JOIN threads t ON t.thread_id=e.thread_id
                       WHERE e.enrollment_id=%s AND e.thread_id=%s AND e.party_id=%s
                         AND e.token_hash=%s AND NOT e.locked AND e.status='active'""",
                    (eid, tid, participant, digest(token)),
                )
                row = await cursor.fetchone()
        except psycopg.Error as exc:
            raise PatientError(503, "UNAVAILABLE", "Patient safety state unavailable") from exc
        if row is None:
            raise unauthenticated()
        return row[0], row[1] is True

    async def context(self, token, session):
        # Relay validates the JWT and consent. The enrollment lookup additionally
        # binds the verified session to this exact link capability.
        tid, eid, participant = self._claims(session)
        thread = await self.request("GET", f"/v1/threads/{tid}", session=session)
        opened, offline = await self._binding(token, tid, eid, participant) if self.db_url else (False, False)
        return {**thread, "circuit_breaker_open": opened, "offline": offline}

    async def messages(self, thread_id, session):
        result = await self.request("GET", f"/v1/threads/{thread_id}/messages?view=patient", session=session)
        return result["messages"]

    async def open_breaker(self, thread_id):
        if not self.db_url:
            return
        try:
            async with await psycopg.AsyncConnection.connect(self.db_url, connect_timeout=3) as connection:
                await connection.execute(
                    "UPDATE threads SET circuit_breaker_open=true WHERE thread_id=%s AND NOT circuit_breaker_open",
                    (thread_id,),
                )
        except psycopg.Error:
            LOGGER.warning("Unable to persist patient circuit breaker before submitting to relay", exc_info=False)
            # The local breaker stays open and the relay still gets a chance to deliver the report.

    async def post(self, thread_id, session, submission):
        return await self.request("POST", "/v1/human/actions", session=session, payload={
            "thread_id": thread_id, "action": "post", "type": submission.kind,
            "visibility": {"scope": "all_participants"}, "body": submission.body,
            "idempotency_key": submission.key,
        })


def _env_positive_int(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)).strip())
        return value if value > 0 else default
    except ValueError:
        return default


def _is_loopback(ip: str) -> bool:
    host = (ip or "").strip().lower()
    if host in {"localhost", "testclient"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _docker_bridge_gateways() -> set[str]:
    if not Path("/.dockerenv").exists():
        return set()
    try:
        lines = Path("/proc/net/route").read_text(encoding="utf-8").splitlines()[1:]
    except OSError:
        return set()
    gateways: set[str] = set()
    for line in lines:
        cols = line.split()
        if len(cols) >= 3 and cols[1] == "00000000":
            try:
                raw = bytes.fromhex(cols[2])
                if len(raw) == 4:
                    gateways.add(str(ipaddress.IPv4Address(int.from_bytes(raw, "little"))))
            except ValueError:
                continue
    return gateways


def _is_local_host_checkin(client_ip: str, expected_pin: str) -> bool:
    if _is_loopback(client_ip):
        return True
    if expected_pin:
        return False
    patient_bind = os.getenv("PATIENT_BIND", "127.0.0.1")
    openpacs_bind = os.getenv("OPENPACS_BIND", "127.0.0.1")
    if not (_is_loopback(patient_bind) and _is_loopback(openpacs_bind)):
        return False
    return client_ip in _docker_bridge_gateways()


def _docker_patient_app_ips() -> set[str]:
    if not Path("/.dockerenv").exists():
        return set()
    try:
        infos = socket.getaddrinfo("patient-app", None)
    except OSError:
        return set()
    ips: set[str] = set()
    for _family, _type, _proto, _canon, sockaddr in infos:
        if sockaddr and sockaddr[0]:
            ips.add(str(sockaddr[0]).strip().lower())
    return ips


def _trusted_proxy_ips() -> set[str]:
    configured = {
        part.strip().lower()
        for part in os.getenv("PATIENT_TRUSTED_PROXIES", "").split(",")
        if part.strip()
    }
    return configured | _docker_patient_app_ips()


def _is_trusted_proxy(host: str) -> bool:
    peer = (host or "").strip().lower()
    if not peer:
        return False
    if _is_loopback(peer):
        return True
    return peer in _trusted_proxy_ips()


def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client and request.client.host else ""
    if _is_trusted_proxy(peer):
        real_ip = (request.headers.get("X-Real-IP") or "").strip()
        if real_ip:
            return real_ip
        forwarded = (request.headers.get("X-Forwarded-For") or "").strip()
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if first:
                return first
    return peer


class _RateLimiter:
    """Thread-safe sliding-window per-key and global rate limiter."""

    def __init__(self, per_key_limit: int, global_limit: int, window_s: float = 60.0):
        self.per_key_limit = max(1, per_key_limit)
        self.global_limit = max(1, global_limit)
        self.window_s = window_s
        self._lock = Lock()
        self._global: deque[float] = deque()
        self._per_key: dict[str, deque[float]] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_s
        with self._lock:
            while self._global and self._global[0] <= cutoff:
                self._global.popleft()
            if len(self._global) >= self.global_limit:
                return False
            bucket = self._per_key.get(key)
            if bucket is None:
                if len(self._per_key) > 2048:
                    stale = [k for k, q in self._per_key.items() if not q or q[-1] <= cutoff]
                    for k in stale:
                        del self._per_key[k]
                bucket = deque()
                self._per_key[key] = bucket
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.per_key_limit:
                return False
            bucket.append(now)
            self._global.append(now)
            return True


def _credential(request):
    header = request.headers.get("Authorization")
    if header is not None:
        scheme, _, token = header.partition(" ")
        return token if scheme.lower() == "bearer" else None
    return request.cookies.get(SESSION_COOKIE)


def _sanitize_key(token: str, key: str | None) -> str | None:
    """Prevent raw patient enrollment link tokens from leaking into relay idempotency keys."""
    if not key or not token or token not in key:
        return key
    return "pat:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def _sanitize_receipt(receipt):
    """Strip internal global sequence and audit hash fields from patient-facing receipts."""
    if not isinstance(receipt, dict):
        return receipt
    return {k: v for k, v in receipt.items() if k not in {"relay_seq", "audit_hash"}}


def _visible(messages, approved_status_notes=frozenset()):
    visible = []
    for message in messages:
        envelope = message["envelope"]
        if (
            envelope["visibility"]["scope"] == "all_participants"
            and envelope["type"] not in {"finding", "proposal", "order_draft", "approval_request", "approval"}
            and envelope["body"].get("discloses_result") is not True
        ):
            sanitized = {k: v for k, v in envelope.items() if k not in {"relay_seq", "audit_hash"}}
            body = dict(sanitized["body"])
            if sanitized["type"] == "status" and "note" in body and body["note"] not in approved_status_notes:
                body.pop("note", None)
            sanitized["body"] = body
            visible.append({**sanitized, "envelope": sanitized})
    return visible


def _history(messages):
    emergency = alerted = confirm = screened = False
    symptoms = set()
    reports = set()
    for message in messages:
        envelope = message["envelope"]
        body = envelope["body"]
        kind = envelope["type"]
        if envelope["sender"]["role"] in PATIENT_ROLES:
            if kind == "answer" and body.get("item_id") == gateway.SYMPTOM_CHECK:
                symptoms.update(body.get("selected_option_ids", []))
                if body.get("selected_option_id"):
                    symptoms.add(body["selected_option_id"])
            if kind == "answer" and body.get("item_id") == gateway.CONFIRM:
                confirm = False
            if kind == "symptom_report":
                alerted = True
                reports.add(body["text"])
                if body.get("possible_red_flag"):
                    screened = confirm = True
        if kind == "question" and body.get("item_id") == gateway.CONFIRM:
            screened = confirm = True
        if kind == "safety_net" and body.get("item_id") == gateway.EMERGENCY:
            emergency = alerted = True
    return emergency, alerted, confirm, screened, symptoms, reports


def create_app(*, local_enrollments=None, relay_transport=None, companion_model_caller=None):
    profile = os.getenv("APP_PROFILE", "prod")
    safe_dial = gateway.validate_safe_dial_config(profile, os.getenv("DEMO_SAFE_DIAL", "0"))
    if local_enrollments is not None and profile not in {"demo", "test"}:
        raise RuntimeError("Standalone patient enrollments require APP_PROFILE=demo or test")
    library = gateway.load_question_library()
    approved_status_notes = frozenset(
        item["text"]
        for key, item in library.get("items", {}).items()
        if key.startswith("status.") and isinstance(item, dict) and isinstance(item.get("text"), str)
    )
    bundle = gateway.load_seed_bundle()
    institution = yaml.safe_load((gateway.ROOT / "config/institution.yaml").read_text(encoding="utf-8"))
    timezone = ZoneInfo(institution["timezone"])
    dial_href = None if safe_dial else f"tel:{institution['emergency_number']}"
    secure = gateway.cookie_secure_flag(os.getenv("PUBLIC_PATIENT_BASE_URL", ""))
    relay = Relay(os.getenv("RELAY_URL"), os.getenv("HILUM_DB_URL"), relay_transport)
    local = LocalStore(local_enrollments, library) if local_enrollments is not None else None
    signer = gateway.GatewaySigner(Ed25519PrivateKey.generate(), f"patient-gateway-{uuid4().hex[:12]}")
    bindings = {}
    opened_threads = set()
    lock = Lock()
    checkin_limiter = _RateLimiter(
        _env_positive_int("PATIENT_CHECKIN_RATE_LIMIT", 30),
        _env_positive_int("PATIENT_CHECKIN_GLOBAL_RATE_LIMIT", 90),
    )
    companion_limiter = _RateLimiter(
        _env_positive_int("PATIENT_COMPANION_RATE_LIMIT", 12),
        _env_positive_int("PATIENT_COMPANION_GLOBAL_RATE_LIMIT", 40),
    )
    app = FastAPI(title="Patient Gateway", version=gateway.VERSION, lifespan=relay.lifespan)

    @app.exception_handler(PatientError)
    async def patient_error(request, exc):
        return JSONResponse(status_code=exc.status, content={"error": exc.error})

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse(status_code=422, content={"error": {
            "code": "INVALID_REQUEST", "message": "Invalid patient request",
        }})

    @app.middleware("http")
    async def private_link(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith(("/p/v1/link/", "/p/v1/demo/")):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def state(context=None, **overrides):
        if context:
            with lock:
                locally_open = context["thread_id"] in opened_threads
        else:
            locally_open = False
        return gateway.evaluate_circuit_breaker(
            library,
            already_open=locally_open or bool(context and context["circuit_breaker_open"]),
            offline=gateway.enabled(os.getenv("LLM_CHAOS_OFFLINE", "0")) or bool(context and context["offline"]),
            **overrides,
        )

    async def get_context(token, session, *, include_messages=True):
        if not session:
            raise unauthenticated()
        if local is not None:
            context = local.context(token, session, include_messages=include_messages)
        else:
            if not relay.db_url:
                with lock:
                    bound = bindings.get(digest(session))
                if bound != digest(token):
                    raise unauthenticated()
            context = await relay.context(token, session)
            if include_messages:
                context["messages"] = await relay.messages(context["thread_id"], session)
        if include_messages:
            context["messages"] = _visible(context["messages"], approved_status_notes)
        return context

    async def latch_breaker(token, session, thread_id):
        with lock:
            opened_threads.add(thread_id)
        if local is not None:
            local.open_breaker(token, session)
        else:
            await relay.open_breaker(thread_id)

    async def patient_messages(token, session, thread_id, *, after_receipt=False):
        if local is not None:
            return local.context(token, session)["messages"]
        try:
            return await relay.messages(thread_id, session)
        except PatientError as exc:
            if not after_receipt or exc.status != 503:
                raise
            LOGGER.warning("Patient message history unavailable after receipt")
            return []

    def card(context, symptoms, reports, alerted):
        chart = gateway.chart_facts(
            bundle, context["patient_ref"], context["accession"], datetime.now(timezone).date(),
            replay_study_day=profile in {"demo", "test"},
        )
        return gateway.build_ems_summary_card(
            chart, symptom_ids=symptoms, symptom_reports=reports, alerted=alerted, library=library,
        )

    def items(*, emergency=False, confirm=False):
        active = {gateway.SYMPTOM_CHECK: gateway.get_symptom_check_item(library)}
        if emergency:
            active[gateway.EMERGENCY] = gateway.get_emergency_item(library)
        if confirm:
            active[gateway.CONFIRM] = gateway.get_confirm_item(library)
        return active

    def link_fields():
        return {
            "discloses_result": False,
            "demo_safe_dial": safe_dial,
            "emergency_dial_href": dial_href,
            "demo_mode": companion.effective_demo_mode(),
        }

    def is_chaos_offline(context=None):
        return gateway.enabled(os.getenv("LLM_CHAOS_OFFLINE", "0")) or bool(context and context["offline"])

    @app.get("/healthz")
    async def health():
        return {"ok": True, "service": "patient-gateway", "contract_version": gateway.VERSION,
                "demo_safe_dial": safe_dial, "app_profile": profile,
                "demo_mode": "replay" if companion.effective_demo_mode() == "replay" else "live",
                "agent_runtime": gateway.agent_runtime()}

    DEMO_CASES = {
        "a": ("SYN-ACC-A001", "Patient/syn-patient-casea", date(1958, 3, 14), "hero.dvt-pe", 2),
        "b": ("SYN-ACC-B001", "Patient/syn-patient-caseb", date(1965, 3, 24), "critical.two-party", 1),
        "c": ("SYN-ACC-C001", "Patient/syn-patient-casec", date(1972, 11, 2), "followup.incidental", 3),
        "d": ("SYN-ACC-D002", "Patient/syn-patient-cased", date(1963, 5, 16), "followup.incidental", 2),
    }

    @app.post("/p/v1/demo/active-checkin")
    async def demo_active_checkin(request: Request, response: Response, thread_id: str | None = Query(default=None)):
        if profile not in {"demo", "test"}:
            raise PatientError(404, "NOT_FOUND", "Not found")
        client_ip = _client_ip(request)
        expected_pin = os.getenv("PATIENT_DEMO_PIN", "").strip()
        if not _is_local_host_checkin(client_ip, expected_pin):
            supplied_pin = (request.headers.get("X-Patient-Demo-Pin") or request.query_params.get("pin") or "").strip()
            if not expected_pin or not hmac.compare_digest(supplied_pin, expected_pin):
                raise PatientError(403, "FORBIDDEN", "Demo check-in requires authorization")
        if not checkin_limiter.allow(client_ip):
            raise PatientError(429, "RATE_LIMITED", "Too many check-in attempts")
        case_key = (request.query_params.get("case") or "a").strip().lower()
        if case_key not in DEMO_CASES:
            raise PatientError(422, "INVALID_REQUEST", "Unknown demo case")
        requested_thread_id = thread_id.strip() if thread_id and thread_id.strip() else None
        demo_acc, demo_patient, demo_dob, demo_scenario, demo_cat = DEMO_CASES[case_key]
        if local is not None:
            token = local.demo_active_enrollment(demo_patient, demo_acc, demo_dob, demo_cat, requested_thread_id)
            verified = local.redeem(token, demo_dob)
            session = verified["token"]
        else:
            clinical = await relay.request("POST", "/v1/dev/login", payload={
                "role": "ordering_provider",
                "participant_id": "demo-provider",
                "actor_type": "human",
                "actor_display": "Dr. Elena Rostova",
                "actor_credential": "MD",
            })
            clinical_session = clinical["token"]
            listed = await relay.request("GET", f"/v1/threads?accession={demo_acc}", session=clinical_session)
            candidates = [
                thread for thread in listed["threads"]
                if thread.get("state") != "CLOSED" and thread.get("patient_ref") == demo_patient
                and thread.get("accession") == demo_acc
            ]
            if requested_thread_id:
                candidates = [t for t in candidates if t["thread_id"] == requested_thread_id]
            candidates.sort(
                key=lambda t: (t["thread_id"] == requested_thread_id, t.get("updated_at") or t.get("created_at") or "",
                               t.get("created_at") or ""),
                reverse=True,
            )

            async def enroll(tid, party):
                return await relay.request("POST", "/v1/enrollments", session=clinical_session, payload={
                    "thread_id": tid, "party_id": party, "dob": demo_dob.isoformat(),
                })

            for thread in candidates:
                patient = next((p for p in thread["participants"]
                                if p["role"] == "patient" and p["actor_type"] == "human"), None)
                if patient is None:
                    continue
                try:
                    enrolled = await enroll(thread["thread_id"], patient["participant_id"])
                except InactiveThreadConsent:
                    continue
                break
            else:
                if requested_thread_id:
                    raise PatientError(409, "NOT_ENROLLED", "Patient check-in is not enrolled for this thread")
                demo_party = f"pat-{case_key}-{uuid4().hex[:8]}"
                thread = await relay.request("POST", "/v1/threads", session=clinical_session, payload={
                    "scenario_id": demo_scenario,
                    "accession": demo_acc,
                    "category": demo_cat,
                    "patient_ref": demo_patient,
                    "participants": [
                        {"participant_id": "demo-radiologist", "actor_type": "human", "role": "radiologist"},
                        {"participant_id": "demo-provider", "actor_type": "human", "role": "ordering_provider"},
                        {"participant_id": "demo-covering-do", "actor_type": "human", "role": "covering_provider"},
                        {"participant_id": "demo-covering-pa", "actor_type": "human", "role": "covering_provider"},
                        {"participant_id": "demo-covering-np", "actor_type": "human", "role": "covering_provider"},
                        {"participant_id": "demo-technologist", "actor_type": "human", "role": "technologist"},
                        {"participant_id": "radiologist-agent", "actor_type": "agent", "role": "radiologist"},
                        {"participant_id": "provider-agent", "actor_type": "agent", "role": "ordering_provider"},
                        {"participant_id": "technologist-agent", "actor_type": "agent", "role": "technologist"},
                        {"participant_id": "demo-navigator", "actor_type": "human", "role": "care_navigator"},
                        {"participant_id": "navigator-agent", "actor_type": "agent", "role": "care_navigator"},
                        {"participant_id": demo_party, "actor_type": "human", "role": "patient"},
                    ],
                })
                enrolled = await enroll(thread["thread_id"], demo_party)
            token = enrolled["token"]
            verified = await relay.redeem(token, demo_dob)
            session = verified["token"]
            if not relay.db_url:
                with lock:
                    bindings[digest(session)] = digest(token)
        context = await get_context(token, session)
        emergency, alerted, confirm, screened, symptoms, reports = _history(context["messages"])
        safety = state(context, emergency=emergency, matches=screened)
        active_items = items(emergency=emergency, confirm=confirm)
        response.set_cookie(
            SESSION_COOKIE, session, path=gateway.cookie_path_for_token(token),
            secure=secure, samesite="lax", httponly=True, max_age=3600,
        )
        return {
            **link_fields(), "ok": True, "token": token, "verified": True, "authenticated": True,
            "thread_id": context["thread_id"],
            "items": active_items,
            "active_items": active_items,
            "messages": context["messages"],
            "chaos_offline": is_chaos_offline(context),
            "circuit_breaker_open": safety["circuit_breaker_open"],
            "companion_banner": safety["companion_banner"],
            "emergency_triggered": emergency, "emergency_now": emergency,
            "care_team_alerted": alerted, "selected_option_ids": sorted(symptoms),
            "safety_net": {**gateway.get_emergency_item(library), "item_id": gateway.EMERGENCY} if emergency else None,
            "ems_summary_card": card(context, symptoms, reports, alerted),
        }

    @app.get("/p/v1/link/{token}")
    async def link(token: str, request: Request):
        try:
            context = await get_context(token, _credential(request))
        except PatientError as exc:
            if exc.status != 401:
                raise
            safety = state()
            return {**link_fields(), "authenticated": False, "verified": False, "active_items": items(),
                    "chaos_offline": is_chaos_offline(),
                    "circuit_breaker_open": safety["circuit_breaker_open"],
                    "companion_banner": safety["companion_banner"]}
        emergency, alerted, confirm, screened, symptoms, reports = _history(context["messages"])
        safety = state(context, emergency=emergency, matches=screened)
        return {
            **link_fields(), "authenticated": True, "verified": True,
            "active_items": items(emergency=emergency, confirm=confirm),
            "chaos_offline": is_chaos_offline(context),
            "circuit_breaker_open": safety["circuit_breaker_open"], "companion_banner": safety["companion_banner"],
            "thread_id": context["thread_id"], "messages": context["messages"],
            "emergency_triggered": emergency, "emergency_now": emergency,
            "care_team_alerted": alerted, "selected_option_ids": sorted(symptoms),
            "safety_net": {**gateway.get_emergency_item(library), "item_id": gateway.EMERGENCY} if emergency else None,
            "ems_summary_card": card(context, symptoms, reports, alerted),
        }

    @app.post("/p/v1/link/{token}/verify-dob")
    async def verify_dob(token: str, body: VerifyDOB, response: Response):
        verified = local.redeem(token, body.dob) if local is not None else await relay.redeem(token, body.dob)
        session = verified["token"]
        if local is None and not relay.db_url:
            with lock:
                bindings[digest(session)] = digest(token)
        context = await get_context(token, session)
        emergency, alerted, confirm, screened, symptoms, reports = _history(context["messages"])
        safety = state(context, emergency=emergency, matches=screened)
        response.set_cookie(SESSION_COOKIE, session, path=gateway.cookie_path_for_token(token),
                            secure=secure, samesite="lax", httponly=True, max_age=3600)
        return {
            **link_fields(), "verified": True, "authenticated": True, "thread_id": context["thread_id"],
            "items": items(emergency=emergency, confirm=confirm),
            "messages": context["messages"],
            "chaos_offline": is_chaos_offline(context),
            "circuit_breaker_open": safety["circuit_breaker_open"], "companion_banner": safety["companion_banner"],
            "emergency_triggered": emergency, "emergency_now": emergency,
            "care_team_alerted": alerted, "selected_option_ids": sorted(symptoms),
            "safety_net": {**gateway.get_emergency_item(library), "item_id": gateway.EMERGENCY} if emergency else None,
            "ems_summary_card": card(context, symptoms, reports, alerted),
        }

    @app.post("/p/v1/link/{token}/answer", status_code=202)
    async def answer(token: str, body: Answer, request: Request):
        matches = gateway.screen_free_text(body.text, library) if body.text is not None else []
        session = _credential(request)
        context = await get_context(token, session, include_messages=False)
        thread_id = context["thread_id"]
        try:
            if body.selected_option_ids is not None and body.selected_option_id is not None:
                raise ValueError("Use one selection field")
            selected = body.selected_option_ids or ([body.selected_option_id] if body.selected_option_id is not None else [])
            submissions = gateway.prepare_submissions(
                library, kind=body.type, text=body.text, matches=matches, item_id=body.item_id,
                selected=selected, base_key=_sanitize_key(token, body.idempotency_key),
            )
        except ValueError as exc:
            raise PatientError(422, "INVALID_REQUEST", str(exc)) from exc

        red_option = any(submission.body.get("red_flag") for submission in submissions)
        negative = body.item_id == gateway.CONFIRM and selected == ["no"]
        if red_option or matches:
            await latch_breaker(token, session, thread_id)
        receipts = []
        for submission in submissions:
            receipt = local.post(token, session, submission) if local is not None else await relay.post(
                thread_id, session, submission,
            )
            receipts.append(_sanitize_receipt(receipt))

        messages = await patient_messages(token, session, thread_id, after_receipt=True)
        emergency, alerted, confirm, screened, symptoms, reports = _history(_visible(messages, approved_status_notes))
        for submission in submissions:
            if submission.kind == "symptom_report" or submission.body.get("red_flag"):
                alerted = True
            if submission.kind == "symptom_report":
                reports.add(submission.body["text"])
            if submission.body.get("item_id") == gateway.SYMPTOM_CHECK and submission.kind == "answer":
                symptoms.add(submission.body["selected_option_id"])
        emergency = emergency or red_option
        safety = state(
            context, emergency=emergency, matches=matches or screened, negative_confirmation=negative,
        )
        if body.item_id == gateway.SYMPTOM_CHECK and selected == ["none"]:
            safety["after_text"] = gateway.get_symptom_check_item(library)["after_text"]["none"]
        return {
            **link_fields(), **safety, "ok": True, "receipts": receipts,
            "emergency": emergency, "emergency_now": emergency,
            "care_team_alerted": alerted, "selected_option_ids": sorted(symptoms),
            "chaos_offline": is_chaos_offline(context),
            "possible_red_flag": bool(matches), "matched_terms": matches,
            "safety_net": gateway.get_emergency_item(library) if emergency else None,
            "confirm_item": gateway.get_confirm_item(library) if (matches or confirm) and not emergency else None,
            "ems_summary_card": card(context, symptoms, reports, alerted),
        }

    @app.post("/p/v1/link/{token}/companion")
    async def companion_turn(token: str, body: CompanionRequest, request: Request):
        # Mandatory 34-term red-flag screen runs BEFORE any model or companion logic.
        matches = gateway.screen_free_text(body.text, library)
        session = _credential(request)
        context = await get_context(token, session, include_messages=not matches)
        thread_id = context["thread_id"]

        receipts = []
        if matches:
            await latch_breaker(token, session, thread_id)
            submissions = gateway.prepare_submissions(
                library,
                kind="symptom_report",
                text=body.text,
                matches=matches,
                item_id=None,
                selected=[],
                base_key=_sanitize_key(token, body.idempotency_key),
            )
            for submission in submissions:
                receipt = local.post(token, session, submission) if local is not None else await relay.post(
                    thread_id, session, submission,
                )
                receipts.append(_sanitize_receipt(receipt))
            messages = await patient_messages(token, session, thread_id, after_receipt=True)
            context["messages"] = _visible(messages, approved_status_notes)

        emergency, alerted, confirm, screened, symptoms, reports = _history(context["messages"])
        if matches:
            alerted = confirm = True
            reports.add(body.text)
        with lock:
            locally_open = thread_id in opened_threads

        breaker_open = locally_open or context["circuit_breaker_open"] or emergency or screened
        offline_now = is_chaos_offline(context)
        rate_limited = False
        if not matches and not breaker_open and not offline_now:
            rate_limited = not companion_limiter.allow(f"{digest(token)}:{_client_ip(request)}")

        result = await companion.respond(
            body.text,
            library=library,
            circuit_breaker_open=breaker_open,
            offline=offline_now,
            demo_mode=companion.effective_demo_mode(),
            model_caller=companion_model_caller,
            rate_limited=rate_limited,
        )
        if not result.circuit_breaker_open:
            # A different request or worker may have latched the thread during generation.
            messages = await patient_messages(token, session, thread_id)
            emergency, alerted, confirm, screened, symptoms, reports = _history(_visible(messages, approved_status_notes))
            context = await get_context(token, session, include_messages=False)
            safety = state(context, emergency=emergency, matches=screened)
            if safety["circuit_breaker_open"]:
                banner = safety["companion_banner"]
                result = replace(result, reply=banner, companion_banner=banner, circuit_breaker_open=True,
                                 chaos_offline=is_chaos_offline(context), guarded=True)
        return {
            **link_fields(),
            "ok": True,
            "reply": result.reply,
            "discloses_result": False,
            "circuit_breaker_open": result.circuit_breaker_open,
            "companion_banner": result.companion_banner,
            "chaos_offline": result.chaos_offline,
            "possible_red_flag": result.red_flag_triggered or bool(matches),
            "matched_terms": result.matched_terms,
            "llm_calls": result.llm_calls,
            "mode": result.mode,
            "guarded": result.guarded,
            "emergency": emergency,
            "emergency_now": emergency,
            "care_team_alerted": alerted,
            "receipts": receipts,
            "confirm_item": gateway.get_confirm_item(library) if (matches or confirm) and not emergency else None,
            "safety_net": gateway.get_emergency_item(library) if emergency else None,
            "ems_summary_card": card(context, symptoms, reports, alerted),
        }

    return app


app = create_app()
