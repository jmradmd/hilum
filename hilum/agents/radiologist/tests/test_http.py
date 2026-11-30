from base64 import b64decode
from copy import deepcopy
from io import BytesIO
from uuid import uuid4

import pytest
from pydicom import dcmread
from openpacs.hanging import get_canonical_preset, validate_viewer_command

from hilum.agents.radiologist.relay import persistent_key
from hilum.agents.radiologist.turns import tools_for
from hilum.llm import ToolCall

from .conftest import ACCESSION, SERIES, STUDY

API = "/r/v1"


def test_health_and_key_restart(tmp_path, service, relay):
    with service() as client:
        assert client.get("/healthz").json() == {
            "role": "radiologist",
            "service": "radiologist-agent",
            "ok": True,
            "kid": relay.rad.kid,
            "agent_id": "radiologist-agent",
            "contract_version": "1.1.0",
        }
    path = tmp_path / "key.jwk"
    assert persistent_key(path).public_jwk() == persistent_key(path).public_jwk()
    assert path.stat().st_mode & 0o077 == 0


def test_chart_grounded_and_scoped(service, relay):
    with service() as client:
        request = {
            "question": "Why was anticoagulation stopped?",
            "accession": ACCESSION,
            "client_request_id": "abc",
        }
        response = client.post(API + "/chart-qa", json=request)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["grounding_gate"] == "UNLOCKED"
        assert data["fhir_refs"] == ["MedicationRequest/syn-medreq-enoxaparin"]
        assert data["client_request_id"] == "abc" and "Surgical-site hematoma" in data["answer"]
        response = client.post(
            API + "/chart-qa", json={**request, "patient_ref": "Patient/syn-patient-casec"}
        )
        assert response.status_code == 422
        assert client.post(API + "/chart-qa", json={**request, "thread_id": relay.tid}).status_code == 403
        trace_url = API + f"/threads/{relay.tid}/traces"
        token = {"Authorization": relay.token()}
        data = client.post(API + "/chart-qa", json={**request, "thread_id": relay.tid}, headers=token).json()
        assert data["thread_id"] == relay.tid
        rows = client.get(trace_url, headers=token).json()["traces"]
        assert [r["tool_name"] for r in rows] == ["chart_record_match", "grounding_gate"]
        assert rows[-1]["status"] == "UNLOCKED" and rows[-1]["kid"] == relay.rad.kid


def test_chaos_toggle_and_fallback(service, relay, monkeypatch):
    path = API + "/demo/llm-chaos"
    with service(profile="demo") as client:
        auth = {"Authorization": relay.token()}
        for alias, value in [("llm_chaos_offline", True), ("offline", False)]:
            response = client.post(path, json={alias: value}, headers=auth)
            assert response.status_code == 200
            assert response.json() == {"offline": value, "llm_chaos_offline": value}
            qa = client.post(API + "/chart-qa", json={"question": "What was the creatinine?"}).json()
            assert qa["chaos_offline"] == value and qa["fhir_refs"] == ["Observation/syn-obs-creatinine"]
            if value:
                assert qa["label"] == "Record match" and qa["badge"] == "AI offline — deterministic"
                assert qa["grounding_gate"] == "REFUSED"
        for invalid in [1, "false", None]:
            assert client.post(path, json={"offline": invalid}, headers=auth).status_code == 422
        monkeypatch.setenv("LLM_CHAOS_OFFLINE", "1")
        assert client.post(API + "/chart-qa", json={"question": "Why was enoxaparin stopped?"}).json()[
            "chaos_offline"
        ]
    with service(profile="prod") as client:
        assert client.post(path, json={"offline": True}, headers=auth).status_code == 404


