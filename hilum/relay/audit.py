from collections import defaultdict
from datetime import datetime
import re
import threading

from psycopg.types.json import Jsonb

from . import crypto, db, policy
from .errors import RelayError
from .jcs import subject_hash
from .validator import VERSION, validate

GENESIS = "0" * 64
MESSAGE_EVENTS = {"message_emitted", "message_accepted"}
_VALID_AUDIT_DIGESTS = set()
_VALID_MESSAGE_DIGESTS = set()
_VALID_CACHE_LOCK = threading.Lock()
_MAX_VALID_CACHE = 100_000


def _validate_cached(kind, obj, key, cache_set, version=VERSION):
    with _VALID_CACHE_LOCK:
        if key in cache_set:
            return
    validate(kind, obj, version=version)
    with _VALID_CACHE_LOCK:
        if len(cache_set) >= _MAX_VALID_CACHE:
            cache_set.clear()
        cache_set.add(key)


def prepare(c, tid, kind, details, version=VERSION):
    c.execute("SELECT pg_advisory_xact_lock(8100, 42)")
    snapshot = c.execute(
        """SELECT t.contract_version,tip.seq,tip.hash FROM threads t
           LEFT JOIN (SELECT seq,hash FROM relay_audit ORDER BY seq DESC LIMIT 1) tip ON true
           WHERE t.thread_id=%s""",
        (tid,),
    ).fetchone()
    if not snapshot:
        raise RelayError(404, "NOT_FOUND", "Unknown thread")
    if version != snapshot["contract_version"]:
        raise RelayError(422, "SCHEMA_INVALID", "Audit contract version differs from the stored thread")
    # Explicit transactional numbering avoids nontransactional nextval gaps after rollbacks.
    event = {
        "contract_version": version,
        "seq": (snapshot["seq"] or 0) + 1,
        "prev_hash": snapshot["hash"] if snapshot["seq"] is not None else GENESIS,
        "event_type": kind,
        "thread_id": str(tid),
        "created_at": db.iso(db.now()),
        "details": details,
    }
    event["hash"] = subject_hash(event)
    validate("audit-event", event, version=version)
    return event


