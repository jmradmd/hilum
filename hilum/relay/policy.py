from pathlib import Path
import string
import unicodedata

import yaml

from .errors import RelayError, require
from .validator import LIBRARY, LOOP, MATRIX, MATRIX_V12, ROLES, TB_GATES, TB_THREAD_KIND, VERSION, VERSION_V120, validate

ITEMS = LIBRARY["items"]
ACK_ROLES = set(LOOP["patient_safety"]["accountable_roles"])
LIP = set(LOOP["patient_safety"]["credentials"])
HUMAN_SESSION_KID = "hilum-relay"
_INSTITUTION = yaml.safe_load((Path(__file__).resolve().parents[2] / "config/institution.yaml").read_text())
CURATED_ERS = {
    (loc["name"], loc["address"])
    for loc in _INSTITUTION.get("locations", [])
    if loc.get("type") == "emergency_department"
}


def canonical_role(role):
    return MATRIX["deprecated_aliases"].get(role, role)


def principal(sender, definition):
    role = canonical_role(sender["role"])
    actor = sender["actor_type"]
    if role != definition["role"]:
        return None
    if role == "relay" and actor == "system":
        return "relay"
    if actor in {"human", "agent"} and definition.get(actor + "_actor_allowed"):
        return definition["side"] + "_" + actor
    return None


def validate_role(role):
    if role.get("side") == "patient":
        require(
            not role.get("may_acknowledge") and not role.get("may_approve"),
            "Patient roles cannot hold clinical permissions",
        )
    validate("roles", {**ROLES, "roles": [role]})


def sender_of(identity):
    return {k: identity[k] for k in ("participant_id", "actor_type", "role")}


def member(thread, sender):
    return any(
        p["participant_id"] == sender["participant_id"]
        and p["actor_type"] == sender["actor_type"]
        and canonical_role(p["role"]) == canonical_role(sender["role"])
        for p in thread["participants_json"]
    )


def role_member(thread, identity):
    return (
        identity["side"] == "clinical"
        and identity.get("actor_type") == "agent"
        and any(canonical_role(p["role"]) == canonical_role(identity["role"]) for p in thread["participants_json"])
    )


def allowed_thread(thread, identity, role_feed=False):
    if identity.get("thread_id") and identity["thread_id"] != str(thread["thread_id"]):
        return False
    return member(thread, identity) or (role_feed and role_member(thread, identity))


def board_assigned(c, board, identity, *, kid=None, lock=False, require_kid=True):
    """Check current assignment and key binding, including for existing sessions."""
    if not board or identity.get("side", "clinical") != "clinical":
        return False
    actor = identity["actor_type"]
    kid = kid if kid is not None else identity.get("kid")
    if require_kid and actor == "agent" and (not isinstance(kid, str) or not kid):
        return False
    query = """SELECT 1 FROM agent_board_assignments a
               LEFT JOIN agent_directory d ON d.kid=a.kid AND d.participant_id=a.participant_id
                   AND d.role=a.role AND d.actor_type=%s AND d.revoked_at IS NULL
               WHERE a.participant_id=%s AND a.role=%s AND a.board_ref_hash=%s
                 AND a.active AND a.revoked_at IS NULL AND (%s::text IS NULL OR a.kid=%s)
                 AND (d.kid IS NOT NULL OR (%s='human' AND a.kid=%s))
               ORDER BY a.kid LIMIT 1"""
    args = (
        actor, identity["participant_id"], canonical_role(identity["role"]), board, kid, kid,
        actor, HUMAN_SESSION_KID,
    )
    return c.execute(query + (" FOR SHARE OF a" if lock else ""), args).fetchone() is not None


def board_access(c, thread, identity, *, kid=None, lock=False):
    return thread.get("thread_kind") != TB_THREAD_KIND or board_assigned(
        c, thread["subject_json"]["board_ref_hash"], identity, kid=kid, lock=lock
    )


def consent_check(c, party, tid):
    row = c.execute("SELECT status,thread_id FROM consents WHERE party_id=%s FOR SHARE", (party,)).fetchone()
    require(
        not row or (row["status"] == "active" and str(row["thread_id"]) == str(tid)),
        "Patient consent is inactive for this thread",
    )


def variant(kind, body):
    if kind == "question":
        return "question.patient_directed" if "item_id" in body else "question.clinician_directed"
    if kind == "answer":
        return "answer.agent_proposed" if body.get("answered_by") == "agent_proposed" else "answer.human"
    if kind == "status":
        return "status." + body["code"]
    return kind


def library_check(ok):
    if not ok:
        raise RelayError(422, "LIBRARY_MISMATCH", "Message differs from the frozen question library")


