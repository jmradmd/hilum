import asyncio
import json
from uuid import uuid4

import httpx
import pytest

from hilum.agents.provider.ask import registry
from hilum.agents.provider.chart import ACTIVE, MED, MED_REFS, Chart
from hilum.agents.provider.settings import COPY, ER, RX
from hilum.agents.runner import DETERMINISTIC_FALLBACK
from hilum.llm import LLMRouter, ToolCall
from hilum.llm.jcs import sha256_jcs


async def ask(w, question, request_id=None):
    return await w.client.post(w.path + "/ask", json=dict(question=question, client_request_id=request_id or str(uuid4())))


async def test_health_context_and_inbox(world):
    w = world
    health = (await w.client.get("/healthz")).json()
    assert health == dict(ok=True, service="provider-agent", agent_id="provider-agent",
                          kid=w.service.public_key["kid"], contract_version="1.1.0", role="ordering_provider")
    inbox = (await w.client.get("/pr/v1/inbox")).json()["threads"]
    assert inbox[0]["patient"]["name"][0]["given"] == ["Maribel"]
    assert inbox[0]["progressive_state"] == 1 and inbox[0]["urgency"]["category"] == 2
    assert w.relay_tokens[-1] == w.client.headers["Authorization"]
    for state, expected in (("CREATED", 0), ("ACKNOWLEDGED", 2)):
        w.thread["state"] = state
        assert (await w.client.get("/pr/v1/inbox")).json()["threads"][0]["progressive_state"] == expected
    ctx = (await w.client.get(w.path + "/context")).json()
    assert set(COPY["record_match_templates"]) | {"condition_recorded", "imaging_study_recorded"} == {
        c["template"] for c in ctx["claims"]
    }
    assert ctx["nearest_er"] == ER and not ctx["chaos_offline"]
    claims = {c["claim_id"]: c for c in ctx["claims"]}
    assert claims["a-stop-reason"]["fields"]["statusReason"] == w.resources[MED]["statusReason"]["text"]
    assert claims["a-stop-reason"]["fhir_refs"] == [MED]
    assert "2840 ng/mL FEU" in claims["a-ddimer"]["text"] and "500" in claims["a-ddimer"]["text"]
    assert claims["a-postop-day5"]["fields"]["days"] == 5
    for claim in claims.values():
        if template := COPY["record_match_templates"].get(claim["template"]):
            assert template.format(**claim["fields"]) == claim["text"]
    for key in ("a-postop-day5", "a-stop-reason", "a-order-reason"):
        assert claims[key]["fields"]["display"]
    assert "293637006" in str(claims["a-contrast-allergy"]["fields"])
    w.resources[MED]["statusReason"]["text"] = "a" * 201
    ctx = (await w.client.get(w.path + "/context")).json()
    assert next(c for c in ctx["claims"] if c["claim_id"] == "a-stop-reason")["fields"]["statusReason"] == "a" * 200


@pytest.mark.parametrize("principal", ["missing", "invalid", "patient", "unrelated", "expired", "agent"])
async def test_private_endpoints(world, principal):
    w = world
    w.client.headers.pop("Authorization")
    if principal != "missing":
        options = {"patient": {"side": "patient"}, "unrelated": {"participant_id": "dr-b"},
                   "expired": {"exp": 1}, "agent": {"actor_type": "agent"}}
        token = "invalid" if principal == "invalid" else w.token(**options[principal])
        w.client.headers["Authorization"] = "Bearer " + token
    for suffix in ("/traces", "/traces?stream=1", "/context"):
        assert (await w.client.get(w.path + suffix)).status_code == 403
    for suffix, data in (("/ask", {"question": "q", "client_request_id": "r"}), ("/draft-orders", {"orderset": "pe"}),
                         ("/orders/activate", dict(target_id="cta_pe", approval_id=str(uuid4()), subject_hash="1"*64))):
        assert (await w.client.post(w.path + suffix, json=data)).status_code == 403
    inbox = await w.client.get("/pr/v1/inbox")
    if principal == "unrelated":
        assert inbox.json()["threads"] == []
    else:
        assert inbox.status_code == 403


