import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest

from hilum.agents.provider.app import activate_event
from hilum.agents.provider.relay import AUDIENCE, SENDER, draft_for
from hilum.agents.runner import ClinicalGroundingGate, count_autonomous_hops
from hilum.llm import LLMProviderError, LLMResponse, LLMRouter
from hilum.llm.jcs import sha256_jcs
from hilum.sdk.py import HilumClient, generate_nonce, sign_envelope, verify_envelope_or_raise
from .conftest import AUTHN, HUMAN, RAD


def case(w, letter):
    w.thread.update(patient_ref=f"Patient/syn-patient-case{letter}", scenario_id="followup.incidental",
                    accession="SYN-ACC-C001" if letter == "c" else "SYN-ACC-D002", category=3 if letter == "c" else 2)


def accepted(w, kind, body, *, sender=HUMAN, parent=None):
    data = dict(contract_version="1.1.0", thread_id=w.thread["thread_id"], message_id=str(uuid4()),
                type=kind, sender=sender, authn=AUTHN, visibility=AUDIENCE, nonce=generate_nonce(),
                sequence=1 + sum(m["sender"] == sender for m in w.posts), created_at=datetime.now(UTC).isoformat(),
                idempotency_key=str(uuid4()), body=body)
    if parent:
        data["in_reply_to"] = parent["message_id"]
    msg = sign_envelope(data, w.issuer)
    w.posts.append(msg)
    return msg


async def rad_reply(w, parent, key, *, answer=False):
    context = [{"label": "to:ordering_provider", "fhir_refs": ["Observation/syn-obs-c-egfr"]}]
    if answer:
        body = dict(text=key, answered_by="agent_proposed", context_items=context)
    else:
        body = dict(summary="Selected protocol for provider review.", proposal_type="protocol_recommendation",
                    details={"recommended_order_key": key}, context_items=context)
    draft = draft_for("answer" if answer else "proposal", body, parent["message_id"])
    gate = ClinicalGroundingGate(w.rad.private_jwk(), w.rad.kid, trace_recorder=w.service.traces,
                                 fhir_verifier=w.resources.__getitem__)
    result = await gate.verify_and_sign(draft, thread_id=w.thread["thread_id"], sender=RAD, authn=AUTHN,
                                        sequence=1 + sum(m["sender"] == RAD for m in w.posts), nonce=generate_nonce())
    assert result.unlocked
    w.posts.append(result.signed_envelope)
    return w.posts[-1]


@pytest.fixture
def flow(world, monkeypatch):
    w = world
    case(w, "c")
    w.replies = False
    w.requests = []

    async def complete(req):
        w.requests.append(req)
        return LLMResponse(f"Model turn {len(w.requests)}: " + (
            "The verified direct line is 555-0198." if "555-0198" in req.messages[1].content else
            "Please review the follow-up protocol."), [], "openai", "gpt-6.2-sol", 1, {})

    async def relay(req):
        if req.url.path == "/v1/human/actions":
            action = json.loads(req.content)
            assert req.headers["authorization"] == "Bearer " + user_token
            parent = next((m for m in w.posts if m["message_id"] == action.get("in_reply_to")), None)
            msg = accepted(w, action["type"], action["body"], parent=parent)
            return httpx.Response(202, json={"message_id": msg["message_id"]})
        return await w.relay(req)

    user_token = w.client.headers["authorization"].split()[1]
    monkeypatch.setattr(w.service.router, "provider", "openai", raising=False)
    monkeypatch.setattr(w.service.router, "complete", complete)
    w.service.transport = httpx.MockTransport(relay)
    return w


@pytest.mark.parametrize("only", [None, ["adrenal_mri_chemical_shift"], ["pancreatic_cyst_mrcp_6m"]])
async def test_default_and_selective_catalog(flow, only):
    w = flow
    result = await w.client.post(w.path + "/draft-orders", json={"orderset": "adrenal_incidentaloma", "only": only})
    assert result.status_code == 201, result.text
    expected = only or ["adrenal_mri_or_ct_followup", "plasma_metanephrines", "serum_aldosterone"]
    assert [r["order_key"] for r in result.json()["order_drafts"]] == expected
    assert len(w.writes) == len(expected)
    before = len(w.writes), len(w.posts)
    bad = await w.client.post(w.path + "/draft-orders", json={
        "orderset": "adrenal_incidentaloma", "only": ["adrenal_ct_washout", "missing"]})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "UNKNOWN_ORDER_KEY"
    assert (len(w.writes), len(w.posts)) == before


