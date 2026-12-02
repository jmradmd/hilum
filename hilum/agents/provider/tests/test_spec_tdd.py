"""Provider-facing obligations from Contracts §6C, clinical rulings, and Beats 2–5.

Use the lane's synthetic relay and HAPI transports, with the real provider ASGI
app, evidence gate, and SDK. Keep the expected wire values independent of the
provider's settings and rendering functions.
"""

import asyncio
import hashlib
import json
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import pytest

from hilum.llm import LLMResponse, LLMRouter, ToolCall
from hilum.llm.jcs import canonicalize
from hilum.sdk.py import generate_nonce, sign_envelope, verify_envelope_or_raise


PATIENT = "Patient/syn-patient-casea"
MED = "MedicationRequest/syn-medreq-enoxaparin"
TKA = "Procedure/syn-proc-tka"
HGB_PRE = "Observation/syn-obs-hgb-pre"
HGB_POST = "Observation/syn-obs-hgb-post"
ALLERGY = "AllergyIntolerance/syn-allergy-contrast"
IMAGE = "ImagingStudy/syn-img-a001"
RXNORM = "http://www.nlm.nih.gov/research/umls/rxnorm"
MEDICATION = "Why was anticoagulation stopped?"
IMAGING = "Which ultrasound clip confirms the DVT?"
DECISION = "Should we anticoagulate?"
DEFERRAL = "That's a clinician decision; here are the relevant facts."
RECORDED_REASON = 'Recorded reason: "Surgical-site hematoma with hemoglobin drop from 12.4 to 9.1 g/dL'
OFFLINE_BADGE = "AI offline \u2014 deterministic"
ABSENCE = "No active anticoagulant found"
SEARCHES = {
    "MedicationRequest": "active,on-hold",
    "MedicationStatement": "active,intended",
    "MedicationAdministration": "in-progress",
}
LOINC_CTA = {"system": "http://loinc.org", "code": "79077-4"}
VERSIONED_ORDER = re.compile(r"(ServiceRequest/[A-Za-z0-9.-]+)/_history/([A-Za-z0-9.-]+)")
FORBIDDEN_PREMEDICATION = re.compile(
    r"prednisone|\b8640\b|\b13[\s-]*(?:hours?|hrs?|h)\b", re.I
)


def response_json(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def digest(subject):
    return hashlib.sha256(canonicalize(subject)).hexdigest()


async def ask(world, question, request_id=None):
    return await world.client.post(
        world.path + "/ask",
        json={"client_request_id": request_id or str(uuid4()), "question": question},
    )


def assert_ask(response, path, *, hops, timed_out=False):
    result = response_json(response)
    assert set(result) == {
        "trigger_id", "answer", "cited_refs", "hops", "trace_url", "elapsed_ms", "timed_out",
    }
    UUID(result["trigger_id"])
    assert isinstance(result["answer"], str) and result["answer"]
    assert isinstance(result["cited_refs"], list)
    assert all(isinstance(ref, str) and ref for ref in result["cited_refs"])
    assert type(result["elapsed_ms"]) is int and result["elapsed_ms"] >= 1
    assert type(result["hops"]) is int and result["hops"] == hops
    assert result["timed_out"] is timed_out
    assert result["trace_url"] == path + "/traces"
    return result


@pytest.mark.parametrize(
    "method,suffix,body",
    [
        ("GET", "/traces", None),
        ("GET", "/traces?stream=1", None),
        ("GET", "/context", None),
        ("POST", "/ask", {"client_request_id": "private", "question": MEDICATION}),
        ("POST", "/draft-orders", {"orderset": "pe"}),
    ],
)
@pytest.mark.parametrize("caller", ["anonymous", "patient-on-thread", "unrelated-clinician"])
async def test_private_provider_routes_deny_nonclinical_or_unrelated_callers(world, method, suffix, body, caller):
    patient = {"role": "patient", "actor_type": "human", "participant_id": "case-a-patient"}
    world.thread["participants"].append(patient)
    headers = {}
    if caller == "patient-on-thread":
        headers["Authorization"] = "Bearer " + world.token(patient, side="patient")
    elif caller == "unrelated-clinician":
        outsider = {"role": "ordering_provider", "actor_type": "human", "participant_id": "dr-other"}
        headers["Authorization"] = "Bearer " + world.token(outsider)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=world.app), base_url="http://provider"
    ) as client:
        # Bound the whole call so an accidentally opened anonymous SSE stream fails.
        async with asyncio.timeout(2):
            response = await client.request(method, world.path + suffix, headers=headers, json=body)
    assert response_json(response, 403)["error"]["code"] == "NOT_PERMITTED"
    assert not world.reads and not world.posts and not world.writes


