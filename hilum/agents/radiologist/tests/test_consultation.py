import json
from unittest.mock import AsyncMock

import httpx
import pytest

from hilum.agents.radiologist.consult import SYSTEM_SENDER
from hilum.llm import LLMProviderError, LLMResponse
from hilum.llm.evidence import validator
from hilum.relay import crypto
from hilum.sdk.py import Ed25519KeyPair, sign_envelope, verify_envelope_or_raise

from .conftest import PROVIDER, RAD
from .test_events import envelope

TECH = {"participant_id": "technologist-agent", "actor_type": "agent", "role": "technologist"}


class Model:
    def __init__(self):
        self.prompts = []

    async def complete(self, req):
        data = json.loads(req.messages[-1].content)
        self.prompts.append(data)
        kind, chart = data["prompt_kind"], data["records"]
        refs = [next(r for r in chart if r.startswith("ImagingStudy/"))]
        text = f"Review requested in consultation {len(self.prompts)}."
        out = {}
        if kind == "location_check":
            text = "Is the patient still in the imaging department?"
        if kind == "acute_location":
            if "Observation/syn-obs-b-patient-location" in chart:
                refs.append("Observation/syn-obs-b-patient-location")
                out["options"] = ["Hold in ED CT Bay 2", "Page covering ED MD"]
            else:
                out["options"] = ["Coordinate outpatient contact", "Offer symptom check-in"]
        if kind == "incidental_rad_protocol":
            assert "iohexol" in json.dumps(chart).lower() and "54" in json.dumps(chart)
            for ref in (
                "Procedure/syn-proc-c-prior-mri",
                "Condition/syn-cond-c-claustrophobia",
                "Observation/syn-obs-c-family-hx",
                "Observation/syn-obs-c-genetics",
                "PractitionerRole/syn-pr-role-c-pcp",
            ):
                assert ref in chart
                refs.append(ref)
            text = "- Review follow-up protocol.\n- Contrast allergy and eGFR reviewed.\n- Prior MRI preparation reviewed."
            out["primary_order_key"] = (
                "pancreatic_cyst_mrcp_6m" if "cyst" in str(data["trigger"]) else "adrenal_mri_chemical_shift"
            )
        if kind == "custom_protocol":
            assert data["patient_first_name"] == "Corinne"
            catalog = data["protocol_catalog"]
            assert catalog["adrenal_ct_washout"]["interval"] == "P6M"
            assert "without and with IV contrast" in catalog["adrenal_ct_washout"]["display"]
            if data["custom_request"] == "CT washout at six months":
                out["primary_order_key"] = "adrenal_ct_washout"
            elif data["custom_request"] == "Whole body PET tomorrow":
                out["primary_order_key"] = None
                text = "Which adrenal follow-up protocol would you prefer?"
            else:
                pytest.fail("Unexpected custom protocol request")
        if kind == "cancer_3b_callback":
            text = "The referrer requested a callback.\nReview the current report together before release."
        return LLMResponse(
            json.dumps({"text": text, "cited_refs": refs, **out}), [], "openai", "gpt-6.2-sol", 20, {}
        )