@pytest.mark.parametrize("code,expected", [("854235", "active_found"), ("67108", "active_found"),
    ("1114200", "active_found"), ("999999", "indeterminate"), ("1361048", "indeterminate"),
    (None, "indeterminate"), ("1191", "absent"), ("http-error", "indeterminate")])
async def test_all_medication_pages_fail_closed(world, code, expected):
    seen = []
    async def pages(req):
        kind = req.url.path.split("/")[-1]
        seen.append((kind, req.url.params.get("page")))
        if "page" not in req.url.params:
            assert req.url.params["status"] == ACTIVE[kind]
            assert req.url.params["patient"] == "syn-patient-casea"
            return httpx.Response(200, json=dict(resourceType="Bundle", type="searchset",
                                                  link=[{"relation": "next", "url": "?page=2"}]))
        entries = []
        if kind == "MedicationAdministration":
            if code == "http-error":
                return httpx.Response(503)
            medication = dict(resourceType=kind, id="admin", status="in-progress",
                              subject={"reference": world.thread["patient_ref"]},
                              medicationCodeableConcept={"coding": [{"system": RX["system"], "code": code}] if code else []})
            entries.append({"resource": medication})
        return httpx.Response(200, json=dict(resourceType="Bundle", type="searchset", entry=entries))
    async with httpx.AsyncClient(transport=httpx.MockTransport(pages)) as http:
        chart = Chart(http, "http://ehr/fhir", world.thread["patient_ref"], False, {})
        status, refs = await chart.absence()
        assert status == expected
    assert seen == [(k, page) for k in ACTIVE for page in (None, "2")]


async def test_offline_verified_medication_and_decision(world):
    w = world
    await w.service.traces.set_chaos_offline(True)
    w.offline = True
    ctx = (await w.client.get(w.path + "/context")).json()
    assert ctx["chaos_offline_badge"] == DETERMINISTIC_FALLBACK
    absence = next(c for c in ctx["claims"] if c["claim_id"] == "a-no-anticoagulant")
    assert absence["status"] == "indeterminate" and "text" not in absence
    meds = (await ask(w, COPY["judge_presets"]["Medication"])).json()
    assert meds["hops"] == 0 and not meds["timed_out"] and meds["cited_refs"] == MED_REFS
    assert DETERMINISTIC_FALLBACK in meds["answer"]
    assert 'Recorded reason: "' + w.resources[MED]["statusReason"]["text"] + '"' in meds["answer"]
    decision = (await ask(w, "What dose should we prescribe?")).json()
    assert COPY["treatment_deferral"] in decision["answer"]
    assert w.service.router.calls == 0 and w.posts == []


async def test_sequential_clicks_duplicate_and_trace_binding(world):
    w = world
    medication = COPY["judge_presets"]["Medication"]
    first, duplicate = await asyncio.gather(ask(w, medication, "click"), ask(w, medication, "click"))
    assert first.status_code == 200, first.text
    assert first.json() == duplicate.json()
    meds = first.json()
    assert meds["cited_refs"] == MED_REFS and "hematoma" in meds["answer"] and meds["hops"] == 0
    assert "untrusted" not in meds["answer"]
    imaging = await ask(w, COPY["judge_presets"]["Imaging"])
    assert imaging.status_code == 200, imaging.text
    image = imaging.json()
    assert image["hops"] == 1 and not image["timed_out"] and 1 <= image["elapsed_ms"] <= 14000
    question, = [m for m in w.posts if m["type"] == "question"]
    assert image["trigger_id"] == question["message_id"] and "ImagingStudy/syn-img-a001" in image["cited_refs"]
    decision = (await ask(w, "Should we anticoagulate?")).json()
    assert COPY["treatment_deferral"] in decision["answer"] and "2840" in decision["answer"]
    assert len({r["trigger_id"] for r in (image, meds, decision)}) == 3
    assert [m["sequence"] for m in w.posts if m["sender"]["role"] == "ordering_provider"] == [1, 2, 3]
    assert all("provenance" not in m and "draft_provenance" not in m for m in w.posts)
    await w.audit()
    traces = (await w.client.get(w.path + "/traces")).json()["traces"]
    assert {t["kid"] for t in traces if t.get("grounding_gate") == "UNLOCKED"} == {w.rad.kid, w.service.gate.kid}