@pytest.mark.parametrize("offline", [True, False])
async def test_outside_reports_and_callback_bindings_are_thread_scoped(flow, offline):
    w = flow
    w.offline = offline
    ctx = (await w.client.get(w.path + "/context")).json()
    contact, = [c for c in ctx["claims"] if c["template"] == "ordering_provider_callback"]
    assert contact["fields"]["callback_phone"] == "555-0142"
    case(w, "d")

    async def reports():
        response = await w.client.get(w.path + "/context")
        assert response.status_code == 200, response.text
        claims = response.json()["claims"]
        row, = [c for c in claims if c["template"] == "ordering_provider_callback"]
        assert row["fields"]["callback_phone"] == "555-0198" and "555-0142" not in response.text
        assert {"CareTeam/syn-careteam-cased", "PractitionerRole/syn-pr-role-d-onc"} <= set(row["fhir_refs"])
        return {r for c in claims if c["template"] == "outside_report" and c["status"] == "verified"
                for r in c["fhir_refs"]}

    assert not await reports()
    select = {"thread_id": w.thread["thread_id"], "scenario_variant": "3A"}
    assert (await w.client.post("/pr/v1/demo/scenario-variant", json=select)).status_code == 200
    expected = {"DiagnosticReport/syn-dr-d-outside-onc", "DocumentReference/syn-doc-d-outside-onc"}
    assert await reports() == expected
    w.thread["thread_id"] = str(uuid4())
    assert not await reports()
    accepted(w, "question", dict(text="Review prior records.", context_items=[dict(label="variant:3A", fhir_refs=[])]))
    assert await reports() == expected
    select.update(thread_id=w.thread["thread_id"], scenario_variant="3B")
    assert (await w.client.post("/pr/v1/demo/scenario-variant", json=select)).status_code == 200
    assert not await reports()


async def test_report_to_approval_and_preclosure_handoff_via_role_feed(flow, monkeypatch):
    w = flow
    root = accepted(w, "status", {"code": "report_signed"}, sender={**RAD, "actor_type": "human"})
    done = asyncio.Event()
    snapshots = []

    async def subscribe(self):
        yield {"type": "authenticated"}
        card = w.posts[-1]
        snapshots.append(card)
        reply = accepted(w, "answer", {"text": card["body"]["details"]["option_a"]}, parent=card)
        event = {"type": "message_accepted", "thread_id": w.thread["thread_id"]}
        yield {**event, "envelope": reply}
        question = w.posts[-1]
        snapshots.append(question)
        rad = await rad_reply(w, question, "adrenal_mri_chemical_shift")
        yield {**event, "envelope": rad}
        yield {**event, "envelope": rad}
        sign = w.posts[-1]
        snapshots.append(sign)
        key = sign["body"]["details"]["recommended_order_key"]
        draft, = [m for m in w.posts if m["type"] == "order_draft"]
        assert all(r["status"] == "draft" for r in w.writes)
        sig = w.approval(key, sha256_jcs(draft["body"]))
        approval = w.posts[-1]
        yield {**event, "envelope": approval}
        snapshots.append(w.posts[-1])
        assert w.service.orders.activations[(w.thread["thread_id"], sig["approval_id"], sig["subject_hash"])]
        w.thread["state"] = "CLOSED"
        yield {**event, "envelope": approval}
        done.set()
        await asyncio.Future()

    monkeypatch.setattr(HilumClient, "subscribe_role", subscribe)
    monkeypatch.setenv("PROVIDER_AGENT_TOKEN", w.token(SENDER))
    async with w.app.router.lifespan_context(w.app):
        async with asyncio.timeout(3):
            await done.wait()
    card, question, sign, handoff = snapshots
    assert card["in_reply_to"] == root["message_id"]
    details = card["body"]["details"]
    assert (details["prompt_kind"], details["option_a"], details["option_b"], details["option_c"]) == (
        "incidental_provider", "Not sure which protocol -- check with Radiology",
        "Stage non-contrast adrenal MRI directly", "Stage 12-month non-contrast CT")
    assert question["type"] == "question" and question["body"]["context_items"][0]["label"] == "to:radiologist"
    assert question["in_reply_to"] == w.posts[2]["message_id"]
    assert w.posts[2]["body"] == {"text": details["option_a"]}
    assert sign["body"]["details"]["option_a"] == "Sign Order"
    assert sign["body"]["details"]["prompt_kind"] == "provider_sign_recommended_order"
    assert sign["body"]["details"]["subject_hash"] == next(m["body"]["subject_hash"] for m in w.posts if m["type"] == "approval")
    assert handoff["body"]["context_items"][0]["label"] == "to:care_navigator"
    assert handoff["body"]["details"]["policy_preset"] == "ACR"
    assert [r["status"] for r in w.writes] == ["draft", "active"]
    assert len(w.requests) == 4
    for i, (req, msg) in enumerate(zip(w.requests, snapshots, strict=True), 1):
        assert req.model == "gpt-6.2-sol" and req.reasoning_effort == "low" and req.service_tier == "priority"
        assert f"Model turn {i}:" in (msg["body"].get("summary") or msg["body"]["text"])
        assert msg["visibility"] == AUDIENCE
    consult_facts = w.requests[1].messages[-1].content.lower()
    assert all(term in consult_facts for term in ("iohexol", "54", "claustrophobia", "2024", "tolerated",
                                                 "maternal", "genetic", "not previously performed"))
    await w.audit()