async def test_health_and_inbox_project_only_active_participant_threads(world):
    health = response_json(await world.client.get("/healthz"))
    assert health["ok"] is True and health["contract_version"] == "1.1.0"
    assert health["role"] == "ordering_provider"
    inbox = response_json(await world.client.get("/pr/v1/inbox"))
    thread, = inbox["threads"]
    assert thread["thread_id"] == world.thread["thread_id"] and thread["patient"]["id"] == "syn-patient-casea"
    world.thread["state"] = "CLOSED"
    assert response_json(await world.client.get("/pr/v1/inbox"))["threads"] == []
    world.thread.update(state="OPENED", participants=world.thread["participants"][1:])
    assert response_json(await world.client.get("/pr/v1/inbox"))["threads"] == []


async def test_trace_json_and_sse_are_private_and_bind_the_signed_imaging_exchange(world):
    result = assert_ask(await ask(world, IMAGING), world.path, hops=1)
    question, answer = world.posts
    assert [question["type"], answer["type"]] == ["question", "answer"]
    assert question["message_id"] == answer["in_reply_to"] == result["trigger_id"]
    assert question["body"]["text"] == IMAGING
    assert answer["body"]["answered_by"] == "agent_proposed"
    assert result["answer"] == answer["body"]["text"]
    assert IMAGE in result["cited_refs"]

    trace_response = response_json(await world.client.get(result["trace_url"]))
    assert trace_response["thread_id"] == world.thread["thread_id"]
    rows = trace_response["traces"]
    for envelope, role, jwk in (
        (question, "ordering_provider", world.service.public_key),
        (answer, "radiologist", world.rad.public_jwk()),
    ):
        verify_envelope_or_raise(envelope, jwk)
        assert envelope["contract_version"] == "1.1.0"
        assert envelope["thread_id"] == world.thread["thread_id"]
        assert envelope["sender"]["role"] == role and envelope["sender"]["actor_type"] == "agent"
        assert envelope["visibility"] == {"scope": "clinical_only"}
        assert not {"provenance", "draft_provenance"} & envelope.keys()
        bound = sorted(
            (row for row in rows if row["message_id"] == envelope["message_id"]),
            key=lambda row: (row["created_at"], row["trace_id"]),
        )
        assert any(row.get("grounding_gate") == "UNLOCKED" for row in bound)
        assert all(
            row["kid"] == jwk["kid"] and row["role"] == role
            and row["thread_id"] == envelope["thread_id"] and row["in_reply_to"] == envelope["in_reply_to"]
            for row in bound
        )
        hashes = [row["tool_result_sha256"] for row in bound]
        assert envelope["idempotency_key"] == f"tr:{digest(hashes)[:32]}:{envelope['in_reply_to'][:16]}"
    assert question["signature"]["kid"] != answer["signature"]["kid"]

    # Inject a receipt belonging to another thread and disconnect after receiving the
    # real trace snapshot. httpx's in-process ASGI transport buffers streaming bodies.
    other = await world.service.traces.record(
        thread_id=str(uuid4()), in_reply_to=str(uuid4()), role="ordering_provider",
        runtime="test", model="test", tool_name="unrelated", result={},
    )
    assert other.trace_id not in {row["trace_id"] for row in rows}
    disconnected = asyncio.Event()
    received = bytearray()
    response_start = {}
    path = result["trace_url"]
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "method": "GET", "scheme": "http", "path": path,
        "raw_path": path.encode(), "query_string": b"stream=1",
        "headers": [(b"authorization", world.client.headers["Authorization"].encode()),
                    (b"accept", b"text/event-stream")],
    }

    async def receive():
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(frame):
        if frame["type"] == "http.response.start":
            response_start.update(frame)
        elif frame["type"] == "http.response.body":
            received.extend(frame.get("body", b""))
            if received.count(b"data: ") >= len(rows) or not frame.get("more_body"):
                disconnected.set()

    async with asyncio.timeout(2):
        await world.app(scope, receive, send)
    assert response_start["status"] == 200
    headers = httpx.Headers(response_start["headers"])
    assert headers["content-type"].split(";")[0] == "text/event-stream"
    assert headers["cache-control"] == "no-cache"
    frames = [json.loads(line[6:]) for line in received.splitlines() if line.startswith(b"data: ")]
    assert frames == rows