@pytest.fixture
def world(relay, service):
    class World:
        tech = Ed25519KeyPair.generate("tech-key")
        router = Model()
        misses = []
        headers = {"Authorization": relay.token()}
        url = "/r/v1/threads/" + relay.tid

        def transport(self, req):
            if req.url.path == "/v1/dev/login":
                return httpx.Response(200, json={"token": relay.token(**json.loads(req.content))[7:]})
            if req.url.path == "/v1/directory/agents":
                agents = relay.request(req).json()["agents"]
                agents.append({**TECH, "kid": self.tech.kid, "public_jwk": self.tech.public_jwk()})
                return httpx.Response(200, json={"agents": agents})
            if req.url.path == "/v1/demo/near-misses":
                self.misses.append(json.loads(req.content))
                return httpx.Response(201, json={})
            return relay.request(req)

        def post(self, sender, kind, body, parent=None):
            unsigned = envelope(relay, sender, kind, body)
            if parent:
                unsigned["in_reply_to"] = parent["message_id"]
            if sender["actor_type"] == "agent":
                msg = sign_envelope(unsigned, self.tech if sender == TECH else relay.provider)
            else:
                msg = crypto.sign(unsigned, relay.key, "hilum-relay")
            relay.messages.append(msg)
            return msg

        def start(self, case):
            letter = case[0]
            acc = f"SYN-ACC-{case}"
            cat = 1 if letter == "B" else 3 if letter == "C" else 2
            relay.thread.update(
                patient_ref=f"Patient/syn-patient-case{letter.lower()}", accession=acc, category=cat
            )
            relay.thread["participants"].append(TECH)
            self.finding = self.post(
                RAD, "finding", {"accession": acc, "category": cat, "summary": "Signed radiologist finding."}
            )
            return service(router=self.router, profile="demo", transport=httpx.MockTransport(self.transport))

        async def handle(self, state, msg):
            async with state.relay.client("test-agent-token") as session:
                reply = await state.worker.handle(session, msg, self.finding["authn"])
            if reply:
                verify_envelope_or_raise(reply, relay.rad.public_jwk())
                validator().validate(reply)
                assert reply["in_reply_to"] == msg["message_id"] and reply["visibility"] == {
                    "scope": "clinical_only"
                }
                assert "provenance" not in reply
            return reply

        def reminder(self, when, outcome=""):
            note = f"milestone:{when}" + (f"|outcome:{outcome}" if outcome else "") + " -- Simulated elapsed"
            return self.post(SYSTEM_SENDER, "status", {"code": "reminder", "note": note})

    return World()


@pytest.mark.parametrize("case", ["A001", "B001"])
async def test_proactive_location_then_signed_tech_answer_and_10m(world, relay, case):
    with world.start(case) as client:
        state = client.app.state
        # Role event and explicit stage activation share the same signed trigger and outbox.
        question = await world.handle(state, world.finding)
        assert world.router.prompts[0]["patient_first_name"] == {"A001": "Maribel", "B001": "Desmond"}[case]
        resp = client.post(world.url + "/proactive-check", headers=world.headers)
        assert resp.json()["envelope"] == question
        assert question["type"] == "question" and question["body"]["context_items"][0] == {
            "label": "to:technologist",
            "fhir_refs": ["ImagingStudy/syn-img-" + case.lower()],
        }
        tech = world.post(
            TECH,
            "answer",
            {
                "answered_by": "agent_proposed",
                "text": "Still in imaging." if case == "B001" else "The visit has finished.",
            },
            question,
        )
        response = await world.handle(state, tech)
        assert response["body"]["context_items"][0]["label"] == "to:radiologist"
        card = response["body"]["details"]
        assert card["prompt_kind"] == "acute_location" and ("Bay 2" in card["option_a"]) == (case == "B001")
        prompt = world.router.prompts[-1]
        encounter = prompt["records"][prompt["study_encounter"]]
        if case == "B001":
            location = "Observation/syn-obs-b-patient-location"
            assert prompt["active_location_refs"] == [location]
            assert location in {ref for item in response["body"]["context_items"] for ref in item["fhir_refs"]}
            assert response in relay.messages
        else:
            assert prompt["active_location_refs"] == []
            assert encounter["class"]["code"] == "AMB"
            assert encounter["hospitalization"]["dischargeDisposition"]["text"] == "Home"
        reminder = await world.handle(state, world.reminder("+10m"))
        details = reminder["body"]["details"]
        assert details["prompt_kind"] == "acute_10m" and details["option_a"] == "Wait 5 more minutes"
        assert details["option_b"] == "Escalate to covering provider"
        assert ("patient or proxy" in details["option_c"]) == (case == "A001")
        assert len(world.router.prompts) == 3
        if case == "A001":
            prompts = json.dumps(world.router.prompts).casefold()
            assert "bay 2" not in prompts and "ed ct" not in prompts