def test_private_route_authorization(service, relay):
    with service(profile="demo") as client:
        traces = API + f"/threads/{relay.tid}/traces"
        tokens = [
            None,
            "Bearer invalid",
            relay.token(side="patient"),
            relay.token(actor_type="agent"),
            relay.token(ttl=-1),
            relay.token(key=relay.provider._signing_handle, kid=relay.provider.kid),
        ]
        for token in tokens:
            headers = {"Authorization": token} if token else {}
            assert (
                client.post(API + "/demo/llm-chaos", json={"offline": True}, headers=headers).status_code
                == 403
            )
            assert client.get(traces, headers=headers).status_code == 403
            assert client.get(traces + "?stream=1", headers=headers).status_code == 403
        token = relay.token(participant_id="other")
        assert client.get(traces, headers={"Authorization": token}).status_code == 403
        assert relay.requests[-1].headers["authorization"] == token


def test_hanging_and_persistent_workspace(service):
    path = API + "/hanging/interpret"
    with service() as client:

        def interpret(text, **options):
            return client.post(path, json={"text": text, **options}).json()

        first = interpret("Hang liver MRI multiphasic with prior", current_modality="MR")
        validate_viewer_command(first)
        assert first["params"]["protocol"] == get_canonical_preset("liver-mri-multiphasic-prior")
        assert (
            interpret("Liver window", modality="US", accession=ACCESSION)["error"]["code"] == "INVALID_PARAMS"
        )
        assert interpret("Liver window", current_modality="CT")["command"] == "setWindowPreset"
        assert interpret("undo", last_command_id=first["id"])["params"]["command_id"] == first["id"]
        assert interpret("save as My Layout")["human_gate_required"]
        assert client.get(API + "/workspace/skills").json()["skills"] == []
        assert (
            interpret("save as My Layout", last_command_id=first["id"], save_confirmed=True)["command"]
            == "saveHangingProtocol"
        )
        saved = interpret("apply My Layout")
        assert saved["params"]["protocol"] == {**first["params"]["protocol"], "name": "My Layout"}
        data = {"kind": "preference", "name": "window_preset", "value": "liver"}
        assert client.post(API + "/workspace/skills", json=data).json()["pending"]
        assert client.post(API + "/workspace/skills", json={**data, "human_confirmed": True}).json()["saved"]
        assert interpret("gibberish")["error"]["code"] == "INVALID_PARAMS"
    with service() as client:
        assert len(client.get(API + "/workspace/skills").json()["skills"]) == 2


@pytest.mark.parametrize(
    "field,value",
    [
        ("name", "SYN-MRN-000001"),
        ("name", "Jane Doe"),
        ("name", "DOB 1958-03-14"),
        ("name", "2.25.222"),
        ("token", "Patient/syn-patient-casea"),
        ("callback", "https://example.test"),
        ("description", "MRN123"),
        ("patient_name", "Taylor Example"),
    ],
)
def test_registry_rejects_phi_and_callbacks(service, field, value):
    protocol = deepcopy(get_canonical_preset("cta-pe"))
    name = "My CTA"
    if field == "name":
        name = value
    elif field == "token":
        protocol["viewports"][0]["match"]["description_tokens"].append(value)
    elif field == "description":
        protocol["study_match"]["description_any_of"].append(value)
    else:
        protocol[field] = value
    with service() as client:
        response = client.post(
            API + "/workspace/skills", json={"name": name, "protocol": protocol, "human_confirmed": True}
        )
        assert response.status_code == 422
        assert client.get(API + "/workspace/skills").json()["skills"] == []


def test_findings_and_models(service):
    with service() as client:
        finding = client.post(API + "/findings/draft", json={"study_instance_uid": STUDY}).json()
        assert finding["draft_only"] and finding["human_send_required"]
        assert (finding["category"], finding["accession"], finding["guideline_id"]) == (
            2,
            ACCESSION,
            "acr-actionable-findings-2014",
        )
        assert finding["key_image"]["series_instance_uid"] == SERIES
        assert finding["fhir_refs"] == ["ImagingStudy/syn-img-a001"]
        assert (
            client.post(
                API + "/findings/draft",
                json={"accession": ACCESSION, "key_image": {"sop_instance_uid": "2.25.42"}},
            ).status_code
            == 422
        )
        choices = client.get(API + "/models").json()["models"]
        assert any(c["selected"] for c in choices)
        for provider, model, status in [
            ("openai", "gpt-6.2-sol", 403),
            ("unknown", "xyz", 422),
            ("ollama", "  ", 422),
            ("ollama", "qwen2.5:3b", 200),
        ]:
            assert (
                client.post(API + "/models/select", json={"provider": provider, "model": model}).status_code
                == status
            )
        assert any(
            c["selected"] and c["provider"] == "ollama" for c in client.get(API + "/models").json()["models"]
        )