async def test_context_projects_verified_record_matches_from_the_patient_chart(world):
    context = response_json(await world.client.get(world.path + "/context"))
    assert context["chart_source"] == "fhir" and context["patient"]["id"] == PATIENT.split("/")[1]
    claims = context["claims"]

    def matching(ref, template):
        row, = [row for row in claims if row["template"] == template and ref in row["fhir_refs"]]
        assert row["label"] == "Record match" and row["status"] == "verified"
        assert ref in world.reads
        return row

    stop = matching(MED, "quoted_field.status_reason")
    assert "enoxaparin" in stop["text"].lower() and "status stopped" in stop["text"]
    assert RECORDED_REASON in stop["text"] and re.search(r"\bPOD\s*2\b", stop["text"])
    assert stop["fields"]["status"] == "stopped" and stop["fields"]["postoperative_day"] == 2
    assert stop["fields"]["date"] == "2026-11-14"
    for ref, template, value, rendered in (
        (HGB_PRE, "observation_quantity", 12.4, "12.4 g/dL"),
        (HGB_POST, "observation_quantity", 9.1, "9.1 g/dL"),
        ("Observation/syn-obs-egfr", "observation_quantity", 54, "54 mL/min"),
        ("Observation/syn-obs-ddimer", "observation_quantity.above_range_high", 2840, "2840 ng/mL FEU"),
    ):
        claim = matching(ref, template)
        assert claim["fields"]["value"] == value
        assert rendered in claim["text"]
    allergy = matching(ALLERGY, "allergy_recorded")
    assert "diffuse urticaria" in allergy["text"].lower()
    assert allergy["fields"]["clinical_status"] == "active" and allergy["fields"]["severity"] == "moderate"
    assert any(
        item["system"] == "http://snomed.info/sct" and item["code"] == "293637006"
        for item in allergy["fields"]["manifestation"]["coding"]
    )
    assert matching(TKA, "procedure_performed")["fields"]["days"] == 5


def test_anticoagulant_policy_is_the_signed_rxnorm_version():
    policy_file = Path(__file__).resolve().parents[3] / "protocol/v1/rxnorm-anticoagulants.json"
    policy = json.loads(policy_file.read_bytes())
    assert policy["version"] == "0.2.0" and policy["system"] == RXNORM
    assert policy["all_pages_required"] is True and policy["fail_closed_on_unmapped_product_code"] is True
    assert {row["rxcui"]: row["tty"] for row in policy["members"]} == {
        "5224": "IN", "235473": "PIN", "67108": "IN", "67109": "IN",
        "69646": "IN", "104466": "PIN", "321208": "IN", "11289": "IN",
        "1364430": "IN", "1114195": "IN", "1546356": "IN", "1037042": "IN",
        "1037041": "PIN", "1599538": "IN", "15202": "IN", "60819": "IN",
    }
    assert policy["non_members"]["1361048"]["require"] == "documented_catheter_lock_flush"