@pytest.mark.parametrize(
    "case,claim,field,cite_location",
    [
        ("A001", "Hold in ED CT Bay 2", "options", False),
        ("A001", "Still in the scanner.", "text", True),
        ("B001", "Hold there until reviewed.", "options", False),
        ("B001", "Patient is in Bay 2.", "text", False),
        ("B001", "Hold in Bay 9.", "options", True),
    ],
)
async def test_unsupported_location_claim_never_reaches_signing(world, relay, monkeypatch, case, claim, field, cite_location):
    with world.start(case) as client:
        state = client.app.state
        question = await world.handle(state, world.finding)
        tech = world.post(TECH, "answer", {
            "text": "The visit has finished." if case == "A001" else "Still in imaging.",
        }, question)
        refs = [f"ImagingStudy/syn-img-{case.lower()}"]
        if cite_location:
            refs.append("Observation/syn-obs-b-patient-location")
        reply = {"text": "Review location.", "options": ["Call clinician", "Review visit"], "cited_refs": refs}
        reply[field] = claim if field == "text" else [reply["options"][0], claim]
        model = AsyncMock(return_value=LLMResponse(json.dumps(reply), [], "openai", "gpt-6.2-sol", 20, {}))
        monkeypatch.setattr(world.router, "complete", model)
        sign = AsyncMock(wraps=state.turns.sign)
        monkeypatch.setattr(state.turns, "sign", sign)
        before = list(relay.messages)
        assert await world.handle(state, tech) is None
        model.assert_awaited_once()
        sign.assert_not_awaited()
        assert relay.messages == before


@pytest.mark.parametrize(
    "kind,text,key",
    [
        ("question", "Adrenal protocol?", "adrenal_mri_chemical_shift"),
        ("proposal", "Pancreatic cyst protocol?", "pancreatic_cyst_mrcp_6m"),
    ],
)
async def test_protocol_selection_requires_exact_human_answer(world, kind, text, key):
    with world.start("C001") as client:
        state = client.app.state
        body = (
            {"text": text} if kind == "question" else {"summary": text, "details": {}, "proposal_type": "consult"}
        )
        msg = world.post(PROVIDER, kind, body | {"context_items": [{"label": "to:radiologist", "fhir_refs": []}]})
        card = await world.handle(state, msg)
        d = card["body"]["details"]
        prompt = world.router.prompts[-1]
        assert prompt["patient_first_name"] == "Corinne"
        assert ("pancreatic_cyst_mrcp_6m" in prompt["primary_keys"]) == text.startswith("Pancreatic cyst")
        assert card["type"] == "proposal" and d["prompt_kind"] == "incidental_rad_protocol"
        assert d["order_key_a"] == key and d["order_key_b"] == "adrenal_ct_12m_noncontrast"
        assert d["option_c"].endswith("555-0142") and card["body"]["summary"].count("\n") == 2
        assert not await world.handle(state, world.post(RAD, "answer", {"text": "Not on the card"}, card))
        signed = await world.handle(state, world.post(RAD, "answer", {"text": d["option_a"]}, card))
        assert signed["body"]["context_items"][0]["label"] == "to:ordering_provider"
        assert signed["body"]["details"]["recommended_order_key"] == key
        assert signed["body"]["details"]["option_a"] == "Sign Order" and len(world.router.prompts) == 2