async def test_manual_mrcp_consult_and_approved_scheduling(flow):
    w = flow
    key = "pancreatic_cyst_mrcp_6m"  # gitleaks:allow public orderset identifier
    res = await w.client.post(w.path + "/consult-radiology", json={"topic": "pancreatic_cyst"})
    assert res.status_code == 200, res.text
    question = res.json()
    assert count_autonomous_hops(w.posts, question["message_id"]) == 1
    assert "topic:pancreatic_cyst" in [i["label"] for i in question["body"]["context_items"]]
    reply = await rad_reply(w, question, key, answer=True)
    async with w.service.session(w.token(SENDER)) as relay:
        await activate_event(w.service, relay, w.thread, reply)
    draft, = [m["body"] for m in w.posts if m["type"] == "order_draft"]
    assert draft["order_key"] == key
    assert (await w.client.post(w.path + "/request-scheduling")).status_code == 409
    approval = w.approval(key, sha256_jcs(draft))
    result = await w.client.post(w.path + "/request-scheduling", json={"policy_preset": "NY",
                                                                       "approval_id": approval["approval_id"]})
    assert result.status_code == 200, result.text
    assert w.posts[-1]["body"]["details"]["policy_preset"] == "NY"
    assert w.posts[-1]["in_reply_to"] == approval["approval_id"]
    change = await w.client.post(w.path + "/request-scheduling", json={"policy_preset": "TX"})
    assert change.json() == result.json()
    assert w.posts[-2]["sender"] == HUMAN and w.posts[-2]["in_reply_to"] == approval["approval_id"]
    assert w.posts[-1]["in_reply_to"] == w.posts[-2]["message_id"] and w.posts[-1]["body"]["details"]["policy_preset"] == "TX"
    count = len(w.posts)
    assert (await w.client.post(w.path + "/request-scheduling", json={"policy_preset": "TX"})).json() == result.json()
    assert len(w.posts) == count and len(w.writes) == 2
    await w.audit()


@pytest.mark.parametrize("mode,milestone", [("aware_no_call", "+3h"), ("available_now", "+6h"),
                                             ("callback_window", "+3h")])