def question_body(item_id):
    item = ITEMS.get(item_id, {})
    library_check("options" in item)
    fields = {
        k: item[k]
        for k in ("prompt", "allow_multi_select", "free_text_link", "discloses_result")
        if k in item
    }
    options = [{k: v for k, v in o.items() if k in {"id", "label", "red_flag"}} for o in item["options"]]
    return {**fields, "item_id": item_id, "options": options}


def choices(body):
    return set(body.get("selected_option_ids", [])) | (
        {body["selected_option_id"]} if "selected_option_id" in body else set()
    )


def red_flag(body):
    return body.get("red_flag", False) or any(
        o.get("red_flag") and o["id"] in choices(body)
        for o in ITEMS.get(body.get("item_id"), {}).get("options", [])
    )


def screen(text):
    def normalize(value):
        cleaned = unicodedata.normalize("NFKC", value).lower().translate(str.maketrans("", "", "'‘’ʼ\u00ad"))
        return "".join(ch for ch in cleaned if ch.isalnum())

    normalized = normalize(text)
    return [term for term in LIBRARY["free_text_screen"]["terms"] if normalize(term) in normalized]


def authorize(envelope, definition, version=VERSION, *, thread_kind=None):
    require(version in {VERSION, VERSION_V120}, "Unsupported authorization matrix")
    sender, body = envelope["sender"], envelope["body"]
    role = canonical_role(sender["role"])
    actor = principal(sender, definition)
    rule = variant(envelope["type"], body)
    matrix = MATRIX_V12 if version == VERSION_V120 else MATRIX
    permissions = matrix["rules"].get(rule, {})
    require(role not in permissions.get("deny_roles", ()))
    require(sender["actor_type"] not in permissions.get("deny_actor_types", ()))
    scope = envelope["visibility"]["scope"]
    if version == VERSION_V120:
        thread_kind = thread_kind or TB_THREAD_KIND
        profile = matrix["thread_kinds"].get(thread_kind)
        if profile:
            require(rule in profile["allow"] and scope == profile["scope"])
            if rule in {"approval", "approval_request"}:
                require(body.get("gate_type") in profile["gate_types"])
        if rule in {"approval", "approval_request"} and body.get("gate_type") in TB_GATES:
            require(actor == "clinical_human")
        require(thread_kind in permissions.get("thread_kinds", (thread_kind,)))
        explicit_roles = permissions.get("allow_roles")
        if explicit_roles is not None:
            require(role in explicit_roles.get(actor, ()))
        elif matrix["custom_roles_default_deny"]:
            require(role in matrix["builtin_roles"])
    scopes = permissions.get("allow", {}).get(actor, [])
    require(scope in scopes)
    if rule == "finding":
        require(role == "radiologist")
    elif rule == "approval":
        require(body["gate_type"] in definition["may_approve"])
    elif rule == "status.acknowledged":
        require(
            definition["may_acknowledge"]
            and role in ACK_ROLES
            and body.get("actor_credential") in LIP
            and bool(body.get("actor_display", "").strip()),
            "Named accountable clinician required",
        )
    elif rule == "question.patient_directed":
        library_check(body == question_body(body["item_id"]))
    elif rule == "answer.human" and ("item_id" in body or choices(body)):
        item = ITEMS.get(body.get("item_id"), {})
        library_check("options" in item and choices(body) <= {o["id"] for o in item["options"]})
        library_check(item.get("allow_multi_select") or len(choices(body)) <= 1)
    elif rule == "patient_instruction":
        template = ITEMS.get(body["item_id"], {}).get("instruction")
        library_check(template and body["item_id"].startswith("instr.") and body["discloses_result"] is False)
        slots = {name for _, name, _, _ in string.Formatter().parse(template) if name}
        library_check(
            slots == set(body["slots"]) and template.format(**body["slots"]) == body["rendered_text"]
        )
        if {"nearest_er_name", "nearest_er_address"} <= slots:
            pair = (body["slots"]["nearest_er_name"], body["slots"]["nearest_er_address"])
            library_check(pair in CURATED_ERS)
    elif rule == "close" and body["reason"] == "human_withdraw":
        require(actor == "clinical_human")
    return actor


def audience(visibility):
    roles = sorted(visibility.get("roles", []))
    return visibility["scope"] + (":" + ",".join(roles) if roles else "")


def can_read(visibility, identity):
    if identity["side"] == "patient" and visibility["scope"] != "all_participants":
        return False
    return not visibility.get("roles") or identity["role"] in map(canonical_role, visibility["roles"])
