"""End-to-end unit tests for pre-finding /r/v1/chart-qa via signed :8110 <-> :8120 Hilum A2A."""

from copy import deepcopy
import json

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from hilum.agents.provider.app import create_app as create_provider_app
from hilum.agents.provider.relay import SENDER as PROV_SENDER, Service as ProviderService
from hilum.agents.provider.settings import SEED
from hilum.agents.radiologist.app import create_app as create_rad_app
from hilum.agents.traces import AgentTraceRecorder
from hilum.llm import LLMResponse
from hilum.relay import crypto
from hilum.sdk.py import Ed25519KeyPair

from .conftest import AGENT as RAD_AGENT


class LiveSummaryRouter:
    mode = "live"

    async def complete(self, req):
        content = req.messages[-1].content
        if req.cassette_name == "radiologist.chart-question":
            text = "What is the patient's clinical history?"
        elif "68F" in content:
            text = (
                "68F POD5 right total knee arthroplasty complicated by POD2 surgical-site hematoma "
                "(Hgb 12.4 to 9.1 g/dL), with prophylactic enoxaparin stopped on POD2. "
                "Confirmed moderate iodinated contrast allergy (diffuse urticaria); D-dimer 2,840 ng/mL FEU and eGFR 54 mL/min/1.73m2."
            )
        elif "61M" in content:
            text = (
                "61M presenting for CTA pulmonary arteries due to acute shortness of breath. "
                "History of unprovoked proximal DVT with elevated troponin I (148 ng/L) and NT-proBNP (1,820 pg/mL)."
            )
        elif "54F" in content:
            text = (
                "54F with resistant hypertension undergoing CT abdomen and pelvis. "
                "Chart labs notable for potassium 3.2 mmol/L."
            )
        else:
            text = (
                "63M with compensated cirrhosis undergoing multiphasic liver MRI with prior comparison. "
                "AFP is 42.5 ng/mL with total bilirubin 1.6 mg/dL."
            )
        return LLMResponse(text, [], "openai", "gpt-6.2-astra", 25, {})


