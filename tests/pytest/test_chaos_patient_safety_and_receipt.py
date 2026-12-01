import json
import re
import unicodedata
from uuid import uuid4

import pytest

from tests.conftest import json_response

# Independent signed English vocabulary, including the two spellings of can't.
TERMS = (
    "chest pain", "chest hurts", "chest pressure", "tight chest", "chest tight", "chest feels tight",
    "chest tightness", "can't breathe", "cant breathe", "cannot breathe", "can't catch my breath",
    "short of breath", "shortness of breath", "shortness of air", "trouble breathing", "difficulty breathing",
    "hard to breathe", "breathless", "gasping", "coughing blood", "coughing up blood", "coughed up blood",
    "coughing up red", "passed out", "pass out", "fainted", "fainting", "feel faint", "dizzy",
    "lightheaded", "syncope", "heart racing", "racing heart", "palpitations",
)


def normalize(text):
    text = unicodedata.normalize("NFKC", text).lower()
    text = text.translate(str.maketrans("", "", "'‘’ʼ\u00ad"))
    text = "".join(" " if unicodedata.category(c).startswith("P") else c for c in text)
    return "".join(text.split())


def matches_red_flag(text, terms):
    normalized = normalize(text)
    return any(normalize(term) in normalized for term in terms)


def test_signed_screen_policy(core_library):
    screen = core_library["free_text_screen"]
    assert len(screen["terms"]) == len(set(TERMS)) == 34
    assert set(screen["terms"]) == set(TERMS)
    assert screen["normalization"] == ["NFKC", "lowercase", "strip_apostrophes_and_soft_hyphens",
                                       "punctuation_to_space", "remove_spaces"]
    assert screen["match"] == "substring" and screen["suppress_negation"] is False
    assert screen["on_match"]["open_companion_circuit"] is True
    assert screen["on_negative_confirmation"] == "keep_clinician_review_timer"
    assert normalize("Ｃａｎ’ｔ\u00ad \u2014 BREATHE！") == "cantbreathe"
    assert matches_red_flag("I do NOT have chest pain", screen["terms"])
    assert not matches_red_flag("I need a ride tomorrow", screen["terms"])


@pytest.mark.parametrize("term", TERMS)
def test_each_signed_english_term(core_library, term):
    noisy = term.upper().replace(" ", " \u2014\t").replace("'", "’")
    assert matches_red_flag("I do NOT have " + noisy + " today", core_library["free_text_screen"]["terms"])


def test_symptom_check(core_library, schema_validator):
    check = core_library["items"]["pe.symptom_check"]
    options = check["options"]
    assert len(options) == 6
    assert {o["id"] for o in options if o["red_flag"] is True} == {
        "chest_pain", "difficulty_breathing", "fainting", "coughing_up_blood", "racing_heart"}
    assert [o["id"] for o in options if o["red_flag"] is False] == ["none"]
    assert check["allow_multi_select"] is True and check["discloses_result"] is False
    assert check["free_text_link"]["free_text"] is True and check["free_text_link"]["label"].strip()
    wire = schema_validator("thread-message.schema.json")
    validator = wire.evolve(schema=wire.schema["$defs"]["question"])
    body = {k: v for k, v in check.items() if k != "after_text"}
    body["item_id"] = "pe.symptom_check"
    validator.validate(body)
    assert not validator.is_valid({**body, "options": options + [{"id": "extra", "label": "Extra"}]})


def test_emergency_and_ems_copy(core_library):
    emergency = core_library["items"]["sn.emergency_now"]
    assert emergency == {
        "title": "Call 911 now",
        "instruction": "Call 911 or go to the nearest emergency room. Do not drive yourself. Do not wait for a call back.",
        "button_label": "Call 911", "status_sending": "Alerting your care team...",
        "status_confirmed": "Your care team has been alerted.", "discloses_result": False}
    technical = r"<\s*10\s*ms|OFFLINE-SAFE|ZERO LLM|tel:911|\brelay\b|\bqueued\b|Grade\s*6"
    assert not re.search(technical, json.dumps(emergency), re.I)
    ems = core_library["ems_summary_card"]
    assert ems["discloses_result"] is False and ems["include_imaging_results"] is False
    assert ems["require_verified_facts"] is True


def test_accountable_report(core_library, institution, protocol_v1_dir):
    assert core_library["joint_commission_report_template"] == (
        "Category {cat} finding communicated electronically to and acknowledged by {name}, {credential} "
        "({role}), at {time} on {date}; verification {ack_id}.")
    contract = json.loads((protocol_v1_dir / "loop-transitions.json").read_text())["patient_safety"]
    assert set(institution["accountable_credentials"]) == set(contract["credentials"]) == {"MD", "DO", "PA", "NP"}
    assert set(institution["accountable_roles"]) == set(contract["accountable_roles"]) == {
        "ordering_provider", "covering_provider"}
    assert contract["prior_ack_clears_cat1"] is False


@pytest.fixture
def offline_mode(staging_db, client, service, auth):
    """Serialize changes to the shared demo switch and restore the actual starting value."""
    def offline():
        return staging_db.execute("SELECT value_json FROM relay_meta WHERE key='llm_chaos_offline'").fetchone()[0]

    url = service("radiologist") + "/r/v1/demo/llm-chaos"
    headers = auth("provider")
    staging_db.execute("SELECT pg_advisory_lock(8150, 8140)")
    previous = offline()
    try:
        json_response(client.post(url, headers=headers, json={"offline": True}))
        assert offline() is True
        yield
    finally:
        json_response(client.post(url, headers=headers, json={"offline": previous}))
        assert offline() is previous
        staging_db.execute("SELECT pg_advisory_unlock(8150, 8140)")


