import asyncio
import json
from uuid import uuid4

import pytest

from hilum.agents.provider.app import activate_event
from hilum.agents.provider.settings import COPY, ER, ORDERSETS, ProviderError
from hilum.llm.jcs import sha256_jcs
from hilum.sdk.py import sign_envelope


async def stage(w, name="pe", **extra):
    return await w.client.post(w.path + "/draft-orders", json={"orderset": name, **extra})


async def activate(w, action):
    return await w.client.post(w.path + "/orders/activate", json=action)


async def test_orders_draft_approval_activation_and_retry(world):
    w = world
    result = await stage(w)
    assert result.status_code == 201, result.text
    first = result.json()
    draft, consult = first["order_drafts"]
    assert consult["order_key"] == "anticoagulation_consult"
    assert draft["cautions"] == [COPY["order_cautions"][k] for k in ("cta_pe", "contrast_premedication")]
    assert [m["type"] for m in w.posts] == ["order_draft", "order_draft", "approval_request"]
    assert (await stage(w, client_request_id=str(uuid4()))).json() == first and len(w.posts) == 3 and len(w.writes) == 2
    slots = dict(nearest_er_name=ER["name"], nearest_er_address=ER["address"])
    instruction = dict(item_id="instr.go_to_ed_now", locale="en", slots=slots, discloses_result=False,
        rendered_text=COPY["items"]["instr.go_to_ed_now"]["instruction"].format(**slots))
    approval = first["instruction_approval_request"]
    assert approval["subject_hash"] == sha256_jcs(instruction)
    assert approval["summary"] == instruction["rendered_text"] and approval["gate_type"] == "patient_instruction"
    assert all(r["intent"] == "proposal" and r["status"] == "draft" for r in w.writes)

    subject = sha256_jcs(draft)
    action = w.approval("cta_pe", subject)
    wrong = await activate(w, action | {"subject_hash": "a"*64})
    assert wrong.status_code == 409 and wrong.json()["error"]["code"] == "SUBJECT_CHANGED"
    assert (await activate(w, action | {"approval_id": str(uuid4())})).status_code == 403
    assert (await activate(w, w.approval("cta_pe", subject, gate="patient_instruction"))).status_code == 403
    assert len(w.writes) == 2
    first, dup = await asyncio.gather(activate(w, action), activate(w, action))
    assert first.status_code == 200, first.text
    active = w.writes[-1]
    ref = first.json()["fhir_version_ref"]
    assert ref == f"ServiceRequest/{active['id']}/_history/1"
    assert w.reads[-1] == ref.split("/_history/")[0]
    assert active["subject"]["reference"] == w.thread["patient_ref"]
    assert active["code"]["coding"] == [{"system": "http://loinc.org", "code": "79077-4"}]
    assert active["status"] == "active" and active["intent"] == "order"
    assert active["basedOn"] == [{"reference": draft["fhir_draft_ref"]}]
    assert dup.json() == first.json() == (await activate(w, w.approval("cta_pe", subject))).json()
    assert len(w.writes) == 3 and all(s not in json.dumps(w.writes).lower() for s in ("prednisone", "8640", "13-hour"))
    await w.audit()


async def test_activation_recovers_after_failed_readback(world):
    w = world
    draft = (await stage(w)).json()["order_drafts"][0]
    action = w.approval("cta_pe", sha256_jcs(draft))
    w.bad_readback = True
    bad = await activate(w, action)
    assert bad.status_code == 503 and not w.service.orders.activations
    w.bad_readback = False
    ok = await activate(w, action)
    assert ok.status_code == 200 and len(w.writes) == 3