@pytest.mark.parametrize("clarify_first", [False, True])
async def test_custom_protocol_matches_catalog_for_signature(world, clarify_first):
    with world.start("C001") as client:
        state = client.app.state
        consult = world.post(PROVIDER, "question", {
            "text": "Adrenal protocol? Family history of pancreatic cyst.",
            "context_items": [{"label": "to:radiologist", "fhir_refs": []}, {"label": "topic:adrenal", "fhir_refs": []}],
        })
        # Confirm an out-of-scope primary key from the model is refused.
        assert await world.handle(state, consult) is None
        assert world.router.prompts[-1]["primary_keys"] == ["adrenal_mri_chemical_shift"]
        consult = world.post(PROVIDER, "question", {
            "text": "Which adrenal protocol?", "context_items": [{"label": "to:radiologist", "fhir_refs": []}],
        })
        card = await world.handle(state, consult)
        if clarify_first:
            other = world.post(RAD, "answer", {"text": "Other: Whole body PET tomorrow"}, card)
            card = await world.handle(state, other)
            assert card["type"] == "question"
            assert card["body"]["context_items"][0]["label"] == "to:radiologist"
            assert "?" in card["body"]["text"] and "details" not in card["body"]
        prefix = "" if clarify_first else "Other: "
        selected = world.post(RAD, "answer", {"text": prefix + "CT washout at six months"}, card)
        rec = await world.handle(state, selected)
        assert rec["type"] == "proposal" and rec["body"]["context_items"][0]["label"] == "to:ordering_provider"
        assert rec["body"]["details"]["recommended_order_key"] == "adrenal_ct_washout"
        assert "CT abdomen without and with IV contrast" in rec["body"]["summary"]
        assert "6 months" in rec["body"]["summary"]
        assert rec == await world.handle(state, selected)


def test_first_name_prefers_fhir_and_scopes_synthetic_accession_fallback(service):
    with service() as client:
        name = client.app.state.sources.patient_first_name
        record = {"resourceType": "Patient", "id": "syn-patient-casec", "name": [{"given": ["  Robin ", "Ann"]}]}
        assert name(record, "SYN-ACC-C001") == "Robin"
        missing = {**record, "name": []}
        assert name(missing, "SYN-ACC-C001") == "Corinne"
        assert name(missing, "SYN-ACC-A001") == "the patient"


async def test_cancer_reminders_use_verified_directory_and_patient(world, relay):
    with world.start("D002") as client:
        assert client.post(
            "/r/v1/demo/scenario-variant",
            headers=world.headers,
            json={"thread_id": relay.tid, "accession": "SYN-ACC-D002", "variant": "3B", "policy_preset": "TX"},
        ).is_success
        for when in ("+3h", "+6h"):
            card = await world.handle(client.app.state, world.reminder(when, "callback_window"))
            details = card["body"]["details"]
            assert world.router.prompts[-1]["patient_first_name"] == "Leonard"
            assert details["prompt_kind"] == "cancer_3b_callback" and details["ordering_md"] == "Elena Rostova MD"
            assert details["callback_phone"] == "555-0198" and details["callback_window"] == "1:00-3:00 PM CT"
            assert details["patient_mrn"] == "SYN-MRN-000004" and details["patient_name"] == "Leonard"
            assert details["policy_preset"] == "TX"
        late = await world.handle(client.app.state, world.reminder("+24h", "no_response"))
        assert late["body"]["details"]["prompt_kind"] == "cancer_3b_escalation"
        signed = world.post(RAD, "status", {"code": "report_signed"})
        reply = client.post(world.url + "/forgotten-doc-check", headers=world.headers).json()["envelope"]
        assert (
            reply["body"]["details"]["prompt_kind"] == "forgotten_doc"
            and reply["in_reply_to"] == signed["message_id"]
        )
        assert len(world.router.prompts) == 4


async def test_runaway_guard_stops_before_model_and_journals_once(world):
    with world.start("C001") as client:
        parent = world.finding
        for _ in range(6):
            parent = world.post(
                PROVIDER,
                "question",
                {"text": "Consult?", "context_items": [{"label": "to:radiologist", "fhir_refs": []}]},
                parent,
            )
        reply = await world.handle(client.app.state, parent)
        assert reply["type"] == "status" and reply["body"]["code"] == "agent_degraded"
        assert await world.handle(client.app.state, parent) == reply
        assert not world.router.prompts and len(world.misses) == 1
        assert world.misses[0]["hops"] == 6 and world.misses[0]["kind"] == "runaway_loop_halted"


