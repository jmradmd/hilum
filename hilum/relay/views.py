from . import db, policy
from .errors import require
from .validator import ROLES, ROLES_V12, TB_THREAD_KIND, VERSION, VERSION_V120, validate


def authorize_read(c, thread, identity, role_feed=False, *, lock_board=False):
    require(policy.allowed_thread(thread, identity, role_feed), "Thread access denied")
    require(policy.board_access(c, thread, identity, lock=lock_board), "Active board assignment required")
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
    is_tb = thread.get("thread_kind") == TB_THREAD_KIND
    version = VERSION_V120 if is_tb else VERSION
    if is_tb:
        public = {k: thread[k] for k in ("scenario_id", "state", "discloses_result")}
        public.update(thread_kind=TB_THREAD_KIND, subject=thread["subject_json"])
        for wire, column in (
            ("accession_hash", "accession_hash"),
            ("deadline_policy", "deadline_policy_json"),
            ("manifest_revision", "manifest_revision"),
        ):
            if thread.get(column) is not None:
                public[wire] = thread[column]
    else:
        public = {
            k: thread[k]
            for k in ("accession", "scenario_id", "patient_ref", "category", "state", "discloses_result")
        }
    public.update(
        contract_version=version,
        thread_id=str(thread["thread_id"]),
        created_at=db.iso(thread["created_at"]),
        updated_at=db.iso(thread["updated_at"]),
        participants=thread["participants_json"],
        open_gates=[],
    )
    if not patient:
        roles = ROLES_V12 if is_tb else ROLES
        types = sorted({k for role in roles["roles"] for k in role["may_approve"]})
        query = """SELECT gate_type,target_id,subject_hash FROM open_gates
                   WHERE thread_id=%s AND status='OPEN' AND gate_type=ANY(%s)"""
        args = [thread["thread_id"], types]
        if is_tb:
            query += " AND manifest_revision=%s"
            args.append(thread["manifest_revision"])
        rows = c.execute(query + " ORDER BY created_at,gate_id", args)
        public["open_gates"] = [{k: v for k, v in row.items() if v is not None} for row in rows]
    validate("thread", public, version=version)
    return public


def backlog(c, tid, identity, after=0, patient_view=False, *, limit=None):
    patient = patient_view or identity["side"] == "patient"
    # Filter before numbering, including on resume. Pinned role-specific messages
    # never create gaps that expose their existence to another recipient.
    sql = """SELECT * FROM (
        SELECT row_number() OVER (ORDER BY thread_relay_seq) AS relay_seq, envelope_json, audit_hash
        FROM thread_messages WHERE thread_id=%s AND (NOT %s OR visibility_scope='all_participants')
          AND (visibility_roles IS NULL OR visibility_roles ?| %s::text[])
        ) visible WHERE relay_seq>%s ORDER BY relay_seq"""
    args = [
        tid,
        patient,
        [r for r, canon in policy.MATRIX["deprecated_aliases"].items() if canon == identity["role"]]
        + [identity["role"]],
        after,
    ]
    if limit is not None:
        sql += " LIMIT %s"
        args.append(limit)
    rows = c.execute(sql, args)
    return [
        {
            "relay_seq": r["relay_seq"],
            "envelope": r["envelope_json"],
            **({} if patient else {"audit_hash": r["audit_hash"]}),
        }
        for r in rows
    ]