@pytest.mark.parametrize("kind", SEARCHES)
@pytest.mark.parametrize(
    "page_two_coding,expected",
    [
        pytest.param([{"system": RXNORM, "code": "1191"}], "verified", id="known-nonmember"),
        pytest.param([{"system": RXNORM, "code": "854235"}], "active_found", id="mapped-enoxaparin-product"),
        pytest.param([{"system": RXNORM, "code": "1364430"}], "active_found", id="apixaban-ingredient"),
        pytest.param([{"system": RXNORM, "code": "308460"}], "indeterminate", id="unmapped-scd"),
        pytest.param([{"system": RXNORM, "code": "212446"}], "indeterminate", id="unmapped-sbd"),
        pytest.param([{"system": RXNORM, "code": "1361048"}], "indeterminate", id="flush-without-documentation"),
        pytest.param([{"system": "urn:test:local-drugs", "code": "1191"}], "indeterminate", id="no-rxnorm"),
        pytest.param(None, "indeterminate", id="unavailable-next-page"),
    ],
)
async def test_anticoagulant_search_checks_every_page_and_fails_closed(
    world, kind, page_two_coding, expected,
):
    requests = []

    async def fhir(request):
        query = dict(request.url.params)
        page_two = "_getpages" in query
        resource_type = query["_getpages"] if page_two else request.url.path.removeprefix("/fhir/")
        if resource_type not in SEARCHES or query == {"patient": "syn-patient-casea", "_count": "200"}:
            return await world.fhir(request)
        requests.append((resource_type, query))
        if page_two:
            path = "/fhir/" + resource_type if resource_type == "MedicationStatement" else "/fhir"
            assert request.url.path == path
        else:
            assert query == {"patient": "syn-patient-casea", "status": SEARCHES[resource_type]}
        if page_two and resource_type == kind and page_two_coding is None:
            return httpx.Response(503)
        coding = page_two_coding if page_two and resource_type == kind else [{"system": RXNORM, "code": "1191"}]
        medication = {
            "resourceType": resource_type,
            "id": "syn-med-page2" if page_two else "syn-med-page1",
            "status": SEARCHES[resource_type].split(",")[-1 if page_two else 0],
            "subject": {"reference": PATIENT},
            "medicationCodeableConcept": {"coding": coding},
        }
        bundle = {
            "resourceType": "Bundle", "type": "searchset", "total": 2,
            "entry": [{"resource": medication}],
        }
        if not page_two:
            # HAPI can put its opaque paging cursor directly on the FHIR base URL.
            path = "/fhir/" + resource_type if resource_type == "MedicationStatement" else "http://ehr/fhir"
            bundle["link"] = [{"relation": "next", "url": f"{path}?_getpages={resource_type}"}]
        return httpx.Response(200, json=bundle)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fhir)) as ehr:
        world.service.http = ehr
        response = await world.client.get(world.path + "/context")
        context = response_json(response)
        claim, = [row for row in context["claims"] if row["template"] == "absence_search.anticoagulant"]
        assert claim["status"] == expected
        assert len(requests) == 2 * len(SEARCHES)
        for resource_type, statuses in SEARCHES.items():
            assert [query for name, query in requests if name == resource_type] == [
                {"patient": "syn-patient-casea", "status": statuses},
                {"_getpages": resource_type},
            ]
        if expected == "verified":
            assert claim["label"] == "Record match" and ABSENCE in claim["text"]
            assert {f"{name}/syn-med-page{page}" for name in SEARCHES for page in (1, 2)} <= set(claim["fhir_refs"])
        else:
            assert ABSENCE not in response.text and claim.get("label") != "Record match"
            draft = await world.client.post(world.path + "/draft-orders", json={"orderset": "pe"})
            assert response_json(draft, 409)["error"]["code"] == "PREREQUISITE_UNVERIFIED"
            assert not world.writes and not world.posts


@pytest.mark.parametrize("link", ["http://other-ehr/fhir?_getpages=2", "/fhir-other?_getpages=2"])
async def test_anticoagulant_search_does_not_follow_a_link_outside_configured_fhir_base(world, link):
    async def fhir(request):
        assert "_getpages" not in request.url.params, "Unexpected traversal of an untrusted page link"
        if request.url.path == "/fhir/MedicationRequest" and dict(request.url.params) != {
            "patient": "syn-patient-casea", "_count": "200",
        }:
            return httpx.Response(200, json={
                "resourceType": "Bundle", "type": "searchset",
                "link": [{"relation": "next", "url": link}],
            })
        return await world.fhir(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fhir)) as ehr:
        world.service.http = ehr
        response = await world.client.get(world.path + "/context")
    claim, = [row for row in response_json(response)["claims"] if row["template"] == "absence_search.anticoagulant"]
    assert claim["status"] == "indeterminate" and ABSENCE not in response.text