def insert(c, event):
    c.execute(
        """INSERT INTO relay_audit(seq,prev_hash,hash,event_type,thread_id,created_at,details,event_json)
                 VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            event["seq"],
            event["prev_hash"],
            event["hash"],
            event["event_type"],
            event["thread_id"],
            event["created_at"],
            Jsonb(event["details"]),
            Jsonb(event),
        ),
    )
    return event["hash"]


def append(c, tid, kind, details, version=VERSION):
    return insert(c, prepare(c, tid, kind, details, version=version))


def signing_jwk(c, envelope, relay_jwk, historical=False, directory=None):
    kid = envelope["signature"]["kid"]
    if kid == relay_jwk["kid"]:
        return relay_jwk
    if directory is not None:
        key = directory.get(kid)
    else:
        query = "SELECT * FROM agent_directory WHERE kid=%s"
        key = c.execute(query, (kid,)).fetchone()
    sender = envelope["sender"]
    if (
        not key
        or (key["revoked_at"] and not historical)
        or any(key[k] != sender[k] for k in ("participant_id", "actor_type"))
        or key["role"] != policy.canonical_role(sender["role"])
    ):
        raise RelayError(401, "BAD_SIGNATURE", "Unknown, revoked or unbound signing key")
    return key["jwk_json"]


def requires_agent_traces(thread_kind, envelope) -> bool:
    sender = envelope["sender"]
    return sender["actor_type"] == "agent" and not (
        thread_kind == "tb_case_appearance"
        and policy.canonical_role(sender["role"]) == "tb_bridge"
        and envelope["type"] == "manifest_update"
    )


def verify_agent_traces(envelope, traces):
    match = re.fullmatch(r"tr:([0-9a-f]{32}):(.{16})", envelope["idempotency_key"])
    if not match:
        return "TRACE_HASH_MISMATCH"
    if (
        not traces
        or subject_hash([t["tool_result_sha256"] for t in traces])[:32] != match[1]
        or not any(t["tool_name"] == "grounding_gate" and t["status"] == "UNLOCKED" for t in traces)
    ):
        return "TRACE_HASH_MISMATCH"
    trigger = envelope.get("in_reply_to")
    if (
        not trigger
        or any(not t.get("in_reply_to") or str(t["in_reply_to"]) != str(trigger) for t in traces)
        or str(trigger)[:16] != match[2]
    ):
        return "TRACE_HASH_MISMATCH"
    expected_role = policy.canonical_role(envelope["sender"]["role"])
    if any(
        policy.canonical_role(t["role"]) != expected_role or t["kid"] != envelope["signature"]["kid"]
        for t in traces
    ):
        return "TRACE_HASH_MISMATCH"
    return None


def check_message(c, row, relay_jwk, cache=None):
    details = row["details"]
    if cache is not None:
        messages_by_id, directory_by_kid, traces_by_msg, thread_profiles = cache
        # PostgreSQL returns UUID keys in lowercase even when the signed wire ID is uppercase.
        m = messages_by_id.get(details["message_id"].lower())
    else:
        directory_by_kid = None
        traces_by_msg = None
        m = c.execute("SELECT * FROM thread_messages WHERE message_id=%s", (details["message_id"],)).fetchone()
    if not m or (m["thread_id"], m["audit_hash"]) != (row["thread_id"], row["hash"]):
        return "MESSAGE_BINDING_MISMATCH"
    if cache is None:
        thread = db.thread(c, row["thread_id"])
        thread_kind = thread.get("thread_kind", "actionable_finding")
        version = thread.get("contract_version", VERSION)
    else:
        thread_kind, version = thread_profiles[str(row["thread_id"])]
    envelope = m["envelope_json"]
    env_digest = subject_hash(envelope)
    if env_digest != details["message_sha256"] or m["message_sha256"] != details["message_sha256"]:
        return "MESSAGE_HASH_MISMATCH"
    _validate_cached("thread-message", envelope, (version, env_digest), _VALID_MESSAGE_DIGESTS, version)
    if envelope["message_id"] != details["message_id"] or envelope["thread_id"] != str(row["thread_id"]):
        return "MESSAGE_BINDING_MISMATCH"
    crypto.verify(envelope, signing_jwk(c, envelope, relay_jwk, historical=True, directory=directory_by_kid))
    if (
        m["visibility_scope"] != envelope["visibility"]["scope"]
        or m["visibility_roles"] != envelope["visibility"].get("roles")
        or m["sender_participant_id"] != envelope["sender"]["participant_id"]
        or m["sender_actor_type"] != envelope["sender"]["actor_type"]
        or m["sender_role"] != envelope["sender"]["role"]
        or m["unsigned_jcs_sha256"] != subject_hash(crypto.unsigned(envelope))
        or any(m[k] != envelope[k] for k in ("type", "sequence", "nonce", "idempotency_key"))
    ):
        return "MESSAGE_BINDING_MISMATCH"
    if requires_agent_traces(thread_kind, envelope):
        if traces_by_msg is not None:
            traces = traces_by_msg.get((str(row["thread_id"]), str(m["message_id"])), [])
        else:
            traces = c.execute(
                """SELECT tool_name,status,tool_result_sha256,in_reply_to,role,kid FROM agent_traces
                                  WHERE thread_id=%s AND message_id=%s ORDER BY created_at,trace_id""",
                (row["thread_id"], m["message_id"]),
            ).fetchall()
        return verify_agent_traces(envelope, traces)
    return None


def verify_chain(c, jwk, tid=None, checkpoint_length=None, checkpoint_head_hash=None):
    # All tables must be seen at the same committed point, even during live writes.
    c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    rows = c.execute("SELECT * FROM relay_audit ORDER BY seq").fetchall()
    messages_by_id = {str(r["message_id"]): r for r in c.execute("SELECT * FROM thread_messages").fetchall()}
    directory_by_kid = {r["kid"]: r for r in c.execute("SELECT * FROM agent_directory").fetchall()}
    traces_by_msg = defaultdict(list)
    for tr in c.execute(
        """SELECT thread_id,message_id,tool_name,status,tool_result_sha256,in_reply_to,role,kid
           FROM agent_traces WHERE message_id IS NOT NULL ORDER BY created_at,trace_id"""
    ).fetchall():
        traces_by_msg[(str(tr["thread_id"]), str(tr["message_id"]))].append(tr)
    thread_profiles = {
        str(t["thread_id"]): (t["thread_kind"], t["contract_version"])
        for t in c.execute("SELECT thread_id,thread_kind,contract_version FROM threads").fetchall()
    }
    cache = (messages_by_id, directory_by_kid, traces_by_msg, thread_profiles)
    result = {
        "ok": True,
        "length": len(rows),
        "head_hash": rows[-1]["hash"] if rows else None,
        "thread_id": str(tid) if tid else None,
        "first_broken_index": None,
        "reason": None,
    }

    def broken(seq, reason):
        return {**result, "ok": False, "first_broken_index": seq, "reason": reason}

    prev = GENESIS
    seen = set()
    tid_str = str(tid) if tid else None
    for seq, row in enumerate(rows, 1):
        event = row["event_json"]
        try:
            _, version = thread_profiles[str(row["thread_id"])]
            if not isinstance(event, dict):
                validate("audit-event", event, version=version)
            digest = subject_hash({k: v for k, v in event.items() if k != "hash"})
            _validate_cached("audit-event", event, (version, digest, event.get("hash")), _VALID_AUDIT_DIGESTS, version)
            if seq != row["seq"] or event["seq"] != seq:
                return broken(seq, "SEQUENCE_GAP")
            if row["prev_hash"] != prev or event["prev_hash"] != prev:
                return broken(seq, "PREV_HASH_MISMATCH")
            if (
                digest != row["hash"]
                or event["hash"] != digest
                or any(event[k] != row[k] for k in ("event_type", "details"))
                or (
                    event["thread_id"] != str(row["thread_id"])
                    or datetime.fromisoformat(event["created_at"]) != row["created_at"]
                )
            ):
                return broken(seq, "AUDIT_HASH_MISMATCH")
            if row["event_type"] in MESSAGE_EVENTS:
                reason = check_message(c, row, jwk, cache=cache)
                if reason:
                    return broken(seq, reason)
                if tid_str and str(row["thread_id"]) == tid_str:
                    seen.add(row["details"]["message_id"].lower())
        except (RelayError, ValueError, KeyError, TypeError) as exc:
            return broken(seq, exc.error["code"] if isinstance(exc, RelayError) else "INVALID_EVENT")
        prev = row["hash"]
    if tid_str:
        expected_mids = {mid for mid, m in messages_by_id.items() if str(m["thread_id"]) == tid_str}
        if expected_mids != seen:
            return broken(len(rows) + 1, "MISSING_AUDIT_EVENT")
    if checkpoint_length is not None:
        if len(rows) < checkpoint_length:
            return broken(len(rows) + 1, "CHECKPOINT_TRUNCATED")
        head = rows[checkpoint_length - 1]["hash"] if checkpoint_length else GENESIS
        if head != checkpoint_head_hash:
            return broken(checkpoint_length, "CHECKPOINT_MISMATCH")
    return result