def _build_coupled_harness(tmp_path, monkeypatch, *, tamper_provider_sig=False, spoof_same_kid=False):
    relay_priv = Ed25519PrivateKey.generate()
    relay_jwk = crypto.public_jwk(relay_priv, "hilum-relay")
    rad_pair = Ed25519KeyPair.generate("rad-a2a-key")
    prov_pair = rad_pair if spoof_same_kid else Ed25519KeyPair.generate("prov-a2a-key")

    resources = deepcopy(SEED)
    resources["Condition/syn-cond-b1"] = {
        "resourceType": "Condition",
        "id": "syn-cond-b1",
        "subject": {"reference": "Patient/syn-patient-caseb"},
        "clinicalStatus": {"coding": [{"code": "active"}]},
        "code": {"text": "Unprovoked proximal DVT"},
    }
    resources["Condition/syn-cond-c1"] = {
        "resourceType": "Condition",
        "id": "syn-cond-c1",
        "subject": {"reference": "Patient/syn-patient-casec"},
        "clinicalStatus": {"coding": [{"code": "active"}]},
        "code": {"text": "Resistant hypertension"},
    }
    resources["Condition/syn-cond-d1"] = {
        "resourceType": "Condition",
        "id": "syn-cond-d1",
        "subject": {"reference": "Patient/syn-patient-cased"},
        "clinicalStatus": {"coding": [{"code": "active"}]},
        "code": {"text": "Compensated HCV cirrhosis"},
    }
    resources["Observation/syn-obs-d-afp"] = {
        "resourceType": "Observation",
        "id": "syn-obs-d-afp",
        "status": "final",
        "subject": {"reference": "Patient/syn-patient-cased"},
        "effectiveDateTime": "2026-11-16",
        "code": {"text": "Alpha-1-fetoprotein", "coding": [{"system": "http://loinc.org", "code": "1834-1"}]},
        "valueQuantity": {"value": 42.5, "unit": "ng/mL"},
    }

    threads = []

    def relay_handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/v1/jwks":
            return httpx.Response(200, json={"keys": [relay_jwk, rad_pair.public_jwk(), prov_pair.public_jwk()]})
        if path == "/v1/directory/agents":
            if req.method == "POST":
                return httpx.Response(201, json=json.loads(req.content))
            return httpx.Response(
                200,
                json={
                    "agents": [
                        {
                            **RAD_AGENT,
                            "agent_id": RAD_AGENT["participant_id"],
                            "kid": rad_pair.kid,
                            "public_jwk": rad_pair.public_jwk(),
                            "agent_card": {},
                        },
                        {
                            **PROV_SENDER,
                            "agent_id": PROV_SENDER["participant_id"],
                            "kid": prov_pair.kid,
                            "public_jwk": prov_pair.public_jwk(),
                            "agent_card": {},
                        },
                    ]
                },
            )
        if path == "/v1/dev/login":
            ident = json.loads(req.content)
            tok = crypto.issue_session(relay_priv, "hilum-relay", {**ident, "side": "clinical", "method": "dev_jwt"})
            return httpx.Response(200, json={"token": tok})
        if path == "/v1/threads":
            return httpx.Response(200, json={"threads": threads})
        return httpx.Response(404)

    def fhir_handler(req: httpx.Request) -> httpx.Response:
        ref = req.url.path.removeprefix("/fhir/")
        if req.url.params:
            params = dict(req.url.params)
            pid = params.get("patient", "")
            patient_ref = (pid if pid.startswith("Patient/") else f"Patient/{pid}") if pid else None
            ident = params.get("identifier")
            statuses = set(params["status"].split(",")) if "status" in params else None
            entries = []
            for k, res in resources.items():
                if "/_history/" in k or not isinstance(res, dict) or res.get("resourceType") != ref:
                    continue
                owner = (res.get("subject") or res.get("patient") or {}).get("reference")
                if patient_ref and owner != patient_ref:
                    continue
                if ident and not any(
                    i.get("value") == ident or f"{i.get('system', '')}|{i.get('value', '')}" == ident
                    for i in res.get("identifier", [])
                ):
                    continue
                if statuses is not None and res.get("status") not in statuses:
                    continue
                entries.append({"resource": deepcopy(res)})
            return httpx.Response(200, json={"resourceType": "Bundle", "type": "searchset", "entry": entries})
        res = resources.get(ref)
        return httpx.Response(200 if res else 404, json=deepcopy(res) if res else None)

    monkeypatch.setenv("APP_PROFILE", "test")
    monkeypatch.setenv("RELAY_URL", "http://relay.test")
    monkeypatch.setenv("WINTEHR_FHIR_BASE", "http://ehr.test/fhir")
    monkeypatch.setenv("PROVIDER_AGENT_URL", "http://provider.test")
    monkeypatch.delenv("LLM_CHAOS_OFFLINE", raising=False)

    ehr_client = httpx.AsyncClient(transport=httpx.MockTransport(fhir_handler))
    prov_service = ProviderService(
        ehr_client,
        key=prov_pair,
        router=LiveSummaryRouter(),
        relay_transport=httpx.MockTransport(relay_handler),
    )
    prov_app = create_provider_app(service=prov_service)
    prov_asgi = httpx.ASGITransport(app=prov_app)

    async def rad_dispatch(req: httpx.Request) -> httpx.Response:
        if req.url.host == "provider.test":
            resp = await prov_asgi.handle_async_request(req)
            if tamper_provider_sig and resp.status_code == 200:
                raw = await resp.aread()
                body = json.loads(raw)
                body["answer_envelope"]["body"]["text"] += " tampered"
                return httpx.Response(200, json=body)
            return resp
        if req.url.host == "ehr.test":
            return fhir_handler(req)
        if req.url.host == "relay.test":
            return relay_handler(req)
        raise AssertionError(f"Unexpected host {req.url}")

    rad_traces = AgentTraceRecorder(None)
    rad_app = create_rad_app(
        profile="test",
        listen=False,
        router=LiveSummaryRouter(),
        traces=rad_traces,
        keypair=rad_pair,
        fhir_base="http://ehr.test/fhir",
        orthanc_url="",
        skills_path=tmp_path / "skills.sqlite3",
        transport=httpx.MockTransport(rad_dispatch),
    )
    clinician_tok = crypto.issue_session(
        relay_priv,
        "hilum-relay",
        {
            "role": "ordering_provider",
            "actor_type": "human",
            "participant_id": "dr-rostova",
            "actor_display": "Dr. Elena Rostova",
            "actor_credential": "MD",
            "side": "clinical",
            "method": "dev_jwt",
        },
    )
    return rad_app, prov_app, rad_traces, prov_service, rad_pair, prov_pair, ehr_client, clinician_tok, threads