def test_verified_report_and_preliminary_sr(service, relay):
    path = API + f"/reports/{STUDY}/export"
    with service() as client:
        token = relay.token()
        req = {
            "thread_id": relay.tid,
            "ack_id": relay.ack,
            "include_dicom_sr": True,
            "findings": ["One", "Two"],
        }
        assert client.post(path, json=req).json()["communication_statement"] is None
        result = client.post(path, headers={"Authorization": token}, json=req).json()
        assert result["preliminary"] and result["signed"] is False
        statement = (
            "Category 2 finding communicated electronically to and acknowledged by Taylor Example, NP "
            f"(covering_provider), at 08:03:04 UTC on 2026-01-02; verification {relay.ack}."
        )
        assert result["communication_statement"] == statement
        (proof_req,) = [r for r in relay.requests if "acknowledgment-identity" in r.url.path]
        assert proof_req.headers["authorization"] == token
        sr = dcmread(BytesIO(b64decode(result["dicom_sr"]["base64"])))
        assert (
            sr.StudyInstanceUID == STUDY
            and sr.PreliminaryFlag == "PRELIMINARY"
            and sr.VerificationFlag == "UNVERIFIED"
        )
        assert sr.ContentSequence[-1].TextValue == statement
        relay.bad_signature = True
        assert (
            client.post(path, headers={"Authorization": token}, json=req).json()["communication_statement"]
            is None
        )
        assert client.post(path).json()["communication_statement"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"thread_id": str(uuid4())},
        {"ack_id": str(uuid4())},
        {"actor_credential": "RN"},
        {"actor_role": "radiologist"},
        {"actor_display": "  "},
        {"note": "rad_noted: read back"},
        {"category": 1},
        {"acknowledged_at": "invalid"},
    ],
)
def test_unaccountable_report(service, relay, changes):
    relay.proof.update(changes)
    with service() as client:
        data = client.post(
            API + f"/reports/{STUDY}/export",
            headers={"Authorization": relay.token()},
            json={"thread_id": relay.tid, "ack_id": relay.ack},
        ).json()
        assert data["communication_statement"] is None and data["signed"] is False


async def test_asymmetric_tools(service):
    with service() as client:
        tools = tools_for(client.app.state.sources)
        assert {s.name for s in tools.specs} == {
            "dicomweb_list_series",
            "dicomweb_get_study_metadata",
            "lookup_guideline",
            "interpret_hanging_command",
        }
        for name in ["draft_order", "stage_order", "create_service_request"]:
            assert await tools.call(ToolCall("call", name, {})) == {"error": "TOOL_NOT_PERMITTED"}
        assert (await tools.call(ToolCall("g", "lookup_guideline", {"guideline_id": "../institution"})))[
            "error"
        ] == "INVALID_TOOL_ARGUMENTS"


def test_registered_agent_key_cannot_attest_receipt(service, relay):
    import httpx
    from hilum.llm.signatures import private_handle, sign_envelope

    def dispatch(req):
        if "acknowledgment-identity" in req.url.path:
            key = private_handle(relay.provider.private_jwk(), relay.provider.kid)
            return httpx.Response(200, json=sign_envelope(relay.proof, key, relay.provider.kid))
        return relay.request(req)

    with service(transport=httpx.MockTransport(dispatch)) as client:
        res = client.post(
            API + f"/reports/{STUDY}/export",
            headers={"Authorization": relay.token()},
            json={"thread_id": relay.tid, "ack_id": relay.ack},
        )
        assert res.json()["communication_statement"] is None