async def test_sequential_asks_are_distinct_and_duplicate_imaging_dispatches_once(world):
    medication = assert_ask(await ask(world, MEDICATION), world.path, hops=0)
    assert RECORDED_REASON in medication["answer"]
    assert {MED, TKA, HGB_PRE, HGB_POST} <= set(medication["cited_refs"])
    assert [message["type"] for message in world.posts] == ["answer"]

    request_id = str(uuid4())
    first, duplicate = await asyncio.gather(
        ask(world, IMAGING, request_id), ask(world, IMAGING, request_id),
    )
    imaging = assert_ask(first, world.path, hops=1)
    assert assert_ask(duplicate, world.path, hops=1) == imaging
    assert IMAGE in imaging["cited_refs"]
    assert imaging["elapsed_ms"] <= 14_000

    decision = assert_ask(await ask(world, DECISION), world.path, hops=0)
    assert DEFERRAL in decision["answer"]
    assert {MED, HGB_PRE, HGB_POST} <= set(decision["cited_refs"])
    assert len({result["trigger_id"] for result in (medication, imaging, decision)}) == 3
    assert [message["type"] for message in world.posts] == ["answer", "question", "answer", "answer"]
    assert response_json(await ask(world, IMAGING, request_id)) == imaging
    assert len(world.posts) == 4


async def test_offline_medication_uses_the_record_without_model_or_peer(world, monkeypatch):
    monkeypatch.setenv("LLM_CHAOS_OFFLINE", "1")
    context = response_json(await world.client.get(world.path + "/context"))
    assert context["chaos_offline"] is True and context["chaos_offline_badge"] == OFFLINE_BADGE
    claim, = [row for row in context["claims"] if row["template"] == "quoted_field.status_reason"]
    assert claim["status"] == "verified" and RECORDED_REASON in claim["text"]
    result = assert_ask(await ask(world, MEDICATION), world.path, hops=0)
    assert OFFLINE_BADGE in result["answer"] and claim["text"] in result["answer"]
    assert MED in result["cited_refs"]
    assert world.service.router.calls == 0 and not world.posts


async def test_medication_answer_fails_closed_when_a_cited_lab_changes_on_refetch(world):
    reads = 0

    async def fhir(request):
        nonlocal reads
        response = await world.fhir(request)
        if request.url.path == "/fhir/" + HGB_POST:
            reads += 1
            if reads > 1:
                resource = response.json()
                resource["valueQuantity"]["value"] = 11.8
                return httpx.Response(200, json=resource)
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(fhir)) as ehr:
        world.service.http = ehr
        result = response_json(await ask(world, MEDICATION), 503)
    assert result["error"]["code"] == "GROUNDING_REFUSED"
    assert reads >= 2 and not world.posts


async def test_unrecorded_treatment_decision_fails_in_replay(world, tmp_path):
    world.service.router = LLMRouter(mode="replay", replay_dir=tmp_path)
    result = response_json(await ask(world, DECISION), 503)
    assert result["error"]["code"] == "REPLAY_MISS"
    assert not world.posts and not world.writes


async def test_provider_rejects_radiologist_tools_even_when_the_model_calls_them(world, monkeypatch):
    disallowed = {"dicomweb_list_series", "lookup_guideline"}
    tool_messages = []

    async def complete(request):
        assert {tool.name for tool in request.tools} == {"read_chart", "ask_radiologist_agent"}
        results = [message for message in request.messages if message.role == "tool"]
        if not results:
            return LLMResponse("", [ToolCall(name, name, {}) for name in sorted(disallowed)], "test", "test", 1, {})
        tool_messages.extend(results)
        return LLMResponse("Unverified model output", [], "test", "test", 1, {})

    monkeypatch.setattr(world.service.router, "complete", complete)
    result = assert_ask(await ask(world, MEDICATION), world.path, hops=0)
    assert {message.name: json.loads(message.content) for message in tool_messages} == {
        name: {"error": "TOOL_NOT_PERMITTED"} for name in disallowed
    }
    assert RECORDED_REASON in result["answer"] and "Unverified model output" not in result["answer"]
    assert [message["type"] for message in world.posts] == ["answer"]
    traces = response_json(await world.client.get(result["trace_url"]))["traces"]
    assert {row["tool_name"] for row in traces if row["status"] == "DENIED"} == disallowed