@pytest.mark.parametrize(
    "accession,expected_age_sex,expected_patient",
    [
        ("SYN-ACC-A001", "68F", "Patient/syn-patient-casea"),
        ("SYN-ACC-B001", "61M", "Patient/syn-patient-caseb"),
        ("SYN-ACC-C001", "54F", "Patient/syn-patient-casec"),
        ("SYN-ACC-D002", "63M", "Patient/syn-patient-cased"),
    ],
)
def test_pre_finding_openpacs_chart_qa_uses_signed_a2a_across_all_four_cases(
    tmp_path, monkeypatch, accession, expected_age_sex, expected_patient
):
    rad_app, prov_app, rad_traces, prov_service, rad_pair, prov_pair, ehr_client, clinician_tok, threads = (
        _build_coupled_harness(tmp_path, monkeypatch)
    )
    try:
        with TestClient(rad_app) as rad_client, TestClient(prov_app) as prov_client:
            # Ask BEFORE any finding thread exists (thread_id omitted)
            resp = rad_client.post(
                "/r/v1/chart-qa",
                json={
                    "accession": accession,
                    "question": "What's the clinical history?",
                    "client_request_id": f"pre-{accession}",
                },
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["grounding_gate"] == "UNLOCKED"
            assert data["label"] == "Record match"
            assert data["radiologist_kid"] == rad_pair.kid
            assert data["provider_kid"] == prov_pair.kid
            assert data["radiologist_kid"] != data["provider_kid"]
            assert expected_age_sex in data["answer"]
            assert "\u2014" not in data["answer"]
            assert expected_patient in data["fhir_refs"]
            assert data["cited_refs"] == data["fhir_refs"]
            assert data["client_request_id"] == f"pre-{accession}"

            # Verify zero phantom finding threads in /pr/v1/inbox!
            inbox = prov_client.get("/pr/v1/inbox", headers={"Authorization": f"Bearer {clinician_tok}"})
            assert inbox.status_code == 200
            assert inbox.json()["threads"] == []
            assert threads == []

            # Verify both trace recorders logged UNLOCKED grounding_gate receipts with distinct agent kids!
            tid = data["thread_id"]
            r_rows = rad_client.portal.call(rad_traces.list_for_thread, tid)
            p_rows = rad_client.portal.call(prov_service.traces.list_for_thread, tid)
            assert any(r.tool_name == "grounding_gate" and r.status == "UNLOCKED" and r.kid == rad_pair.kid for r in r_rows)
            assert any(r.tool_name == "grounding_gate" and r.status == "UNLOCKED" and r.kid == prov_pair.kid for r in p_rows)
    finally:
        import asyncio
        asyncio.run(ehr_client.aclose())


def test_radiologist_chart_qa_fails_closed_on_tampered_provider_jws_or_same_kid(tmp_path, monkeypatch):
    for tamper, same_kid in [(True, False), (False, True)]:
        rad_app, _, _, _, _, _, ehr_client, _, _ = _build_coupled_harness(
            tmp_path, monkeypatch, tamper_provider_sig=tamper, spoof_same_kid=same_kid
        )
        try:
            with TestClient(rad_app) as rad_client:
                resp = rad_client.post(
                    "/r/v1/chart-qa",
                    json={"accession": "SYN-ACC-A001", "question": "What's the clinical history?"},
                )
                assert resp.status_code in {422, 502}, resp.text
        finally:
            import asyncio
            asyncio.run(ehr_client.aclose())


def test_a2a_chart_qa_records_real_model_duration_and_replay_badge(tmp_path, monkeypatch):
    rad_app, _, rad_traces, _, _, _, ehr_client, _, _ = _build_coupled_harness(tmp_path, monkeypatch)
    try:
        with TestClient(rad_app) as rad_client:
            rad_app.state.models.mode = "replay"
            resp = rad_client.post(
                "/r/v1/chart-qa",
                json={"accession": "SYN-ACC-A001", "question": "What's the clinical history?"},
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["badge"] == "REPLAY"
            rows = rad_client.portal.call(rad_traces.list_for_thread, data["thread_id"])
            assert all(r.model != "a2a-chart-qa" for r in rows)
            q_row = next(r for r in rows if r.tool_name == "a2a_chart_question")
            v_row = next(r for r in rows if r.tool_name == "verify_provider_a2a_answer")
            assert q_row.duration_ms >= 25
            assert q_row.runtime == "replay"
            assert v_row.duration_ms >= 1
            assert v_row.model == q_row.model
            assert v_row.runtime == "replay"
    finally:
        import asyncio
        asyncio.run(ehr_client.aclose())


def test_a2a_chart_qa_rejects_unlisted_directory_key_and_missing_tr_binding(tmp_path, monkeypatch):
    from hilum.llm.signatures import private_handle, sign_envelope

    for mode in ("empty_directory", "bad_tr_key"):
        rad_app, _, _, _, _, prov_pair, ehr_client, _, _ = _build_coupled_harness(tmp_path, monkeypatch)
        try:
            with TestClient(rad_app) as rad_client:
                base_handler = rad_app.state.sources.http._transport.handler

                async def patched(req: httpx.Request) -> httpx.Response:
                    resp = base_handler(req)
                    if hasattr(resp, "__await__"):
                        resp = await resp
                    if mode == "empty_directory" and req.url.path == "/v1/directory/agents" and req.method == "GET":
                        return httpx.Response(200, json={"agents": []})
                    if mode == "bad_tr_key" and req.url.host == "provider.test":
                        raw = await resp.aread()
                        body = json.loads(raw)
                        env = dict(body["answer_envelope"])
                        env.pop("signature", None)
                        env["idempotency_key"] = "not-a-tr-binding-key"
                        handle = private_handle(prov_pair.private_jwk(), prov_pair.kid)
                        body["answer_envelope"] = sign_envelope(env, handle, prov_pair.kid)
                        return httpx.Response(200, json=body)
                    return resp

                rad_app.state.sources.http._transport.handler = patched
                resp = rad_client.post(
                    "/r/v1/chart-qa",
                    json={"accession": "SYN-ACC-A001", "question": "What's the clinical history?"},
                )
                assert resp.status_code == 422, f"{mode}: {resp.status_code} {resp.text}"
        finally:
            import asyncio
            asyncio.run(ehr_client.aclose())


async def test_turns_with_traces_rebinds_chaos_check():
    from hilum.agents.radiologist.sources import Sources
    from hilum.agents.radiologist.turns import Turns

    orig_traces = AgentTraceRecorder(None)
    tx_traces = AgentTraceRecorder(None)
    await tx_traces.set_chaos_offline(True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(404))) as hc:
        turns = Turns(Sources(hc, fhir="", orthanc="", seed_allowed=True), orig_traces, LiveSummaryRouter(),
                      Ed25519KeyPair.generate("rad-chaos"), "radiologist-agent", "test")
        bound = turns.with_traces(tx_traces)
        assert await turns.gate.chaos_check() is False
        assert await bound.gate.chaos_check() is True