async def test_invalid_peer_signature(world):
    world.tamper = True
    response = await ask(world, COPY["judge_presets"]["Imaging"])
    assert response.status_code == 503 and "answer" not in response.json()


async def test_replay_miss(world):
    world.service.router = LLMRouter(mode="replay")
    response = await ask(world, "Should we anticoagulate?")
    assert response.status_code == 503 and response.json()["error"]["code"] == "REPLAY_MISS"


async def test_tool_asymmetry(world):
    tools = registry(world.fhir, world.relay)
    assert {s.name for s in tools.specs} == {"read_chart", "ask_radiologist_agent"}
    assert tools.is_peer("ask_radiologist_agent")
    for tool in ("dicom_search", "guideline_lookup", "ask_radiologist_agent"):
        assert await tools.call(ToolCall("c", tool, {}), peer_permitted=False) == {"error": "TOOL_NOT_PERMITTED"}


@pytest.mark.parametrize("failure", ["short", "cycle", "foreign", "wrong_patient", "wrong_status", "empty_next"])
async def test_unverifiable_search_never_emits_absence(world, failure):
    async def incomplete(req):
        assert req.url.host == "ehr"
        base = dict(resourceType="Bundle", type="searchset")
        if req.url.path.endswith("MedicationRequest"):
            if failure == "short":
                base.update(total=1)
            elif failure in {"cycle", "foreign", "empty_next"}:
                target = {"cycle": str(req.url), "foreign": "http://unknown/fhir/page", "empty_next": ""}[failure]
                base.update(link=[{"relation": "next", "url": target}])
            else:
                resource = dict(resourceType="MedicationRequest", id="other", status="active",
                    subject={"reference": world.thread["patient_ref"]},
                    medicationCodeableConcept={"coding": [{"system": RX["system"], "code": "1191"}]})
                if failure == "wrong_patient":
                    resource["subject"]["reference"] = "Patient/other"
                else:
                    resource["status"] = "stopped"
                base["entry"] = [{"resource": resource}]
        return httpx.Response(200, json=base)
    async with httpx.AsyncClient(transport=httpx.MockTransport(incomplete)) as http:
        chart = Chart(http, "http://ehr/fhir", world.thread["patient_ref"], False, {})
        assert (await chart.absence())[0] == "indeterminate"


async def test_peer_timeout_preserves_question_identity(world):
    from hilum.agents.provider.ask import Ask
    from hilum.agents.provider.relay import current_turn
    import time

    world.replies = False
    async with world.service.session(world.token()) as relay:
        turn = world.service.turn(relay, world.thread)
        token = current_turn.set(turn)
        try:
            operation = Ask(turn, COPY["judge_presets"]["Imaging"], "timeout", time.monotonic())
            operation.deadline = operation.start + 0.12
            result = await operation.run()
        finally:
            current_turn.reset(token)
    assert result["timed_out"] and result["hops"] == 1 and result["cited_refs"] == []
    assert result["trigger_id"] == world.posts[0]["message_id"] and len(world.posts) == 1


async def test_egress_denial_returns_grounded_signed_record(world, monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "ollama")
    monkeypatch.setenv("LIVE_LLM_PROVIDER", "openai")
    world.service.router = LLMRouter(mode="live")
    response = await ask(world, COPY["judge_presets"]["Medication"])
    assert response.status_code == 200 and response.json()["cited_refs"] == MED_REFS
    assert world.posts[0]["type"] == "answer"
    await world.audit()


async def test_chart_change_during_verification_blocks_signature(world):
    router = world.service.router
    complete = router.complete
    async def mutate(req):
        response = await complete(req)
        if req.messages[-1].role == "tool":
            world.resources[MED]["status"] = "active"
        return response
    router.complete = mutate
    result = await ask(world, COPY["judge_presets"]["Medication"])
    assert result.status_code == 503 and result.json()["error"]["code"] == "GROUNDING_REFUSED"
    assert world.posts == []


async def test_tampered_session_with_valid_relay_kid(world):
    token = world.token()
    head, body, sig = token.split(".")
    from hilum.sdk.py import b64url_decode, b64url_encode
    forged = json.loads(b64url_decode(body))
    forged["role"] = "covering_provider"
    tok = ".".join([head, b64url_encode(json.dumps(forged).encode()), sig])
    result = await world.client.get(world.path + "/context", headers={"Authorization": "Bearer " + tok})
    assert result.status_code == 403