async def test_unavailable_live_model_never_substitutes_a_canned_question(world, relay, monkeypatch):
    async def unavailable(request):
        raise LLMProviderError("unavailable")

    monkeypatch.setattr(world.router, "complete", unavailable)
    with world.start("B001") as client:
        response = client.post(world.url + "/proactive-check", headers=world.headers)
        assert response.status_code == 503 and relay.messages == [world.finding]


def test_summary_and_export_fail_closed_on_tamper_and_cross_study(world, relay):
    with world.start("A001") as client:
        safety = world.post(
            SYSTEM_SENDER,
            "safety_net",
            {
                "item_id": "sn.emergency_now",
                "title": "Call 911 now",
                "instruction": "Call 911 now",
                "escalated_to_category": 1,
                "trigger_message_id": world.finding["message_id"],
                "discloses_result": False,
            },
        )
        url = world.url + "/communication-summary"
        assert client.post(url).status_code == 403
        res = client.post(url, headers=world.headers).json()
        assert "911" in res["communication_statement"] and safety["message_id"] in res["communication_statement"]
        talk = world.post(RAD, "status", {"code": "result_communicated", "note": "rad_noted: discussed by phone"})
        res = client.post(url, headers=world.headers).json()
        assert talk["message_id"] in res["verbal_consult_report_template"]
        assert res["command"]["params"]["text"] == res["verbal_consult_report_template"]
        data = {"thread_id": relay.tid, "include_communication_timeline": True}
        from .conftest import STUDY

        export = client.post(f"/r/v1/reports/{STUDY}/export", headers=world.headers, json=data)
        assert export.json()["communication_statement"] == res["verbal_consult_report_template"]
        assert client.post("/r/v1/reports/2.25.123/export", headers=world.headers, json=data).status_code == 422
        talk["body"]["note"] = "Altered after signing"
        assert client.post(url, headers=world.headers).status_code == 422
        assert client.post(f"/r/v1/reports/{STUDY}/export", headers=world.headers, json=data).status_code == 422


def test_private_documentation_check_does_not_consume_a_finding_trigger(world, relay):
    with world.start("B001") as client:
        path = world.url + "/forgotten-doc-check"
        assert client.post(path, headers=world.headers, json={"communication_documented": True}).json() == {
            "needed": False
        }
        assert not world.router.prompts
        response = client.post(path, headers=world.headers).json()
        assert (
            response["needed"]
            and not response["posted"]
            and response["envelope"]["body"]["details"]["prompt_kind"] == "forgotten_doc"
        )
        assert relay.messages == [world.finding]
        assert (
            client.post(world.url + "/proactive-check", headers=world.headers).json()["envelope"]["type"]
            == "question"
        )


def test_parse_composition_accepts_null_options_and_question_only_empty_citations():
    from hilum.agents.radiologist.consult import parse_composition

    parsed = parse_composition(
        '{"text": "Can you confirm whether Maribel is still physically in imaging?", "cited_refs": [], "options": null}',
        "location_check",
    )
    assert parsed.cited_refs == []
    assert parsed.options == []
    with pytest.raises(ValueError, match="cited_refs"):
        parse_composition('{"text": "Outpatient contact options.", "cited_refs": [], "options": ["Call", "Portal"]}', "acute_location")