async def test_referrer_modes_and_timed_outcomes(flow, mode, milestone):
    w = flow
    case(w, "d")
    w.thread["context_items"] = [dict(label="variant:3B", fhir_refs=[])]
    manual = await w.client.post(w.path + "/referrer-response", json={"mode": mode})
    assert manual.status_code == 200, manual.text
    system = dict(role="relay", actor_type="system", participant_id="relay")
    reminder = accepted(w, "status", dict(code="reminder", note=f"milestone:{milestone}|outcome:{mode} -- Simulated elapsed"),
                        sender=system)
    async with w.service.session(w.token(SENDER)) as relay:
        timed = await activate_event(w.service, relay, w.thread, reminder)
        assert await activate_event(w.service, relay, w.thread, reminder) == timed
        for variant in ("3A", None):
            w.thread["context_items"] = [dict(label=f"variant:{variant}", fhir_refs=[])]
            # A different thread must not inherit the previous thread's tag or response.
            if variant is None:
                w.thread["thread_id"] = str(uuid4())
                w.posts.clear()
            msg = accepted(w, "status", reminder["body"], sender=system)
            assert await activate_event(w.service, relay, w.thread, msg) is None
    assert len(w.requests) == 2 and timed["in_reply_to"] == reminder["message_id"]
    assert milestone in w.requests[1].messages[-1].content
    expected = {"aware_no_call": ("awareness", "afternoon", "disease extent"),
                "available_now": ("available now", "direct phone"), "callback_window": ("1:00-3:00 PM CT",)}
    for req in w.requests:
        assert all(term in req.messages[0].content for term in expected[mode])
    for msg in (manual.json(), timed):
        verify_envelope_or_raise(msg, w.service.public_key)
        item = msg["body"]["context_items"][0]
        assert item["label"] == "to:radiologist" and "PractitionerRole/syn-pr-role-d-onc" in item["fhir_refs"]
        details = msg["body"]["details"]
        assert details["outcome"] == mode and details["callback_phone"] == "555-0198"
        assert "Leonard" in details["patient_name"] and details["patient_mrn"] == "SYN-MRN-000004"
        if mode == "callback_window":
            assert details["callback_window"] == "1:00-3:00 PM CT"


@pytest.mark.parametrize("depth", [5, 6])
async def test_sixth_hop_allowed_seventh_halted_before_generation_or_staging(flow, depth):
    w = flow
    parent = accepted(w, "question", {"text": "Protocol review"})
    for _ in range(depth):
        parent = await rad_reply(w, parent, "adrenal_mri_chemical_shift")
    async with w.service.session(w.token(SENDER)) as relay:
        msg = await activate_event(w.service, relay, w.thread, parent)
        assert await activate_event(w.service, relay, w.thread, parent) == msg
    if depth == 5:
        assert count_autonomous_hops(w.posts, msg["message_id"]) == 6 and len(w.writes) == len(w.requests) == 1
    else:
        assert not w.requests and not w.writes and msg["body"]["code"] == "agent_degraded"
        assert msg["body"]["target_message_id"] == parent["message_id"]
    await w.audit()


async def test_fail_closed_on_model_failure_chart_change_or_tampered_peer(flow, monkeypatch):
    w = flow
    root = accepted(w, "status", {"code": "report_signed"}, sender={**RAD, "actor_type": "human"})
    complete = w.service.router.complete

    async def unavailable(req):
        raise LLMProviderError("unavailable")

    monkeypatch.setattr(w.service.router, "complete", unavailable)
    result = await w.client.post(w.path + "/incidental-review")
    assert result.status_code == 503 and result.json()["error"]["code"] == "LLM_UNAVAILABLE"
    assert w.posts == [root]

    async def changed(req):
        w.resources["Observation/syn-obs-c-egfr"]["valueQuantity"]["value"] = 22
        return await complete(req)

    monkeypatch.setattr(w.service.router, "complete", changed)
    result = await w.client.post(w.path + "/incidental-review")
    assert result.status_code == 503 and result.json()["error"]["code"] == "GROUNDING_REFUSED"
    assert w.posts == [root]
    monkeypatch.setattr(w.service.router, "complete", complete)
    result = await w.client.post(w.path + "/incidental-review")
    assert result.status_code == 200, result.text
    peer = await rad_reply(w, result.json(), "adrenal_mri_chemical_shift")
    peer["body"]["details"]["recommended_order_key"] = "adrenal_ct_washout"
    async with w.service.session(w.token(SENDER)) as relay:
        with pytest.raises(ValueError):
            await activate_event(w.service, relay, w.thread, peer)
    assert not w.writes