async def test_changed_latest_subject_and_event_requires_verified_clinician(world):
    w = world
    draft = (await stage(w)).json()["order_drafts"][0]
    action = w.approval("cta_pe", sha256_jcs(draft))
    msg = w.posts[-1]
    async with w.service.session(w.token()) as relay:
        # Non-LIP credential in explicit identity must be rejected even on relay-signed approvals.
        bad_ack = {k: v for k, v in msg.items() if k != "signature"}
        bad_ack.update(type="status", message_id=str(uuid4()), body=dict(code="acknowledged",
                       actor_display="Nurse B", actor_credential="RN", target_message_id=str(uuid4())))
        w.posts.append(sign_envelope(bad_ack, w.issuer))
        with pytest.raises(ProviderError, match="Clinical thread access"):
            await activate_event(w.service, relay, w.thread, msg)
        w.posts.pop()
        # Relay-signed human LIP approval activates idempotently over WS without requiring a prior ack.
        await activate_event(w.service, relay, w.thread, msg)
        await activate_event(w.service, relay, w.thread, msg)
    assert len(w.writes) == 3
    replacement = {k: v for k, v in w.posts[0].items() if k != "signature"}
    replacement.update(message_id=str(uuid4()), body=draft | {"priority": "routine"})
    w.posts.append(replacement)
    stale = await activate(w, action)
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "SUBJECT_CHANGED"


@pytest.mark.parametrize("case,name,accession,scenario", [
    ("b", "critical_pe", "SYN-ACC-B001", "critical.two-party"),
    ("c", "adrenal_incidentaloma", "SYN-ACC-C001", "followup.incidental")])
async def test_other_ordersets(world, case, name, accession, scenario):
    w = world
    w.thread.update(scenario_id=scenario, accession=accession, patient_ref="Patient/syn-patient-case" + case)
    wrong = await stage(w, "pe")
    assert wrong.status_code == 409
    result = await stage(w, name)
    assert result.status_code == 201, result.text
    assert {r["order_key"] for r in result.json()["order_drafts"]} == {o["order_key"] for o in ORDERSETS[name]["orders"]}
    assert all(r["subject"]["reference"] == w.thread["patient_ref"] for r in w.writes)
    assert result.json()["instruction_approval_request"] is None


async def test_stream_authorized_frames(world):
    w = world
    asker = await w.client.post(w.path + "/ask", json=dict(question=COPY["judge_presets"]["Imaging"], client_request_id="one"))
    assert asker.status_code == 200
    path = w.path + "/traces"
    scope = dict(type="http", asgi={"version": "3.0", "spec_version": "2.3"}, http_version="1.1",
                 method="GET", scheme="http", path=path, raw_path=path.encode(), root_path="", query_string=b"stream=1",
                 headers=[(b"authorization", ("Bearer " + w.token()).encode())], client=("local", 80), server=("api", 80))
    frames, complete = [], asyncio.Event()
    async def receive():
        await complete.wait()
        return {"type": "http.disconnect"}
    async def send(frame):
        frames.append(frame)
        if frame["type"] == "http.response.start":
            assert frame["status"] == 200
            headers = dict(frame["headers"])
            assert headers[b"content-type"].startswith(b"text/event-stream")
            assert headers[b"x-accel-buffering"] == b"no" and headers[b"cache-control"] == b"no-cache"
        kids = {json.loads(f["body"][6:])["kid"] for f in frames if f.get("body", b"").startswith(b"data: ")}
        if kids >= {w.rad.kid, w.service.gate.kid}:
            complete.set()
    async with asyncio.timeout(1):
        await w.app(scope, receive, send)
    assert complete.is_set()
    assert b'"grounding_gate":"UNLOCKED"' in b"".join(f.get("body", b"") for f in frames)


async def test_changed_allergy_blocks_pe_order(world):
    world.resources["AllergyIntolerance/syn-allergy-contrast"]["clinicalStatus"]["coding"][0]["code"] = "inactive"
    result = await stage(world)
    assert result.status_code == 409 and result.json()["error"]["code"] == "PREREQUISITE_UNVERIFIED"
    assert not world.writes and not world.posts


async def test_unreachable_hapi_blocks_absence_dependent_cta(world):
    world.offline = True
    result = await stage(world)
    assert result.status_code == 409 and result.json()["error"]["code"] == "PREREQUISITE_UNVERIFIED"
    assert world.posts == []


async def test_seed_draft_refs_for_offline_critical_orders(world):
    w = world
    w.thread.update(scenario_id="critical.two-party", accession="SYN-ACC-B001", patient_ref="Patient/syn-patient-caseb")
    w.offline = True
    first, duplicate = await stage(w, "critical_pe"), await stage(w, "critical_pe")
    assert first.status_code == 201 and first.json() == duplicate.json()
    assert all(d["fhir_draft_ref"].startswith("ServiceRequest/syn-") for d in first.json()["order_drafts"])
    assert len(w.posts) == 2 and not w.writes