async def test_acute_location_passes_verified_sender_attribution_and_repairs_contradictory_wording(world, relay, monkeypatch):
    with world.start("A001") as client:
        state = client.app.state
        question = await world.handle(state, world.finding)
        tech = world.post(
            TECH,
            "answer",
            {"answered_by": "agent_proposed", "text": "Maribel: encounter finished, disposition Home."},
            question,
        )

        # 1. Contradictory "no signed technologist answer" wording triggers 1-shot repair INSIDE try:
        #    and cleanly signs the repaired card instead of silently dropping it.
        seen_prompts = []

        class ContradictoryThenRepairedModel:
            mode = "live"

            def __init__(self):
                self.calls = 0

            async def complete(self, req):
                self.calls += 1
                if self.calls == 1:
                    data = json.loads(req.messages[-1].content)
                    seen_prompts.append(data)
                    return LLMResponse(
                        json.dumps(
                            {
                                "text": "Maribel's outpatient imaging encounter is finished, with Home disposition; no signed technologist answer is supplied.",
                                "cited_refs": ["Encounter/syn-enc-outpt-us", "ImagingStudy/syn-img-a001"],
                                "options": ["Urgent ordering-clinician contact", "Approved symptom check-in"],
                            }
                        ),
                        [],
                        "openai",
                        "gpt-6.2-sol",
                        15,
                        {},
                    )
                assert "verified signed technologist answer" in req.messages[-1].content
                return LLMResponse(
                    json.dumps(
                        {
                            "text": "Maribel's outpatient imaging encounter is finished with Home disposition.",
                            "cited_refs": ["Encounter/syn-enc-outpt-us", "ImagingStudy/syn-img-a001"],
                            "options": ["Urgent ordering-clinician contact", "Approved symptom check-in"],
                        }
                    ),
                    [],
                    "openai",
                    "gpt-6.2-sol",
                    12,
                    {},
                )

        repair_model = ContradictoryThenRepairedModel()
        monkeypatch.setattr(world.router, "complete", repair_model.complete)
        monkeypatch.setattr(world.router, "mode", "live", raising=False)
        card = await world.handle(state, tech)
        assert card is not None
        assert repair_model.calls == 2
        assert "no signed technologist" not in card["body"]["summary"].lower()
        assert card["body"]["details"]["prompt_kind"] == "acute_location"

        # Verify rich sender/type attribution on both trigger and history.
        prompt = seen_prompts[0]
        assert prompt["trigger"]["type"] == "answer"
        assert prompt["trigger"]["verified_signed"] is True
        assert prompt["trigger"]["sender"] == {
            "role": "technologist",
            "actor_type": "agent",
            "participant_id": "technologist-agent",
            "name": "technologist-agent",
            "verified_signed": True,
        }
        assert prompt["trigger"]["body"]["text"] == "Maribel: encounter finished, disposition Home."
        assert prompt["recent_clinical_context"]
        for entry in prompt["recent_clinical_context"]:
            assert entry["verified_signed"] is True
            assert {"role", "actor_type", "participant_id", "name", "verified_signed"} <= entry["sender"].keys()
            assert "type" in entry and "body" in entry


async def test_acute_location_persistent_contradictory_wording_fails_closed(world, relay, monkeypatch):
    with world.start("A001") as client:
        state = client.app.state
        question = await world.handle(state, world.finding)
        tech = world.post(
            TECH,
            "answer",
            {"answered_by": "agent_proposed", "text": "Maribel: encounter finished, disposition Home."},
            question,
        )
        bad_reply = json.dumps(
            {
                "text": "Maribel's visit is finished.",
                "cited_refs": ["Encounter/syn-enc-outpt-us", "ImagingStudy/syn-img-a001"],
                "options": ["Contact ordering clinician", "Verify signed technologist reply"],
            }
        )
        model = AsyncMock(return_value=LLMResponse(bad_reply, [], "openai", "gpt-6.2-sol", 15, {}))
        monkeypatch.setattr(world.router, "complete", model)
        sign = AsyncMock(wraps=state.turns.sign)
        monkeypatch.setattr(state.turns, "sign", sign)
        assert await world.handle(state, tech) is None
        assert model.await_count == 2
        sign.assert_not_awaited()


def test_forgotten_doc_uses_document_in_report_copy(world):
    from hilum.agents.radiologist.consult import documentation_task

    assert documentation_task([]).details["option_a"] == "Contact the ordering clinician"
    contacted = [
        {
            "type": "status",
            "sender": RAD,
            "body": {"code": "result_communicated", "note": "Discussed by phone"},
        }
    ]
    task = documentation_task(contacted)
    assert task.details["option_a"] == "Document in Report"
    assert "Zoop" not in json.dumps(task.details)


