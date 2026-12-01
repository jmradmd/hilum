from pathlib import Path
import string
import unicodedata

import yaml

from hilum.protocol import locales

from .errors import RelayError, require
from .validator import LIBRARY, LOOP, MATRIX, ROLES, validate

ITEMS = LIBRARY["items"]
# Fail closed at import: every supported locale must load and pass clinical review.
LOCALE_ITEMS = {loc: lib["items"] for loc, lib in locales.check_enabled_locales(LIBRARY).items()}
RED_FLAG_TERMS = locales.red_flag_terms(LIBRARY)
EMERGENCY_NUMBER = locales.check_institution_emergency_number(LIBRARY)
ACK_ROLES = set(LOOP["patient_safety"]["accountable_roles"])
LIP = set(LOOP["patient_safety"]["credentials"])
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
        and any(canonical_role(p["role"]) == identity["role"] for p in thread["participants_json"])
    )


def allowed_thread(thread, identity, role_feed=False):
    if identity.get("thread_id") and identity["thread_id"] != str(thread["thread_id"]):
        return False
    return member(thread, identity) or (role_feed and role_member(thread, identity))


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
        # NFKD after NFKC: accents and other combining marks are dropped below (not alphanumeric),
        # the same folding as locales.normalize_for_screen and apps/patient/src/safety.ts.
        cleaned = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", value).lower())
        cleaned = cleaned.translate(str.maketrans("", "", "'‘’ʼ\u00ad"))
        return "".join(ch for ch in cleaned if ch.isalnum())

    normalized = normalize(text)
    return [term for term in RED_FLAG_TERMS if normalize(term) in normalized]


def instruction_check(body, locale_items=None):
    """A patient instruction must render its approved template in an enabled locale."""
    locale_items = LOCALE_ITEMS if locale_items is None else locale_items
    locale = body.get("locale", locales.BASE_LOCALE)  # the schema requires it; English if absent
    library_check(locale in locale_items)
    template = locale_items[locale].get(body["item_id"], {}).get("instruction")
    library_check(template and body["item_id"].startswith("instr.") and body["discloses_result"] is False)
    slots = {name for _, name, _, _ in string.Formatter().parse(template) if name}
    library_check(
        slots == set(body["slots"]) and template.format(**body["slots"]) == body["rendered_text"]
    )
    if {"nearest_er_name", "nearest_er_address"} <= slots:
        pair = (body["slots"]["nearest_er_name"], body["slots"]["nearest_er_address"])
        library_check(pair in CURATED_ERS)


def authorize(envelope, definition):
    sender, body = envelope["sender"], envelope["body"]
    role = canonical_role(sender["role"])
    actor = principal(sender, definition)
    rule = variant(envelope["type"], body)
    scopes = MATRIX["rules"].get(rule, {}).get("allow", {}).get(actor, [])
    require(envelope["visibility"]["scope"] in scopes)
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
        instruction_check(body)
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
