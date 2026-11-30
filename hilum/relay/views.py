from . import db, policy
from .errors import require
from .validator import ROLES, VERSION, validate


def authorize_read(c, thread, identity, role_feed=False):
    require(policy.allowed_thread(thread, identity, role_feed), "Thread access denied")
    if identity["side"] == "patient":
        if identity.get("enrollment_id"):
            require(
                c.execute(
                    """SELECT 1 FROM enrollments WHERE enrollment_id=%s AND thread_id=%s
                                 AND party_id=%s AND NOT locked AND status='active'""",
                    (identity["enrollment_id"], thread["thread_id"], identity["participant_id"]),
                ).fetchone(),
                "Enrollment is inactive",
            )
        policy.consent_check(c, identity["participant_id"], thread["thread_id"])


def projection(c, thread, patient=False):
    public = {
        k: thread[k]
        for k in ("accession", "scenario_id", "patient_ref", "category", "state", "discloses_result")
    }
    public.update(
        contract_version=VERSION,
        thread_id=str(thread["thread_id"]),
        created_at=db.iso(thread["created_at"]),
        updated_at=db.iso(thread["updated_at"]),
        participants=thread["participants_json"],
        open_gates=[],
    )
    if not patient:
        types = sorted({k for role in ROLES["roles"] for k in role["may_approve"]})
        rows = c.execute(
            """SELECT gate_type,target_id,subject_hash FROM open_gates WHERE thread_id=%s
                            AND status='OPEN' AND gate_type=ANY(%s) ORDER BY created_at,gate_id""",
            (thread["thread_id"], types),
        )
        public["open_gates"] = [{k: v for k, v in row.items() if v is not None} for row in rows]
    validate("thread", public)
    return public


def backlog(c, tid, identity, after=0, patient_view=False):
    patient = patient_view or identity["side"] == "patient"
    # Filter before numbering, including on resume. Pinned role-specific messages
    # never create gaps that expose their existence to another recipient.
    rows = c.execute(
        """SELECT * FROM (
        SELECT row_number() OVER (ORDER BY thread_relay_seq) AS relay_seq, envelope_json, audit_hash
        FROM thread_messages WHERE thread_id=%s AND (NOT %s OR visibility_scope='all_participants')
          AND (visibility_roles IS NULL OR visibility_roles ?| %s::text[])
        ) visible WHERE relay_seq>%s ORDER BY relay_seq""",
        (
            tid,
            patient,
            [r for r, canon in policy.MATRIX["deprecated_aliases"].items() if canon == identity["role"]]
            + [identity["role"]],
            after,
        ),
    )
    return [
        {
            "relay_seq": r["relay_seq"],
            "envelope": r["envelope_json"],
            **({} if patient else {"audit_hash": r["audit_hash"]}),
        }
        for r in rows
    ]