async def test_imaging_times_out_without_a_same_thread_reply(world):
    world.replies = False
    start = monotonic()
    async with asyncio.timeout(16):
        response = await ask(world, IMAGING)
    result = assert_ask(response, world.path, hops=1, timed_out=True)
    assert not result["cited_refs"]
    assert 13 <= monotonic() - start < 16
    question, = world.posts
    assert question["type"] == "question" and question["message_id"] == result["trigger_id"]


def assert_cta_fhir(resource, status, intent):
    assert resource["resourceType"] == "ServiceRequest"
    assert (resource["status"], resource["intent"]) == (status, intent)
    assert resource["subject"] == {"reference": PATIENT}
    assert LOINC_CTA in resource["code"]["coding"]
    notes = " ".join(note["text"] for note in resource["note"])
    assert "iv emergency contrast-allergy premedication protocol" in notes.lower()
    assert "V/Q" in notes
    assert not FORBIDDEN_PREMEDICATION.search(json.dumps(resource))


async def read_hapi_version(hapi, version_ref):
    match = VERSIONED_ORDER.fullmatch(version_ref)
    assert match, version_ref
    reference, version = match.groups()
    resource = response_json(await hapi.get("/fhir/" + reference))
    assert f"ServiceRequest/{resource['id']}" == reference
    assert resource["meta"]["versionId"] == version
    return resource


async def test_cta_and_ed_instruction_require_separate_approvals_with_versioned_hapi_readback(world):
    world.thread.update(category=1, state="ACKNOWLEDGED")
    staged = response_json(await world.client.post(world.path + "/draft-orders", json={"orderset": "pe"}), 201)
    cta, = [draft for draft in staged["order_drafts"] if draft["order_key"] == "cta_pe"]
    assert (cta["status"], cta["intent"]) == ("draft", "proposal")
    assert {"system": cta["system"], "code": cta["code"]} == LOINC_CTA
    cautions = " ".join(cta["cautions"])
    assert "iv emergency contrast-allergy premedication protocol" in cautions.lower() and "V/Q" in cautions
    assert not FORBIDDEN_PREMEDICATION.search(json.dumps(staged))

    instruction_id = "instr.go_to_ed_now"
    slots = {
        "nearest_er_name": "Lakeside Memorial Emergency Department",
        "nearest_er_address": "100 Synthetic Medical Plaza, Chicago, IL 60699",
    }
    instruction_text = (
        "If you called 911, follow paramedics. Otherwise, your doctor wants you to go to your nearest emergency room "
        f"({slots['nearest_er_name']}, {slots['nearest_er_address']}) now. Do not drive yourself. "
        "If you feel worse, call 911."
    )
    subject = digest(cta)
    instruction = staged["instruction_approval_request"]
    assert instruction == {
        "target_id": instruction_id, "gate_type": "patient_instruction", "summary": instruction_text,
        "subject_hash": digest({
            "item_id": instruction_id, "locale": "en", "rendered_text": instruction_text,
            "slots": slots, "discloses_result": False,
        }),
    }
    assert subject != instruction["subject_hash"]
    request, = [message for message in world.posts if message["type"] == "approval_request"]
    assert request["body"] == instruction
    assert {message["type"] for message in world.posts} == {"order_draft", "approval_request"}
    assert len(world.writes) == len(staged["order_drafts"])
    assert all((row["status"], row["intent"]) == ("draft", "proposal") for row in world.writes)

    activate = world.path + "/orders/activate"
    instruction_approval = world.approval(instruction_id, instruction["subject_hash"], gate="patient_instruction")
    wrong_gate = await world.client.post(activate, json=instruction_approval | {
        "target_id": "cta_pe", "subject_hash": subject,
    })
    assert response_json(wrong_gate, 403)["error"]["code"] == "NOT_PERMITTED"

    action = world.approval("cta_pe", subject)
    stale_hash = ("0" if subject[0] != "0" else "1") + subject[1:]
    stale = await world.client.post(activate, json=action | {"subject_hash": stale_hash})
    assert response_json(stale, 409)["error"]["code"] == "SUBJECT_CHANGED"
    assert all(row["status"] == "draft" for row in world.writes)

    async with httpx.AsyncClient(transport=httpx.MockTransport(world.fhir), base_url="http://ehr") as hapi:
        draft = await read_hapi_version(hapi, cta["fhir_draft_ref"])
        assert_cta_fhir(draft, "draft", "proposal")
        world.bad_readback = True
        bad = await world.client.post(activate, json=action)
        assert bad.status_code == 503, bad.text
        world.bad_readback = False

        reads_before = len(world.reads)
        receipt = response_json(await world.client.post(activate, json=action))
        ref = receipt["fhir_version_ref"]
        assert ref != cta["fhir_draft_ref"]
        assert ref.split("/_history/")[0] in world.reads[reads_before:]
        order = await read_hapi_version(hapi, ref)
        assert_cta_fhir(order, "active", "order")
        assert order["basedOn"] == [{"reference": cta["fhir_draft_ref"]}]
        for retry in (action, world.approval("cta_pe", subject)):
            assert response_json(await world.client.post(activate, json=retry)) == receipt
            assert await read_hapi_version(hapi, ref) == order
        assert await read_hapi_version(hapi, cta["fhir_draft_ref"]) == draft
    assert [row["id"] for row in world.writes if row["status"] == "active"] == [order["id"]]


