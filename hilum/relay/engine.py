"""One locked thread and one database transaction per command and its side effects."""

import re
import secrets
from datetime import datetime, timedelta, timezone
from functools import cached_property
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from psycopg.types.json import Jsonb

from . import audit, crypto, db, policy
from .errors import RelayError, invalid, require
from .jcs import subject_hash
from .validator import LOOP, TB_GATES, TB_THREAD_KIND, VERSION, VERSION_V120, timestamp, validate

SYSTEM = {"participant_id": "hilum-relay", "role": "relay", "actor_type": "system"}
TRANSITIONS = {(s["from"], s["event"]): s["to"] for s in LOOP["transitions"]}
ACK_GATES = ("finding_ack", "safety_net_ack", "symptom_ack")
MAX_MANIFEST_REVISION = 2**31 - 1
MAX_REPLY_DEPTH = 256
ACUTE_STAGING_TYPES = {"order_draft", "approval_request"}
TB_OFFSET = re.compile(r"-P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?")


def duration(value):
    match = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", value)
    days, hours, minutes, seconds = (int(n or 0) for n in match.groups())
    return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


def _wall_time_utc(wall, zone):
    # fold=0 selects the earlier occurrence in a fall-back overlap.
    def roundtrip(candidate):
        utc = candidate.replace(tzinfo=zone, fold=0).astimezone(timezone.utc)
        return utc, utc.astimezone(zone).replace(tzinfo=None)

    utc, roundtripped = roundtrip(wall)
    if roundtripped == wall:
        return utc

    # In a gap fold=0 round-trips forward and bounds the first valid wall instant.
    lo, hi = wall, roundtripped
    precision = timedelta(microseconds=1)
    while hi - lo > precision:
        mid = lo + (hi - lo) // 2
        if roundtrip(mid)[1] == mid:
            hi = mid
        else:
            lo = mid
    return roundtrip(hi)[0]


def compute_deadline_at(anchor_at, tzid, offset):
    try:
        zone = ZoneInfo(tzid)
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        invalid("Invalid deadline time zone")
    try:
        if not isinstance(anchor_at, str) or not timestamp(anchor_at):
            invalid("Deadline anchor must be an RFC3339 timestamp")
        anchor = datetime.fromisoformat(anchor_at.upper())
        local = anchor.astimezone(zone)
        if not anchor_at.upper().endswith("Z") and anchor.utcoffset() != local.utcoffset():
            invalid("Deadline anchor offset disagrees with its time zone")
        match = TB_OFFSET.fullmatch(offset) if isinstance(offset, str) else None
        if not match:
            invalid("Deadline offset must be a negative ISO8601 duration")
        days, hours, minutes, seconds = (int(n or 0) for n in match.groups())
        if not any((days, hours, minutes, seconds)):
            invalid("Deadline offset must be non-zero")
        base = (
            _wall_time_utc(local.replace(tzinfo=None) - timedelta(days=days), zone)
            if days else anchor.astimezone(timezone.utc)
        )
        return base - timedelta(hours=hours, minutes=minutes, seconds=seconds)
    except (ValueError, OverflowError):
        invalid("Deadline anchor or offset is out of range")


def validate_deadline_policy(policy_obj):
    validate("deadline_policy", policy_obj, version=VERSION_V120)
    return [
        compute_deadline_at(policy_obj["anchor_at"], policy_obj["tzid"], offset)
        for offset in policy_obj["offsets"]
    ]


def subject_changed():
    raise RelayError(409, "SUBJECT_CHANGED", "The open gate and versioned subject must match")


