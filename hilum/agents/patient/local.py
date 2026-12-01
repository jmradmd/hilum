"""Explicit in-process enrollment and receipt storage for standalone demo/test runs."""

import hashlib
import hmac
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from threading import Lock
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from . import gateway


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class PatientError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.error = {"code": code, "message": message}


def unauthenticated():
    return PatientError(401, "UNAUTHENTICATED", "Invalid patient session")


@dataclass
class LocalEnrollment:
    dob: date
    thread_id: str = field(default_factory=lambda: str(uuid4()))
    participant_id: str = "standalone-patient"
    patient_ref: str = ""
    accession: str = ""
    category: int = 2
    failed_attempts: int = 0
    messages: list = field(default_factory=list)
    receipts: dict = field(default_factory=dict)
    circuit_breaker_open: bool = False


class LocalStore:
    def __init__(self, enrollments, library):
        self.demo_tokens = {}
        for token, record in enrollments.items():
            self.demo_tokens.setdefault((record.patient_ref, record.accession, record.dob), []).append(token)
        self.enrollments = {digest(token): record for token, record in enrollments.items()}
        self.library = library
        self.lock = Lock()
        self.sessions = {}
        self.signer = gateway.GatewaySigner(Ed25519PrivateKey.generate(), "patient-standalone")

    def demo_active_enrollment(self, patient_ref, accession, dob, category, thread_id):
        with self.lock:
            tokens = self.demo_tokens.setdefault((patient_ref, accession, dob), [])
            available = [t for t in tokens if self.enrollments[digest(t)].failed_attempts < 5]
            if thread_id:
                match = next((t for t in available if self.enrollments[digest(t)].thread_id == thread_id), None)
                if match is None:
                    raise PatientError(409, "NOT_ENROLLED", "Patient check-in is not enrolled for this thread")
                return match
            if available:
                return available[0]
            token = "demo-active" if not self.enrollments else f"demo-active-{uuid4().hex}"
            record = LocalEnrollment(dob, patient_ref=patient_ref, accession=accession, category=category)
            tokens.append(token)
            self.enrollments[digest(token)] = record
            return token

    def redeem(self, token, dob):
        token_hash = digest(token)
        with self.lock:
            record = self.enrollments.get(token_hash)
            if record is None:
                raise unauthenticated()
            if record.failed_attempts < 5:
                if hmac.compare_digest(record.dob.isoformat(), dob.isoformat()):
                    record.failed_attempts = 0
                    now = datetime.now(timezone.utc)
                    expires = now + timedelta(hours=1)
                    session = self.signer.sign_session({
                        "sub": record.participant_id, "thread_id": record.thread_id, "jti": str(uuid4()),
                        "iat": int(now.timestamp()), "exp": int(expires.timestamp()),
                    })
                    self.sessions[digest(session)] = (token_hash, expires)
                    return {"token": session, "thread_id": record.thread_id}
                record.failed_attempts += 1
                if record.failed_attempts < 5:
                    raise PatientError(401, "UNAUTHENTICATED", "Identity verification failed")
            raise PatientError(423, "LOCKED", "Enrollment locked")

    def _session_record(self, token, session):
        token_hash = digest(token)
        bound = self.sessions.get(digest(session))
        if bound and hmac.compare_digest(bound[0], token_hash) and bound[1] > datetime.now(timezone.utc):
            record = self.enrollments[token_hash]
            if record.failed_attempts < 5:
                return record
        raise unauthenticated()

    def open_breaker(self, token, session):
        with self.lock:
            self._session_record(token, session).circuit_breaker_open = True

    def context(self, token, session, *, include_messages=True):
        with self.lock:
            record = self._session_record(token, session)
            return {
                "thread_id": record.thread_id, "patient_ref": record.patient_ref, "accession": record.accession,
                "circuit_breaker_open": record.circuit_breaker_open, "offline": False,
                **({"messages": list(record.messages)} if include_messages else {}),
            }

    def _append(self, record, source, kind, body, *, key=None, reply=None):
        patient = source == "patient"
        participant = record.participant_id if patient else "relay"
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        envelope = self.signer.sign({
            "contract_version": gateway.VERSION, "thread_id": record.thread_id, "message_id": str(uuid4()),
            "type": kind, "body": body, "visibility": {"scope": "all_participants"},
            "sender": {
                "actor_type": "human" if patient else "system",
                "role": source, "participant_id": participant,
            },
            "created_at": stamp, "nonce": gateway.b64url(uuid4().bytes),
            "sequence": 1 + sum(m["envelope"]["sender"]["role"] == source for m in record.messages),
            "idempotency_key": key or str(uuid4()),
            "authn": {
                "issuer": "patient-standalone", "auth_time": stamp,
                "subject_sha256": digest(participant), "method": "link+dob" if patient else "dev_jwt",
            },
            **({"in_reply_to": reply} if reply else {}),
        })
        receipt = {"message_id": envelope["message_id"], "relay_seq": len(record.messages) + 1}
        record.messages.append({"relay_seq": receipt["relay_seq"], "envelope": envelope})
        return receipt

    def post(self, token, session, submission):
        with self.lock:
            record = self._session_record(token, session)
            if submission.key in record.receipts:
                saved, receipt = record.receipts[submission.key]
                if saved != submission:
                    raise PatientError(409, "IDEMPOTENCY_CONFLICT", "Action key already bound")
                return {**receipt, "duplicate": True}

            body = submission.body
            receipt = self._append(record, "patient", submission.kind, body, key=submission.key)
            mid = receipt["message_id"]
            if submission.kind == "symptom_report" and body.get("possible_red_flag"):
                self._append(record, "relay", "question", gateway.confirm_question(self.library), reply=mid)
            if submission.kind == "answer" and body["red_flag"] and not any(
                message["envelope"]["type"] == "safety_net" for message in record.messages
            ):
                item = gateway.get_emergency_item(self.library)
                self._append(record, "relay", "safety_net", {
                    "item_id": gateway.EMERGENCY, "title": item["title"], "instruction": item["instruction"],
                    "escalated_to_category": 1, "superseded_category": record.category,
                    "discloses_result": False, "trigger_message_id": mid,
                }, reply=mid)
                record.category = 1
            record.receipts[submission.key] = (submission, receipt)
            return {**receipt, "duplicate": False}