async def test_pe_provisional_write_is_never_activated_in_live_hapi(world):
    import httpx
    w = world
    async def no_write(req):
        if req.method == "POST":
            raise httpx.ConnectError("draft write offline", request=req)
        return await w.fhir(req)
    async with httpx.AsyncClient(transport=httpx.MockTransport(no_write)) as flaky:
        original = w.service.http
        w.service.http = flaky
        try:
            response = await stage(w)
        finally:
            w.service.http = original
    assert response.status_code == 201, response.text
    draft = response.json()["order_drafts"][0]
    assert draft["fhir_draft_ref"].startswith("ServiceRequest/syn-")
    action = w.approval("cta_pe", sha256_jcs(draft))
    action.pop("target_id")
    denied = await activate(w, action)
    assert denied.status_code == 503 and w.writes == []


async def test_activation_accepts_hapi_stripped_based_on_reference_and_rejects_wrong_id(world):
    from hilum.agents.provider.orders import check_resource

    expected = {
        "resourceType": "ServiceRequest",
        "status": "active",
        "intent": "order",
        "basedOn": [{"reference": "ServiceRequest/1043/_history/1"}],
    }
    stripped = {**expected, "basedOn": [{"reference": "ServiceRequest/1043"}]}
    wrong = {**expected, "basedOn": [{"reference": "ServiceRequest/9999"}]}
    check_resource(expected, expected)
    check_resource(stripped, expected)
    with pytest.raises(ValueError, match="HAPI order content mismatch"):
        check_resource(wrong, expected)


async def test_activate_rejects_draft_modified_to_history_v2_in_hapi(world):
    w = world
    staged = (await stage(w)).json()
    draft = staged["order_drafts"][0]
    action = w.approval("cta_pe", sha256_jcs(draft))
    logical = draft["fhir_draft_ref"].partition("/_history/")[0]
    v2 = {**w.resources[logical], "priority": "routine", "meta": {"versionId": "2"}}
    w.resources[logical] = w.resources[f"{logical}/_history/2"] = v2

    denied = await activate(w, action)
    assert denied.status_code == 409, denied.text
    assert denied.json()["error"]["code"] == "SUBJECT_CHANGED"
    assert len(w.writes) == 2 and all(r["status"] == "draft" for r in w.writes)
    assert not w.service.orders.activations


@pytest.mark.parametrize("revoked_version", ["1", "2"])
async def test_activate_rejects_draft_cancelled_revoked_in_hapi(world, revoked_version):
    w = world
    staged = (await stage(w)).json()
    draft = staged["order_drafts"][0]
    action = w.approval("cta_pe", sha256_jcs(draft))
    logical = draft["fhir_draft_ref"].partition("/_history/")[0]
    revoked = {**w.resources[logical], "status": "revoked", "meta": {"versionId": revoked_version}}
    w.resources[logical] = w.resources[f"{logical}/_history/{revoked_version}"] = revoked

    denied = await activate(w, action)
    assert denied.status_code == 409, denied.text
    assert denied.json()["error"]["code"] == "SUBJECT_CHANGED"
    assert len(w.writes) == 2 and all(r["status"] == "draft" for r in w.writes)
    assert not w.service.orders.activations


async def test_activate_succeeds_when_live_head_matches_approved_draft_v1(world):
    w = world
    staged = (await stage(w)).json()
    draft = staged["order_drafts"][0]
    action = w.approval("cta_pe", sha256_jcs(draft))
    logical = draft["fhir_draft_ref"].partition("/_history/")[0]
    w.reads.clear()

    ok = await activate(w, action)
    assert ok.status_code == 200, ok.text
    assert logical in w.reads
    active = w.writes[-1]
    assert ok.json()["fhir_version_ref"] == f"ServiceRequest/{active['id']}/_history/1"
    assert active["status"] == "active" and active["intent"] == "order"
    assert active["basedOn"] == [{"reference": draft["fhir_draft_ref"]}]
    assert len(w.writes) == 3