class Engine:
    def __init__(self, c, tid, signing):
        self.c = c
        self.key, self.jwk = signing
        self.tid = str(tid)

    @cached_property
    def t(self):
        # Contract, state and sequence checks observe the same locked row.
        return db.thread(self.c, self.tid, lock=True)

    @property
    def contract_version(self):
        return self.t.get("contract_version", VERSION)

    @property
    def thread_kind(self):
        return self.t.get("thread_kind", "actionable_finding")

    @property
    def clock(self):
        return self.c.execute(
            "SELECT now()+make_interval(secs=>%s) AS effective_time", (self.t["clock_offset_seconds"],)
        ).fetchone()["effective_time"]

    @property
    def mode(self):
        return "prod" if db.profile() == "prod" else "demo"

    def set_state(self, state):
        self.t["state"] = state
        self.c.execute("UPDATE threads SET state=%s,updated_at=now() WHERE thread_id=%s", (state, self.tid))

    def transition(self, event):
        new = TRANSITIONS.get((self.t["state"], event))
        if new:
            self.set_state(new)
        return new

    def log(self, kind, **details):
        return audit.append(self.c, self.tid, kind, details, version=self.contract_version)

    def next_sequence(self, pid, audience):
        result = self.c.execute(
            """SELECT last_sequence FROM message_sequences
                                   WHERE thread_id=%s AND participant_id=%s AND audience=%s""",
            (self.tid, pid, audience),
        ).fetchone()
        return result["last_sequence"] + 1 if result else 1

    def envelope(self, sender, kind, body, visibility, authn=None, **fields):
        created = db.iso(db.now())
        obj = {
            "message_id": str(uuid4()),
            "thread_id": self.tid,
            "type": kind,
            "sender": sender,
            "visibility": visibility,
            "created_at": created,
            "nonce": secrets.token_urlsafe(16),
            "idempotency_key": str(uuid4()),
            "sequence": self.next_sequence(sender["participant_id"], policy.audience(visibility)),
            "authn": authn
            or {
                "issuer": "hilum-relay",
                "method": "dev_jwt",
                "auth_time": created,
                "subject_sha256": subject_hash(sender),
            },
            "body": body,
            **fields,
            "contract_version": self.contract_version,
        }
        return crypto.sign(obj, self.key, self.jwk["kid"])

    def emit(self, kind, body, scope="clinical_only", roles=None, **fields):
        visibility = {"scope": scope}
        if roles:
            visibility["roles"] = roles
        obj = self.envelope(SYSTEM, kind, body, visibility, **fields)
        validate("thread-message", obj, version=self.contract_version)
        self.authorize(obj)
        self.store(obj, "message_emitted")
        return obj["message_id"]

    def authorize(self, obj):
        sender = obj["sender"]
        role = policy.canonical_role(sender["role"])
        definition = db.role_definition(self.c, role, version=self.contract_version)
        return policy.authorize(obj, definition, version=self.contract_version, thread_kind=self.thread_kind)

    def prior(self, pid, idem):
        return self.c.execute(
            """SELECT * FROM thread_messages WHERE thread_id=%s AND
                                 sender_participant_id=%s AND idempotency_key=%s""",
            (self.tid, pid, idem),
        ).fetchone()

    def store(self, obj, event):
        sender = obj["sender"]
        vis = obj["visibility"]
        audience = policy.audience(vis)
        pid, mid = sender["participant_id"], obj["message_id"]
        digest = subject_hash(obj)
        prepared = audit.prepare(
            self.c,
            self.tid,
            event,
            {
                "message_id": mid,
                "message_sha256": digest,
                "actor_type": sender["actor_type"],
                "actor_role": sender["role"],
                "idempotency_key": obj["idempotency_key"],
            },
            version=self.contract_version,
        )
        stamp = prepared["hash"]
        number = self.c.execute(
            """SELECT coalesce(max(thread_relay_seq),0)+1 AS n FROM thread_messages
                                   WHERE thread_id=%s""",
            (self.tid,),
        ).fetchone()["n"]
        self.c.execute(
            """INSERT INTO thread_messages(thread_id,thread_relay_seq,message_id,type,
          sender_participant_id,sender_actor_type,sender_role,visibility_scope,visibility_roles,audience,sequence,
          nonce,idempotency_key,in_reply_to,unsigned_jcs_sha256,message_sha256,envelope_json,audit_hash)
          VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                self.tid,
                number,
                mid,
                obj["type"],
                pid,
                sender["actor_type"],
                sender["role"],
                vis["scope"],
                Jsonb(vis["roles"]) if "roles" in vis else None,
                audience,
                obj["sequence"],
                obj["nonce"],
                obj["idempotency_key"],
                obj.get("in_reply_to"),
                subject_hash(crypto.unsigned(obj)),
                digest,
                Jsonb(obj),
                stamp,
            ),
        )
        audit.insert(self.c, prepared)
        self.c.execute(
            """INSERT INTO message_sequences VALUES (%s,%s,%s,%s) ON CONFLICT
                           (thread_id,participant_id,audience) DO UPDATE SET last_sequence=excluded.last_sequence""",
            (self.tid, pid, audience, obj["sequence"]),
        )
        self.c.execute("INSERT INTO message_nonces VALUES (%s,%s)", (self.tid, obj["nonce"]))
        return {"thread_id": self.tid, "message_id": mid, "relay_seq": number, "audit_hash": stamp, "duplicate": False}

    def check_agent_traces(self, obj):
        if not audit.requires_agent_traces(self.thread_kind, obj):
            return
        isolation = self.c.execute("SELECT current_setting('transaction_isolation') AS iso").fetchone()["iso"]
        if isolation != "read committed":
            raise RelayError(
                422,
                "TRACE_HASH_MISMATCH",
                "Agent trace verification requires read committed isolation",
            )
        # Match the UUID text used by the trace trigger, including for uppercase wire IDs.
        self.c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(obj["message_id"]).lower(),))
        traces = self.c.execute(
            """SELECT tool_name,status,tool_result_sha256,in_reply_to,role,kid,manifest_revision FROM agent_traces
               WHERE thread_id=%s AND message_id=%s ORDER BY created_at,trace_id""",
            (self.tid, obj["message_id"]),
        ).fetchall()
        if audit.verify_agent_traces(obj, traces):
            raise RelayError(
                422,
                "TRACE_HASH_MISMATCH",
                "Agent trace binding or grounding gate verification failed",
            )
        if self.thread_kind == TB_THREAD_KIND:
            for tr in traces:
                if tr["tool_name"] == "grounding_gate" and tr["manifest_revision"] is not None:
                    if tr["manifest_revision"] != self.t["manifest_revision"]:
                        subject_changed()

    def check_agent_hops(self, obj):
        sender = obj["sender"]
        if sender["actor_type"] != "agent":
            return
        is_tb = self.thread_kind == TB_THREAD_KIND
        kind = obj["type"]
        if is_tb and kind == "manifest_update" and policy.canonical_role(sender["role"]) == "tb_bridge":
            if "hop_count" in obj and obj["hop_count"] != 0:
                raise RelayError(403, "NOT_PERMITTED", "Spoofed or exceeded hop_count")
            return

        parent = obj.get("in_reply_to")
        seen = {obj["message_id"].lower()}
        agent_ancestors = 0
        consecutive = True
        while parent is not None:
            parent = str(parent).lower()
            if parent in seen or len(seen) > MAX_REPLY_DEPTH:
                raise RelayError(403, "NOT_PERMITTED", "Invalid reply ancestry")
            seen.add(parent)
            row = self.c.execute(
                """SELECT sender_actor_type,type,in_reply_to FROM thread_messages
                   WHERE thread_id=%s AND message_id=%s""",
                (self.tid, parent),
            ).fetchone()
            if row is None:
                if is_tb:
                    raise RelayError(403, "NOT_PERMITTED", "Invalid reply ancestry")
                # Acute producers may reference a synthetic trigger outside the message log.
                break
            consecutive = consecutive and row["sender_actor_type"] == "agent"
            if consecutive:
                agent_ancestors += 1
            parent = row["in_reply_to"]

        computed_hops = agent_ancestors + 1
        if is_tb:
            limit = 1
        else:
            terminal = kind == "status" and obj["body"]["code"] == "agent_degraded"
            limit = 7 if terminal else 6
        if computed_hops > limit:
            raise RelayError(403, "NOT_PERMITTED", "Autonomous hop limit exceeded")
        if is_tb and "hop_count" in obj and (obj["hop_count"] != computed_hops or obj["hop_count"] > 1):
            raise RelayError(403, "NOT_PERMITTED", "Spoofed or exceeded hop_count")

    def submit(self, obj):
        version = self.contract_version
        if not isinstance(obj, dict) or obj.get("contract_version") != version:
            raise RelayError(422, "SCHEMA_INVALID", "Envelope contract version differs from the stored thread")
        validate("thread-message", obj, version=version)
        if obj["thread_id"] != self.tid:
            raise RelayError(422, "THREAD_MISMATCH", "Envelope belongs to a different thread")
        crypto.verify(obj, audit.signing_jwk(self.c, obj, self.jwk))
        if abs((db.now() - datetime.fromisoformat(obj["created_at"].upper())).total_seconds()) > 300:
            raise RelayError(401, "CLOCK_SKEW", "Message time outside allowable skew")
        sender = obj["sender"]
        actor = self.authorize(obj)
        require(actor != "relay", "System messages are generated by relay events")
        require(
            policy.member(self.t, sender)
            or (actor == "clinical_agent" and policy.role_member(self.t, {**sender, "side": "clinical"})),
            "Sender is outside this thread",
        )
        if actor.startswith("patient"):
            policy.consent_check(self.c, sender["participant_id"], self.tid)
        kid = obj["signature"]["kid"]
        if kid != self.jwk["kid"]:
            # Revocation and submission both take the thread lock before the
            # directory lock. Recheck after any wait on the thread.
            registered = self.c.execute(
                """SELECT agent_card_json FROM agent_directory
                    WHERE kid=%s AND revoked_at IS NULL FOR SHARE""",
                (kid,),
            ).fetchone()
            if not registered:
                raise RelayError(401, "BAD_SIGNATURE", "Signing key revoked")
            if obj["type"] == "status" and obj["body"]["code"] == "acknowledged":
                card = registered["agent_card_json"]
                require(
                    all(card.get(k) == obj["body"].get(k) for k in ("actor_display", "actor_credential")),
                    "Clinician identity must match the registered key holder",
                )
        bound_kid = kid if kid != self.jwk["kid"] else None
        require(
            policy.board_access(self.c, self.t, sender, kid=bound_kid, lock=True),
            "Active board assignment required",
        )
        prior = self.prior(sender["participant_id"], obj["idempotency_key"])
        if prior:
            if prior["unsigned_jcs_sha256"] == subject_hash(crypto.unsigned(obj)):
                return {**prior["receipt_json"], "duplicate": True}
            raise RelayError(409, "IDEMPOTENCY_CONFLICT", "Key already bound to another message")
        expected = self.next_sequence(sender["participant_id"], policy.audience(obj["visibility"]))
        if obj["sequence"] != expected:
            reason = "sequence_gap" if obj["sequence"] > expected else "sequence_replay"
            raise RelayError(409, "REPLAY", "Unexpected sequence", reason=reason, expected_sequence=expected)
        if self.c.execute(
            "SELECT 1 FROM message_nonces WHERE thread_id=%s AND nonce=%s", (self.tid, obj["nonce"])
        ).fetchone():
            raise RelayError(409, "REPLAY", "Nonce already used", reason="nonce_reused")
        if self.t["state"] == "CLOSED":
            raise RelayError(409, "THREAD_CLOSED", "Thread is closed")
        if (
            self.thread_kind == TB_THREAD_KIND
            and self.t.get("withdrawn_at") is not None
            and obj["type"] != "manifest_update"
        ):
            subject_changed()
        self.check_agent_hops(obj)
        if obj["type"] == "approval":
            self.approve(obj["body"])
        if obj["type"] == "patient_instruction":
            self.check_instruction(obj["body"])
        self.check_agent_traces(obj)
        if obj["type"] == "approval_request":
            self.validate_subject_gate(
                obj["body"]["gate_type"], obj["body"]["target_id"], obj["body"]["subject_hash"]
            )
        elif obj["type"] == "manifest_update":
            self.validate_manifest_update(obj["body"])
        receipt = self.store(obj, "message_accepted")
        self.apply(obj, actor)
        receipt["thread_state"] = self.t["state"]
        if obj["type"] == "status" and obj["body"]["code"] == "acknowledged":
            receipt["ack_id"] = obj["message_id"]
        self.c.execute(
            "UPDATE thread_messages SET receipt_json=%s WHERE message_id=%s",
            (Jsonb(receipt), obj["message_id"]),
        )
        self.c.execute("UPDATE threads SET updated_at=now() WHERE thread_id=%s", (self.tid,))
        return receipt

    def schedule(self, gate, kind, interval, level=0, start=None):
        timer = str(uuid4())
        self.c.execute(
            """INSERT INTO escalation_timers(timer_id,thread_id,gate_id,category,timer_kind,level,
                          due_at,status) VALUES (%s,%s,%s,%s,%s,%s,%s,'ACTIVE')""",
            (
                timer,
                self.tid,
                gate["gate_id"],
                gate["category"],
                kind,
                level,
                (start or self.clock) + duration(interval),
            ),
        )
        self.log("timer_scheduled", note=f"{timer} {kind}")

    def open_gate(self, kind, target, digest=None):
        gate = self.c.execute(
            """INSERT INTO open_gates(gate_id,thread_id,gate_type,target_id,category,
                               subject_hash,manifest_revision,status)
               VALUES (%s,%s,%s,%s,%s,%s,%s,'OPEN') RETURNING *""",
            (str(uuid4()), self.tid, kind, target, self.t.get("category"), digest, self.t.get("manifest_revision")),
        ).fetchone()
        self.log("gate_opened", note=f"{kind} {gate['gate_id']}")
        if kind in ACK_GATES and self.thread_kind != TB_THREAD_KIND:
            timers = LOOP["categories"][str(gate["category"])][self.mode]
            self.schedule(gate, "ack", timers["ack"])
            if timers["reminder"]:
                self.schedule(gate, "reminder", timers["reminder"])
        return gate

    def stop_timers(self, gate=None, lower=False, *, timer_kind=None):
        sql = """UPDATE escalation_timers SET status='SUPERSEDED' WHERE thread_id=%s AND status='ACTIVE'"""
        args = [self.tid]
        if lower:
            sql += " AND category>1"
        if gate:
            sql += " AND gate_id=%s"
            args.append(gate)
        if timer_kind:
            sql += " AND timer_kind=%s"
            args.append(timer_kind)
        for row in self.c.execute(sql + " RETURNING timer_id", args).fetchall():
            self.log("timer_superseded", note=row["timer_id"])

    def schedule_tb_deadlines(self, policy_obj, *, now_utc=None):
        require(self.thread_kind == TB_THREAD_KIND, "Meeting deadlines require a tumor board thread")
        deadlines = validate_deadline_policy(policy_obj)
        effective_now = self.clock if now_utc is None else now_utc
        self.stop_timers(timer_kind="tb_deadline")
        for due_at in deadlines:
            if due_at <= effective_now:
                continue
            timer = str(uuid4())
            self.c.execute(
                """INSERT INTO escalation_timers(timer_id,thread_id,category,timer_kind,level,due_at,status)
                   VALUES (%s,%s,NULL,'tb_deadline',0,%s,'ACTIVE')""",
                (timer, self.tid, due_at),
            )
            self.log("timer_scheduled", note=f"{timer} tb_deadline")

    def escalate_patient(self, mid):
        if self.c.execute(
            "SELECT 1 FROM open_gates WHERE thread_id=%s AND gate_type='safety_net_ack' AND status='OPEN'",
            (self.tid,),
        ).fetchone():
            return
        item = policy.ITEMS["sn.emergency_now"]
        safety = self.emit(
            "safety_net",
            {
                "item_id": "sn.emergency_now",
                "title": item["title"],
                "instruction": item["instruction"],
                "escalated_to_category": 1,
                "superseded_category": self.t["category"],
                "discloses_result": False,
                "trigger_message_id": mid,
            },
            "all_participants",
            in_reply_to=mid,
        )
        self.stop_timers(lower=True)
        self.c.execute(
            """UPDATE open_gates SET status='SUPERSEDED',updated_at=now() WHERE thread_id=%s
                          AND category>1 AND status='OPEN' AND gate_type IN ('finding_ack','symptom_ack')""",
            (self.tid,),
        )
        self.c.execute(
            """UPDATE threads SET category=1,cat1_gate_open=true,circuit_breaker_open=true,escalation_level=0,
                          cat1_ack_id=NULL WHERE thread_id=%s""",
            (self.tid,),
        )
        self.t.update(category=1, cat1_gate_open=True)
        # A new receipt obligation has its own lifecycle, even following a Cat 2 receipt.
        self.set_state("CREATED")
        self.open_gate("safety_net_ack", safety)

    def resolve_ack_gate(self, body, in_reply_to=None):
        args = [self.tid, list(ACK_GATES)]
        sql = """SELECT * FROM open_gates WHERE thread_id=%s AND status='OPEN' AND gate_type=ANY(%s)"""
        target = body.get("target_message_id") or in_reply_to
        if target:
            sql += " AND target_id=%s"
            args.append(target)
        gates = self.c.execute(sql + " ORDER BY category,created_at,gate_id", args).fetchall()
        if not target and self.t["cat1_gate_open"]:
            safety_gates = [g for g in gates if g["gate_type"] == "safety_net_ack"]
            if safety_gates:
                gates = safety_gates
        if len(gates) != 1:
            raise RelayError(409, "GATE_MISMATCH", "Identify one open receipt obligation")
        return gates[0]

    def acknowledge(self, obj):
        body = obj["body"]
        gate = self.resolve_ack_gate(body, obj.get("in_reply_to"))
        mid = obj["message_id"]
        self.c.execute(
            """UPDATE open_gates SET status='ACKNOWLEDGED',ack_message_id=%s,ack_actor_display=%s,
                          ack_actor_credential=%s,ack_actor_role=%s,ack_participant_id=%s,ack_at=now(),updated_at=now()
                          WHERE gate_id=%s""",
            (
                mid,
                body["actor_display"],
                body["actor_credential"],
                policy.canonical_role(obj["sender"]["role"]),
                obj["sender"]["participant_id"],
                gate["gate_id"],
            ),
        )
        self.stop_timers(gate["gate_id"])
        self.log("gate_resolved", message_id=mid, note=gate["gate_id"])
        if gate["category"] == 2:
            self.c.execute("UPDATE threads SET cat2_ack_id=%s WHERE thread_id=%s", (mid, self.tid))
        elif gate["category"] == 1:
            still_open_cat1 = self.c.execute(
                """SELECT 1 FROM open_gates WHERE thread_id=%s AND status='OPEN'
                   AND category=1 AND gate_type=ANY(%s)""",
                (self.tid, list(ACK_GATES)),
            ).fetchone()
            if gate["gate_type"] == "safety_net_ack" or not still_open_cat1:
                self.c.execute(
                    "UPDATE threads SET cat1_gate_open=%s,cat1_ack_id=%s WHERE thread_id=%s",
                    (bool(still_open_cat1), mid, self.tid),
                )
                self.t.update(cat1_gate_open=bool(still_open_cat1), cat1_ack_id=mid)
            elif not self.t["cat1_gate_open"]:
                self.c.execute("UPDATE threads SET cat1_ack_id=%s WHERE thread_id=%s", (mid, self.tid))
                self.t["cat1_ack_id"] = mid
        if not self.c.execute(
            """SELECT 1 FROM open_gates WHERE thread_id=%s AND status='OPEN'
                                 AND gate_type=ANY(%s)""",
            (self.tid, list(ACK_GATES)),
        ).fetchone():
            self.transition("human_ack")
            if gate["category"] == 3:
                self.schedule(gate, "action", LOOP["categories"]["3"][self.mode]["action"])

    def draft(self, target):
        # A gate can name a draft by logical key, resource ID, versioned ref or
        # message ID. Always bind it to the latest revision of that logical order.
        return self.c.execute(
            """WITH identified AS (
            SELECT envelope_json->'body'->>'order_key' AS order_key FROM thread_messages
            WHERE thread_id=%s AND type='order_draft' AND (
                message_id::text=%s OR envelope_json->'body'->>'order_key'=%s OR
                envelope_json->'body'->>'fhir_draft_ref'=%s OR
                split_part(envelope_json->'body'->>'fhir_draft_ref','/',2)=%s)
            ORDER BY thread_relay_seq DESC LIMIT 1)
            SELECT envelope_json->'body' AS body FROM thread_messages JOIN identified
              ON envelope_json->'body'->>'order_key'=identified.order_key
            WHERE thread_id=%s AND type='order_draft' ORDER BY thread_relay_seq DESC LIMIT 1""",
            (self.tid, target, target, target, target, self.tid),
        ).fetchone()

    def tb_subject_hash(self):
        if self.thread_kind != TB_THREAD_KIND:
            subject_changed()
        subject = self.t["subject_json"]
        return subject_hash({
            "board_ref_hash": subject["board_ref_hash"],
            "appearance_ref_hash": subject["appearance_ref_hash"],
            "manifest_revision": self.t["manifest_revision"],
        })

    def validate_subject_gate(self, kind, target, digest):
        if kind in TB_GATES and (self.t.get("withdrawn_at") is not None or digest != self.tb_subject_hash()):
            subject_changed()
        if kind == "order_draft":
            draft = self.draft(target)
            if not draft or subject_hash(draft["body"]) != digest:
                subject_changed()

    def subject_gate(self, kind, target, digest):
        self.validate_subject_gate(kind, target, digest)
        prior = self.c.execute(
            """SELECT * FROM open_gates WHERE thread_id=%s AND gate_type=%s
                                  AND target_id=%s AND status IN ('OPEN','APPROVED')""",
            (self.tid, kind, target),
        ).fetchall()
        if any(
            g["status"] == "OPEN" and g["subject_hash"] == digest
            and (kind not in TB_GATES or g["manifest_revision"] == self.t["manifest_revision"])
            for g in prior
        ):
            return
        self.c.execute(
            """UPDATE open_gates SET status='SUPERSEDED',updated_at=now() WHERE thread_id=%s
                          AND gate_type=%s AND target_id=%s AND status IN ('OPEN','APPROVED')""",
            (self.tid, kind, target),
        )
        self.open_gate(kind, target, digest)

    def verify_disclosure_subject(self, body):
        target_id = body["target_id"]
        if not isinstance(target_id, str) or not target_id.startswith("disclosure:"):
            subject_changed()
        study_uid = target_id.removeprefix("disclosure:")
        if not study_uid:
            subject_changed()
        req = self.c.execute(
            """SELECT a.seq,a.prev_hash,a.hash,a.event_type,a.thread_id,a.created_at,a.details,a.event_json,
                      m.sender_participant_id,m.sender_role,m.envelope_json
               FROM thread_messages m
               LEFT JOIN relay_audit a
                 ON a.hash=m.audit_hash AND a.thread_id=m.thread_id AND a.event_type='message_accepted'
               WHERE m.thread_id=%s
                 AND m.type='approval_request'
                 AND m.envelope_json->'body'->>'gate_type'='disclosure'
                 AND m.envelope_json->'body'->>'target_id'=%s
                 AND m.envelope_json->'body'->>'subject_hash'=%s
                 AND jsonb_typeof(m.envelope_json->'body'->'summary')='string'
                 AND length(m.envelope_json->'body'->>'summary')>0
               ORDER BY m.thread_relay_seq DESC LIMIT 1""",
            (self.tid, target_id, body["subject_hash"]),
        ).fetchone()
        if not req or req["hash"] is None:
            subject_changed()
        summary = req["envelope_json"]["body"]["summary"]
        finding_rows = self.c.execute(
            """SELECT a.seq,a.prev_hash,a.hash,a.event_type,a.thread_id,a.created_at,a.details,a.event_json,
                      m.envelope_json,m.envelope_json->'body'->>'study_instance_uid' AS uid
               FROM thread_messages m
               LEFT JOIN relay_audit a
                 ON a.hash=m.audit_hash AND a.thread_id=m.thread_id AND a.event_type='message_accepted'
               WHERE m.thread_id=%s AND m.type='finding'
                 AND envelope_json->'body' ? 'study_instance_uid'""",
            (self.tid,),
        ).fetchall()
        finding_rows = [row for row in finding_rows if isinstance(row["uid"], str) and row["uid"]]
        if not finding_rows or any(row["uid"] != study_uid for row in finding_rows):
            subject_changed()
        candidates = self.c.execute(
            """SELECT a.seq,a.prev_hash,a.hash,a.event_type,a.thread_id,a.created_at,a.details,a.event_json,
                      m.envelope_json
               FROM thread_messages m
               LEFT JOIN relay_audit a
                 ON a.hash=m.audit_hash AND a.thread_id=m.thread_id AND a.event_type='message_accepted'
               WHERE m.thread_id=%s
                 AND m.type='question'
                 AND m.sender_role='radiologist'
                 AND m.sender_participant_id=%s
                 AND jsonb_typeof(m.envelope_json->'body'->'text')='string'
                 AND m.envelope_json->'body'->>'text'=%s
               ORDER BY m.thread_relay_seq DESC""",
            (self.tid, req["sender_participant_id"], summary),
        ).fetchall()
        companions = []
        for row in candidates:
            q_body = row["envelope_json"]["body"]
            source_refs = [
                ref
                for item in (q_body.get("context_items") or [])
                if isinstance(item, dict)
                for ref in (item.get("fhir_refs") or [])
                if isinstance(ref, str)
            ]
            if source_refs:
                companions.append((row, source_refs))
        if not companions:
            subject_changed()
        if len({tuple(refs) for _, refs in companions}) != 1:
            subject_changed()
        source_refs = companions[0][1]
        expected = subject_hash(
            {
                "version": 1,
                "study_instance_uid": study_uid,
                "text": summary,
                "source_refs": source_refs,
            }
        )
        if expected != body["subject_hash"]:
            subject_changed()
        for evidence in (req, *finding_rows, *(row for row, _ in companions)):
            if evidence["hash"] is None:
                subject_changed()
            try:
                if audit.check_message(self.c, evidence, self.jwk):
                    subject_changed()
            except (RelayError, ValueError, KeyError, TypeError):
                subject_changed()

    def approve(self, body):
        tb_gate = body["gate_type"] in TB_GATES
        if tb_gate and (self.t.get("withdrawn_at") is not None or body["subject_hash"] != self.tb_subject_hash()):
            subject_changed()
        if body["gate_type"] == "order_draft" and body["decision"] == "approved":
            open_cat1 = self.c.execute(
                """SELECT 1 FROM open_gates WHERE thread_id=%s AND status='OPEN'
                   AND category=1 AND gate_type=ANY(%s)""",
                (self.tid, list(ACK_GATES)),
            ).fetchone()
            require(
                not self.t["cat1_gate_open"] and not open_cat1,
                "Acknowledge Category 1 gate before approving orders",
            )
        allowed = (
            ("OPEN", "APPROVED")
            if body["gate_type"] == "order_draft" and body["decision"] == "approved"
            else ("OPEN",)
        )
        gate = self.c.execute(
            """SELECT * FROM open_gates WHERE thread_id=%s AND gate_type=%s
                                 AND target_id=%s AND status=ANY(%s) AND subject_hash=%s""",
            (self.tid, body["gate_type"], body["target_id"], list(allowed), body["subject_hash"]),
        ).fetchone()
        if not gate or (tb_gate and gate["manifest_revision"] != self.t["manifest_revision"]):
            subject_changed()
        if body["gate_type"] == "order_draft":
            draft = self.draft(body["target_id"])
            if not draft or not re.search(r"/_history/[^/]+$", draft["body"].get("fhir_draft_ref", "")):
                subject_changed()
            if subject_hash(draft["body"]) != body["subject_hash"] or (
                "fhir_version_ref" in body and body["fhir_version_ref"] != draft["body"].get("fhir_draft_ref")
            ):
                subject_changed()
        elif body["gate_type"] == "disclosure" and body["decision"] == "approved":
            self.verify_disclosure_subject(body)
        if gate["status"] == "OPEN":
            self.c.execute(
                "UPDATE open_gates SET status=%s,updated_at=now() WHERE gate_id=%s",
                (body["decision"].upper(), gate["gate_id"]),
            )
            self.log("gate_resolved", note=gate["gate_id"])

    def check_instruction(self, body):
        open_cat1 = self.c.execute(
            """SELECT 1 FROM open_gates WHERE thread_id=%s AND status='OPEN'
               AND category=1 AND gate_type=ANY(%s)""",
            (self.tid, list(ACK_GATES)),
        ).fetchone()
        require(
            not self.t["cat1_gate_open"] and not open_cat1,
            "Acknowledge Category 1 gate before sending patient instructions",
        )
        digest = subject_hash({k: v for k, v in body.items() if k != "subject_hash"})
        if body["subject_hash"] != digest:
            subject_changed()
        require(
            self.c.execute(
                """SELECT 1 FROM open_gates WHERE thread_id=%s AND gate_type='patient_instruction'
                                  AND status='APPROVED' AND subject_hash=%s""",
                (self.tid, digest),
            ).fetchone(),
            "Rendered instruction requires separate human approval",
        )

    def awaiting_scheduling_readiness(self):
        has_nav = any(
            p.get("actor_type") == "agent" and policy.canonical_role(p.get("role", "")) == "care_navigator"
            for p in self.t["participants_json"]
        )
        if not has_nav:
            return False
        return not self.c.execute(
            """SELECT 1 FROM thread_messages
               WHERE thread_id=%s AND type='proposal'
                 AND sender_actor_type='agent' AND sender_role='care_navigator'
                 AND envelope_json->'body'->>'proposal_type'='scheduling_readiness'
               LIMIT 1""",
            (self.tid,),
        ).fetchone()

    def cancel_pending_snooze(self, mid):
        has_table = self.c.execute("SELECT to_regclass('demo_milestones') IS NOT NULL AS ok").fetchone()["ok"]
        if not has_table:
            return 0
        cancelled = self.c.execute(
            """UPDATE demo_milestones
               SET cancelled_at=now(), cancelled_by_message_id=%s
               WHERE thread_id=%s AND milestone_key='+5m_snooze' AND cancelled_at IS NULL
               RETURNING id""",
            (mid, self.tid),
        ).fetchall()
        if cancelled:
            self.log("timer_superseded", message_id=mid, note="demo_snooze_cancelled:+5m_snooze")
        return len(cancelled)

    def validate_manifest_update(self, body):
        require(self.thread_kind == TB_THREAD_KIND, "Manifest updates require a tumor board thread")
        subject = self.t["subject_json"]
        if any(body[key] != subject[key] for key in ("board_ref_hash", "appearance_ref_hash")):
            raise RelayError(422, "SUBJECT_MISMATCH", "Manifest update does not match the stored appearance")
        revision = body["manifest_revision"]
        if revision <= self.t["manifest_revision"]:
            subject_changed()
        if revision > MAX_MANIFEST_REVISION:
            invalid("Manifest revision exceeds the supported database range")
        if body["action"] == "reorder_unpresented" and self.t.get("withdrawn_at") is not None:
            subject_changed()
        if body.get("deadline_policy") is not None:
            validate_deadline_policy(body["deadline_policy"])

    def update_manifest(self, body):
        self.validate_manifest_update(body)
        revision = body["manifest_revision"]
        deadline = body.get("deadline_policy")
        withdrawing = body["action"] == "withdraw"
        was_withdrawn = self.t.get("withdrawn_at") is not None
        updated = self.c.execute(
            """UPDATE threads SET manifest_revision=%s,
                   deadline_policy_json=coalesce(%s,deadline_policy_json),
                   withdrawn_at=CASE WHEN %s THEN now() ELSE NULL END,
                   updated_at=now()
               WHERE thread_id=%s
               RETURNING manifest_revision,deadline_policy_json,withdrawn_at,updated_at""",
            (int(revision), Jsonb(deadline) if deadline is not None else None, withdrawing, self.tid),
        ).fetchone()
        self.t.update(updated)
        gates = self.c.execute(
            """UPDATE open_gates SET status='SUPERSEDED',updated_at=now()
               WHERE thread_id=%s AND status='OPEN' AND gate_type=ANY(%s) RETURNING gate_id""",
            (self.tid, list(TB_GATES)),
        ).fetchall()
        for gate in gates:
            self.log("gate_resolved", note=gate["gate_id"])
        if withdrawing:
            self.stop_timers(timer_kind="tb_deadline")
        elif deadline is not None:
            self.schedule_tb_deadlines(deadline)
        elif was_withdrawn and updated["deadline_policy_json"] is not None:
            self.schedule_tb_deadlines(updated["deadline_policy_json"])

    def apply(self, obj, actor):
        kind, body, mid = obj["type"], obj["body"], obj["message_id"]
        sender_role = policy.canonical_role(obj["sender"]["role"])
        patient_text = (
            " ".join(body[k] for k in ("text", "note", "reason", "summary") if isinstance(body.get(k), str))
            if actor == "patient_human"
            else ""
        )
        matches = policy.screen(patient_text) if patient_text else []
        if kind == "manifest_update":
            self.update_manifest(body)
        elif kind == "finding":
            require(body["category"] == self.t["category"] and body["accession"] == self.t["accession"])
            initial = self.c.execute(
                """UPDATE open_gates SET target_id=%s WHERE thread_id=%s AND
               gate_type='finding_ack' AND status='OPEN' AND target_id=%s RETURNING gate_id""",
                (mid, self.tid, self.tid),
            ).fetchone()
            if not initial:
                self.open_gate("finding_ack", mid)
                if body["category"] == 1:
                    self.c.execute(
                        "UPDATE threads SET cat1_gate_open=true,cat1_ack_id=NULL WHERE thread_id=%s",
                        (self.tid,),
                    )
                    self.t.update(cat1_gate_open=True, cat1_ack_id=None)
                    self.set_state("CREATED")
            self.transition("delivery_confirmed")
        elif kind == "answer" and actor == "patient_human" and policy.red_flag(body):
            self.escalate_patient(mid)
        elif kind == "answer" and actor == "clinical_human" and sender_role in policy.ACK_ROLES:
            self.cancel_pending_snooze(mid)
        elif kind == "symptom_report" or matches:
            self.open_gate("symptom_ack", mid)
            if self.t["category"] == 1:
                self.c.execute(
                    "UPDATE threads SET cat1_gate_open=true,cat1_ack_id=NULL WHERE thread_id=%s",
                    (self.tid,),
                )
                self.t.update(cat1_gate_open=True, cat1_ack_id=None)
            if self.t["state"] in {"ACKNOWLEDGED", "ACTIONED"}:
                self.set_state("CREATED")
            if matches:
                self.c.execute("UPDATE threads SET circuit_breaker_open=true WHERE thread_id=%s", (self.tid,))
                self.emit(
                    "question",
                    policy.question_body("pe.symptom_confirm"),
                    "all_participants",
                    in_reply_to=mid,
                )
        elif kind == "order_draft":
            self.subject_gate(kind, body["order_key"], subject_hash(body))
        elif kind == "approval_request":
            self.subject_gate(body["gate_type"], body["target_id"], body["subject_hash"])
        elif kind == "proposal":
            if body.get("proposal_type") == "referrer_response" and sender_role in policy.ACK_ROLES:
                self.cancel_pending_snooze(mid)
            elif (
                body.get("proposal_type") == "scheduling_readiness"
                and actor == "clinical_agent"
                and sender_role == "care_navigator"
                and self.t["category"] == 3
                and self.t["state"] == "ACTIONED"
            ):
                self.transition("policy_closes_on_action")
                self.stop_timers()
        elif kind == "status":
            if body["code"] == "acknowledged":
                self.acknowledge(obj)
                self.cancel_pending_snooze(mid)
            elif body["code"] == "delivery_failed":
                self.transition("delivery_failed")
            elif body["code"] in {"order_signed", "appointment_booked"} and self.t["category"] == 3:
                if self.t["state"] == "ACTIONED" or self.transition("followup_observed"):
                    self.stop_timers()
                    if body["code"] == "appointment_booked" or not self.awaiting_scheduling_readiness():
                        self.transition("policy_closes_on_action")
        elif kind == "close":
            open_cat1 = self.c.execute(
                """SELECT 1 FROM open_gates WHERE thread_id=%s AND status='OPEN'
                   AND category=1 AND gate_type=ANY(%s)""",
                (self.tid, list(ACK_GATES)),
            ).fetchone()
            require(
                not self.t["cat1_gate_open"] and not open_cat1,
                "Acknowledge open Category 1 gate before closing thread",
            )
            reason = body["reason"]
            if reason == "policy_closes_on_ack":
                require(self.t["category"] in {1, 2})
            if reason == "followup_observed":
                require(self.t["state"] == "ACTIONED", "A completed follow-up is required")
                reason = "policy_closes_on_action"
            require(self.transition(reason), "Closure criterion is unsatisfied")
            self.stop_timers()

    def process_due_timers(self):
        fired = []
        # Recurring exhausted notifications coalesce missed intervals; escalation
        # steps stay anchored to their original deadlines on large clock jumps.
        while True:
            timer = self.c.execute(
                """SELECT * FROM escalation_timers WHERE thread_id=%s AND status='ACTIVE'
                AND due_at <= now()+make_interval(secs => %s) ORDER BY due_at,timer_id LIMIT 1 FOR UPDATE""",
                (self.tid, self.t["clock_offset_seconds"]),
            ).fetchone()
            if not timer:
                break
            kind = timer["timer_kind"]
            if kind == "tb_deadline":
                if self.thread_kind != TB_THREAD_KIND:
                    raise RelayError(409, "TIMER_PROFILE_MISMATCH", "Meeting deadline on a non-board thread")
            elif (
                self.thread_kind == TB_THREAD_KIND
                or timer["category"] is None
                or str(timer["category"]) not in LOOP["categories"]
            ):
                raise RelayError(409, "TIMER_PROFILE_MISMATCH", "Acute timer lacks a valid finding category")
            self.c.execute(
                "UPDATE escalation_timers SET status='FIRED',fired_at=%s WHERE timer_id=%s",
                (self.clock, timer["timer_id"]),
            )
            self.log("timer_fired", note=timer["timer_id"])
            fired.append(timer["timer_id"])
            if kind == "tb_deadline":
                self.emit("status", {"code": "reminder", "note": "tb_deadline"})
                continue
            self.emit("status", {"code": "timer_fired", "note": kind})
            settings = LOOP["categories"][str(timer["category"])][self.mode]
            if kind == "reminder":
                self.emit("status", {"code": "reminder"})
            elif kind == "repeat":
                self.emit("status", {"code": "reminder"}, roles=LOOP["cat1_exhausted"]["notify"])
                self.schedule(timer, kind, LOOP["cat1_exhausted"][self.mode])
            elif kind == "action":
                self.emit("status", {"code": "reminder", "note": "Follow-up action due"})
                self.schedule(timer, "action", settings["action"])
            elif timer["level"] < settings["max_level"]:
                level = timer["level"] + 1
                if not self.transition("ack_timer_fired"):
                    self.transition("next_level_exists")
                self.c.execute("UPDATE threads SET escalation_level=%s WHERE thread_id=%s", (level, self.tid))
                self.emit("status", {"code": "escalated", "escalation_level": level})
                self.schedule(timer, "step", settings["step"], level, timer["due_at"])
            else:
                self.transition("chain_exhausted")
                if timer["category"] == 1:
                    self.schedule(timer, "repeat", LOOP["cat1_exhausted"][self.mode])
        return fired