async def test_peer_dicom_citation_in_replay_with_pending_preset(world, tmp_path):
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "cassettes": [
                    {"path": "cassettes/hero.dvt-pe.medication.json", "status": "pending", "sha256": None},
                    {"path": "cassettes/hero.dvt-pe.imaging.json", "status": "pending", "sha256": None},
                ],
            }
        ),
        encoding="utf-8",
    )
    w = world
    w.service.router = LLMRouter(mode="replay", replay_dir=tmp_path)
    w.image_citation = {"sop_instance_uid": "2.25.1111", "frame": 4}
    meds = await ask(w, COPY["judge_presets"]["Medication"])
    assert meds.status_code == 200 and meds.json()["cited_refs"] == MED_REFS
    result = await ask(w, COPY["judge_presets"]["Imaging"])
    assert result.status_code == 200 and result.json()["cited_refs"] == ["2.25.1111"]
    assert result.json()["hops"] == 1 and not result.json()["timed_out"]
    await w.audit()


async def test_absence_does_not_use_another_patients_search(world):
    from hilum.agents.provider.chart import TKA
    world.resources[TKA]["subject"]["reference"] = "Patient/another"
    bad = await world.client.get(world.path + "/context")
    assert bad.status_code == 503 and "claims" not in bad.json()


async def test_general_clinical_question_answers_naturally_without_chart_dump(world):
    from hilum.agents.provider.ask import classify
    from hilum.llm import LLMResponse

    assert classify("what is a PE?") == "general"
    assert classify("What is her D-dimer?") == "chart"
    assert classify("What did the Doppler sonogram show?") == "imaging"

    class SonnetRouter:
        mode = "live"

        async def complete(self, req):
            return LLMResponse(
                "A pulmonary embolism (PE) is an acute blockage of a pulmonary artery — usually from a DVT.",
                [],
                "anthropic",
                "claude-sonnet-4-6",
                120,
                {},
            )

    world.service.router = SonnetRouter()
    res = await ask(world, "what is a PE?")
    assert res.status_code == 200, res.text
    body = res.json()
    assert "pulmonary embolism" in body["answer"].lower()
    assert "—" not in body["answer"]
    assert "enoxaparin" not in body["answer"].lower()
    assert body["cited_refs"] == []
    assert body["hops"] == 0 and not body["timed_out"]
    traces = (await world.client.get(world.path + "/traces")).json()["traces"]
    assert any(t["tool_name"] == "clinical_reference" and t["model"] == "claude-sonnet-4-6" for t in traces)

    await world.service.traces.set_chaos_offline(True)
    offline_res = (await ask(world, "what is a PE?")).json()
    assert offline_res["answer"] == DETERMINISTIC_FALLBACK
    assert offline_res["cited_refs"] == []


async def test_chart_question_uses_natural_llm_prose_and_verifies_cited_fhir_refs(world):
    from hilum.llm import LLMResponse

    class ChartSonnetRouter:
        mode = "live"

        async def complete(self, req):
            if req.messages[-1].role != "tool":
                return LLMResponse("", [ToolCall("c1", "read_chart", {})], "anthropic", "claude-sonnet-4-6", 80, {})
            return LLMResponse(
                "Maribel's D-dimer is 2,840 ng/mL FEU (reference below 500 ng/mL FEU).",
                [],
                "anthropic",
                "claude-sonnet-4-6",
                110,
                {},
            )

    world.service.router = ChartSonnetRouter()
    res = await ask(world, "What is her D-dimer?")
    assert res.status_code == 200, res.text
    body = res.json()
    assert "2,840 ng/mL FEU" in body["answer"]
    assert body["cited_refs"] == ["Observation/syn-obs-ddimer"]
    assert body["hops"] == 0
    assert len(world.posts) == 1 and world.posts[0]["type"] == "answer"
    await world.audit()


async def test_free_text_imaging_question_auto_routes_to_radiologist_peer(world):
    res = await ask(world, "What did the Doppler sonogram show?")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["hops"] == 1 and not body["timed_out"]
    assert "ImagingStudy/syn-img-a001" in body["cited_refs"]