async def test_role_websocket_acts_on_signed_order_approval_and_ignores_instruction_approval(
    world, monkeypatch,
):
    staged = response_json(await world.client.post(world.path + "/draft-orders", json={"orderset": "pe"}), 201)
    cta, = [draft for draft in staged["order_drafts"] if draft["order_key"] == "cta_pe"]
    instruction = staged["instruction_approval_request"]
    approval = world.approval(instruction["target_id"], instruction["subject_hash"], gate="patient_instruction")
    instruction_envelope = world.posts.pop()
    assert instruction_envelope["message_id"] == approval["approval_id"]
    acknowledgment = {key: val for key, val in instruction_envelope.items() if key != "signature"}
    acknowledgment.update(
        message_id=str(uuid4()), idempotency_key=str(uuid4()), nonce=generate_nonce(),
        created_at=datetime.now(UTC).isoformat(), type="status",
        body={
            "code": "acknowledged", "actor_display": "Dr. A", "actor_credential": "MD",
            "target_message_id": str(uuid4()),
        },
    )
    world.posts.append(sign_envelope(acknowledgment, world.issuer))

    agent, = [
        participant for participant in world.thread["participants"]
        if participant["participant_id"] == "provider-agent"
    ]
    token = world.token(agent)
    monkeypatch.setenv("PROVIDER_AGENT_TOKEN", token)
    finished = asyncio.Event()

    class Socket:
        async def send(self, frame):
            assert json.loads(frame) == {"type": "auth", "token": token}

        async def __aiter__(self):
            yield json.dumps({"type": "authenticated"})
            event = {"type": "message_accepted", "thread_id": world.thread["thread_id"]}
            world.posts.append(instruction_envelope)
            yield json.dumps(event | {"envelope": instruction_envelope})
            assert all(row["status"] == "draft" for row in world.writes)
            world.approval("cta_pe", digest(cta))
            frame = json.dumps(event | {"envelope": world.posts[-1]})
            yield frame
            yield frame
            finished.set()
            await asyncio.Future()

    @asynccontextmanager
    async def connect(url, *, open_timeout):
        assert urlsplit(url).path == "/v1/ws/role"
        yield Socket()

    monkeypatch.setattr("hilum.sdk.py.client.connect", connect)
    async with world.app.router.lifespan_context(world.app):
        async with asyncio.timeout(2):
            await finished.wait()
    order, = [row for row in world.writes if row["status"] == "active"]
    assert_cta_fhir(order, "active", "order")
    assert order["basedOn"] == [{"reference": cta["fhir_draft_ref"]}]