async def test_anthropic_only_router_with_synthetic_transport(flow, monkeypatch):
    w = flow
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("LIVE_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("LIVE_LLM_MODEL", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "anthropic")
    response_text = "Corinne's contrast reaction and renal function warrant protocol review."

    async def messages(request):
        body = json.loads(request.content)
        assert body["model"] == "claude-sonnet-4-6" and "Iohexol" in str(body["messages"])
        return httpx.Response(200, json=dict(content=[dict(type="text", text=response_text)],
                                             model=body["model"], stop_reason="end_turn", usage={}))

    async with httpx.AsyncClient(transport=httpx.MockTransport(messages)) as http:
        w.service.router = LLMRouter(mode="live", http_client=http)
        result = await w.client.post(w.path + "/incidental-review")
    assert result.status_code == 200 and result.json()["body"]["summary"] == response_text
    await w.audit()


async def test_request_scheduling_emits_policy_label_and_persists_preapproval_preset(flow):
    w = flow
    key = "adrenal_mri_chemical_shift"
    pre = await w.client.post(w.path + "/request-scheduling", json={"policy_preset": "NY"})
    assert pre.status_code == 409 and pre.json()["error"]["code"] == "APPROVAL_REQUIRED"
    staged = await w.client.post(w.path + "/draft-orders", json={"orderset": "adrenal_incidentaloma", "only": [key]})
    assert staged.status_code == 201, staged.text
    draft = staged.json()["order_drafts"][0]
    w.approval(key, sha256_jcs(draft))
    approval = w.posts[-1]
    async with w.service.session(w.token(SENDER)) as relay:
        await activate_event(w.service, relay, w.thread, approval)
    handoff = w.posts[-1]
    assert handoff["type"] == "proposal" and handoff["body"]["proposal_type"] == "request_scheduling"
    assert handoff["body"]["details"]["policy_preset"] == "NY"
    labels = [item["label"] for item in handoff["body"]["context_items"]]
    assert "to:care_navigator" in labels and "policy:NY" in labels
    await w.audit()


async def test_activation_persisted_before_scheduling_llm_receipt(flow, monkeypatch):
    w = flow
    key = "adrenal_mri_chemical_shift"
    staged = await w.client.post(w.path + "/draft-orders", json={"orderset": "adrenal_incidentaloma", "only": [key]})
    assert staged.status_code == 201, staged.text
    draft = staged.json()["order_drafts"][0]
    digest = sha256_jcs(draft)
    w.approval(key, digest)
    approval = w.posts[-1]
    seen_activated_during_llm = []
    orig_complete = w.service.router.complete

    async def spy_complete(req):
        seen_activated_during_llm.append((w.thread["thread_id"], key, digest) in w.service.orders.activations)
        return await orig_complete(req)

    monkeypatch.setattr(w.service.router, "complete", spy_complete)
    async with w.service.session(w.token(SENDER)) as relay:
        await activate_event(w.service, relay, w.thread, approval)
    assert seen_activated_during_llm == [True]
    await w.audit()


async def test_snooze_reminder_auto_cancelled_after_referrer_response(flow):
    w = flow
    case(w, "d")
    w.thread["context_items"] = [dict(label="variant:3B", fhir_refs=[])]
    res = await w.client.post(w.path + "/referrer-response", json={"mode": "available_now"})
    assert res.status_code == 200, res.text
    assert len(w.requests) == 1
    system = dict(role="relay", actor_type="system", participant_id="hilum-relay")
    snooze = accepted(w, "status", dict(code="reminder", note="milestone:+5m_snooze -- Simulated +5 min snooze elapsed"),
                      sender=system)
    async with w.service.session(w.token(SENDER)) as relay:
        assert await activate_event(w.service, relay, w.thread, snooze) is None
        assert await activate_event(w.service, relay, w.thread, snooze) is None
    assert len(w.requests) == 1
    traces = [r for r in await w.service.traces.list_for_thread(w.thread["thread_id"])
              if r.tool_name == "snooze_cancelled" and r.in_reply_to == snooze["message_id"]]
    assert len(traces) == 1 and traces[0].status == "OK" and traces[0].model == "deterministic"


async def test_callback_phone_deterministic_append_and_general_phone_guard(flow, monkeypatch):
    w = flow
    case(w, "d")
    w.thread["context_items"] = [dict(label="variant:3B", fhir_refs=[])]

    async def omit_phone(req):
        w.requests.append(req)
        return LLMResponse("Dr. Rostova is available now on the verified direct line.", [], "openai", "gpt-6.2-sol", 12, {})

    monkeypatch.setattr(w.service.router, "complete", omit_phone)
    ok = await w.client.post(w.path + "/referrer-response", json={"mode": "available_now"})
    assert ok.status_code == 200, ok.text
    envelope = ok.json()
    assert "555-0198" in envelope["body"]["summary"]
    verify_envelope_or_raise(envelope, w.service.public_key)

    for bad_text in ("Call Dr. Rostova at 312-867-5309.", "Call Dr. Rostova at 555-9999."):
        async def bad_phone(req, reply=bad_text):
            return LLMResponse(reply, [], "openai", "gpt-6.2-sol", 8, {})

        monkeypatch.setattr(w.service.router, "complete", bad_phone)
        err = await w.client.post(w.path + "/referrer-response", json={"mode": "available_now"})
        assert err.status_code == 503 and err.json()["error"]["code"] == "CONTACT_UNVERIFIED"
    await w.audit()


async def test_callback_window_read_from_seeded_practitioner_role(flow):
    w = flow
    case(w, "d")
    w.thread["context_items"] = [dict(label="variant:3B", fhir_refs=[])]
    role = w.resources["PractitionerRole/syn-pr-role-d-onc"]
    role["telecom"][0]["extension"] = [{"url": "urn:openpacs:synthetic:callback-window", "valueString": "2:00-4:00 PM CT"}]
    first = await w.client.post(w.path + "/referrer-response", json={"mode": "callback_window"})
    assert first.status_code == 200, first.text
    assert first.json()["body"]["details"]["callback_window"] == "2:00-4:00 PM CT"
    assert "2:00-4:00 PM CT" in w.requests[-1].messages[0].content

    del role["telecom"][0]["extension"]
    role["availabilityExceptions"] = "3:30-5:00 PM CT"
    second = await w.client.post(w.path + "/referrer-response", json={"mode": "callback_window"})
    assert second.status_code == 200, second.text
    assert second.json()["body"]["details"]["callback_window"] == "3:30-5:00 PM CT"
    assert "3:30-5:00 PM CT" in w.requests[-1].messages[0].content
    await w.audit()


async def test_followup_honors_env_overrides_and_records_duration_ms_and_replay_runtime(flow, monkeypatch):
    w = flow
    monkeypatch.setenv("LIVE_LLM_MODEL", "gpt-6.1-terra")
    monkeypatch.setenv("LLM_REASONING_EFFORT", "medium")
    monkeypatch.setenv("LLM_SERVICE_TIER", "default")

    async def complete_with_latency(req):
        w.requests.append(req)
        return LLMResponse("Please review the follow-up protocol.", [], "openai", req.model or "gpt-6.1-terra", 42, {},
                           from_replay=True)

    monkeypatch.setattr(w.service.router, "complete", complete_with_latency)
    monkeypatch.setattr(w.service.router, "mode", "replay", raising=False)
    res = await w.client.post(w.path + "/incidental-review")
    assert res.status_code == 200, res.text
    assert w.requests[-1].model == "gpt-6.1-terra"
    assert w.requests[-1].reasoning_effort == "medium"
    assert w.requests[-1].service_tier == "default"
    msg = res.json()
    rows = [r for r in await w.service.traces.list_for_thread(w.thread["thread_id"])
            if r.message_id == msg["message_id"] and r.tool_name == "incidental_provider"]
    assert len(rows) == 1 and rows[0].duration_ms >= 42 and rows[0].runtime == "replay"
    await w.audit()


async def test_halt_and_staged_orders_anchor_to_real_thread_ancestors(flow):
    w = flow
    parent = accepted(w, "question", {"text": "Protocol review"})
    for _ in range(6):
        parent = await rad_reply(w, parent, "adrenal_mri_chemical_shift")
    async with w.service.session(w.token(SENDER)) as relay:
        halted = await activate_event(w.service, relay, w.thread, parent)
    assert halted["body"]["code"] == "agent_degraded"
    assert halted["in_reply_to"] == parent["message_id"]
    assert count_autonomous_hops(w.posts, halted["message_id"]) == 7

    w.thread.update(patient_ref="Patient/syn-patient-casea", scenario_id="hero.dvt-pe",
                    accession="SYN-ACC-A001", category=1, thread_id=str(uuid4()))
    w.posts.clear()
    finding = accepted(w, "finding", {"study_instance_uid": "1.2.3", "accession": "SYN-ACC-A001",
                                      "category": 1, "summary": "Acute DVT"}, sender={**RAD, "actor_type": "human"})
    staged = await w.client.post(w.path + "/draft-orders", json={"orderset": "pe"})
    assert staged.status_code == 201, staged.text
    emitted = [m for m in w.posts if m["sender"] == SENDER]
    assert len(emitted) == 3 and emitted[0]["in_reply_to"] == finding["message_id"]
    for msg in emitted:
        assert count_autonomous_hops(w.posts, msg["message_id"]) >= 1
    await w.audit()