@pytest.mark.live
@pytest.mark.usefixtures("offline_mode")
def test_shared_offline_switch(client, service, auth, core_library, sent_finding, expect_clinician_text):
    assert core_library["chaos_offline_badge"] == "AI offline — deterministic"
    thread = sent_finding["thread_id"]
    answer = json_response(client.post(f"{service('provider')}/pr/v1/threads/{thread}/ask", headers=auth("provider"),
                                       json={"client_request_id": str(uuid4()),
                                             "question": core_library["judge_presets"]["Medication"]}))
    assert answer["hops"] == 0 and "MedicationRequest/syn-medreq-enoxaparin" in answer["cited_refs"]
    assert "hematoma" in answer["answer"].lower()
    expect_clinician_text(f"thread_id={thread}", [core_library["chaos_offline_badge"]])


@pytest.fixture
def patient_link(client, thread_id, service, auth, patient_party):
    reply = json_response(client.post(service("relay") + "/v1/enrollments", headers=auth("provider"), json={
        "thread_id": thread_id, "party_id": patient_party,
        "dob": "1958-03-14"}), 201)
    return service("patient") + "/p/v1/link/" + reply["token"]


@pytest.mark.live
def test_lockout_on_fifth_wrong_dob(client, patient_link):
    url = patient_link + "/verify-dob"
    for _ in range(4):
        assert client.post(url, json={"dob": "1900-01-01"}).status_code in (401, 403)
    for dob in ("1900-01-01", "1958-03-14"):
        response = client.post(url, json={"dob": dob})
        assert response.status_code == 423 and '"LOCKED"' in response.text


def transaction_receipt(db, thread, answer, safety, prior_ack):
    rows = db.execute("""SELECT xmin::text, thread_relay_seq FROM thread_messages
                         WHERE thread_id=%s AND message_id IN (%s,%s) ORDER BY thread_relay_seq""",
                      (thread, answer, safety)).fetchall()
    (xid, first), (safety_xid, second) = rows
    assert second == first + 1 and safety_xid == xid
    audit = db.execute("""SELECT xmin::text, details->>'message_id' FROM relay_audit
                          WHERE thread_id=%s AND event_type IN ('message_accepted','message_emitted')
                          AND details->>'message_id' IN (%s,%s)""", (thread, answer, safety)).fetchall()
    assert sorted(audit) == sorted([(xid, answer), (xid, safety)])
    gates = db.execute("SELECT xmin::text FROM open_gates WHERE thread_id=%s AND category=1 AND target_id=%s",
                       (thread, safety)).fetchall()
    assert gates == [(xid,)]
    timers = db.execute("SELECT category, status, xmin::text FROM escalation_timers WHERE thread_id=%s",
                        (thread,)).fetchall()
    assert (1, "ACTIVE", xid) in timers
    assert not any(category == 2 and status == "ACTIVE" for category, status, _ in timers)
    if not prior_ack:
        assert (2, "SUPERSEDED", xid) in timers


@pytest.mark.live
@pytest.mark.usefixtures("offline_mode")
@pytest.mark.parametrize("prior_ack", [False, True])
def test_red_flag_atomic_receipt(client, service, patient_link, sent_finding, action, messages,
                                 staging_db, prior_ack, institution, auth):
    thread = sent_finding["thread_id"]
    earlier = None
    if prior_ack:
        earlier = json_response(action(thread, "provider", "acknowledge",
                                       target_message_id=sent_finding["message_id"]), 202)["ack_id"]
        assert earlier
    json_response(client.post(patient_link + "/verify-dob", json={"dob": "1958-03-14"}))
    answer = {"item_id": "pe.symptom_check", "selected_option_id": "chest_pain", "idempotency_key": str(uuid4())}
    for _ in range(2):
        assert client.post(patient_link + "/answer", json=answer).status_code in (200, 202)
    backlog = messages(thread)
    trigger, = [m for m in backlog if m["type"] == "answer" and m["body"].get("selected_option_id") == "chest_pain"]
    safety, = [m for m in backlog if m["type"] == "safety_net"]
    assert safety["body"]["escalated_to_category"] == 1 and safety["body"]["superseded_category"] == 2
    assert safety["body"]["trigger_message_id"] == trigger["message_id"]
    transaction_receipt(staging_db, thread, trigger["message_id"], safety["message_id"], prior_ack)

    def gate_open():
        return staging_db.execute("SELECT cat1_gate_open FROM threads WHERE thread_id=%s", (thread,)).fetchone()[0]

    assert gate_open() is True
    json_response(action(thread, "radiologist", "post", type="status", visibility={"scope": "clinical_only"},
                         body={"code": "result_communicated", "note": "rad_noted: read back",
                               "target_message_id": safety["message_id"]}), 202)
    assert gate_open() is True
    ack = json_response(action(thread, "provider", "acknowledge", target_message_id=safety["message_id"]), 202)
    assert gate_open() is False and ack["ack_id"] != earlier
    proof = json_response(client.get(f"{service('relay')}/ext/openpacs/v1/threads/{thread}"
                                     f"/acknowledgment-identity/{ack['ack_id']}", headers=auth("radiologist")))
    assert proof["thread_id"] == thread and proof["category"] == 1 and proof["actor_display"].strip()
    assert proof["actor_credential"] in institution["accountable_credentials"]
    assert proof["actor_role"] in institution["accountable_roles"]


@pytest.mark.live
def test_demo_has_no_advance_clock(client, service, auth, test_env):
    if test_env.get("APP_PROFILE", "demo") != "demo":
        pytest.skip("Demo profile contract")
    response = client.post(service("relay") + "/v1/test/advance-clock", headers=auth("provider"),
                           json={"thread_id": str(uuid4()), "seconds": 1})
    assert response.status_code == 404
