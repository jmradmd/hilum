"""Independent contract checks for the Wave 1 radiologist HTTP and role-event boundaries."""

import asyncio
import json
import re
from base64 import b64decode, urlsafe_b64decode, urlsafe_b64encode
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from threading import Event
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from fastapi.testclient import TestClient
from pydicom import dcmread

from hilum.agents import runner
from hilum.agents.radiologist.app import create_app
from hilum.agents.radiologist.skills import VettedSkillRegistry
from hilum.agents.radiologist.turns import tools_for
from hilum.agents.runner import ClinicalGroundingGate
from hilum.agents.traces import AgentTraceRecorder
from hilum.llm import LLMResponse, ToolCall
from hilum.llm.evidence import validator
from hilum.relay import crypto
from hilum.sdk.py import Ed25519KeyPair, generate_nonce

API = "/r/v1"
STUDY = "2.25.106828933299230927860245623211830043018"
FOLLOWUP_STUDY = "2.25.217428250297711885525422321936146339620"
SERIES = "2.25.293805816332227552931955060229921882078"
SOP = "2.25.847520"
ACCESSION = "SYN-ACC-A001"
PATIENT = "Patient/syn-patient-casea"
GUIDELINE = "acr-actionable-findings-2014"
RAD = {"participant_id": "spec-radiologist", "role": "radiologist", "actor_type": "human"}
AGENT = {"participant_id": "radiologist-agent", "role": "radiologist", "actor_type": "agent"}
PEER = {"participant_id": "spec-provider", "role": "ordering_provider", "actor_type": "agent"}
CLINICIAN = {"participant_id": "spec-clinician", "role": "covering_provider", "actor_type": "human"}
CALLERS = {
    "participant": (CLINICIAN, "clinical"),
    "radiologist": (RAD, "clinical"),
    "patient": ({"participant_id": "spec-patient", "role": "patient", "actor_type": "human"}, "patient"),
    "agent": (AGENT, "clinical"),
    "unrelated": ({**CLINICIAN, "participant_id": "spec-unrelated"}, "clinical"),
}


def json_response(response):
    assert response.status_code == 200, response.text
    return response.json()


class SnapshotTraces(AgentTraceRecorder):
    async def subscribe(self, thread_id):
        # TestClient buffers a stream until it closes. Leave the real HTTP SSE encoder in place.
        for row in await self.list_for_thread(thread_id):
            yield row


class SyntheticRelay:
    def __init__(self):
        self.key = Ed25519PrivateKey.generate()
        self.jwk = crypto.public_jwk(self.key, "hilum-relay")
        self.agent = Ed25519KeyPair.generate("spec-radiologist-key")
        self.peer = Ed25519KeyPair.generate("spec-provider-key")
        self.thread_id, self.ack_id = str(uuid4()), str(uuid4())
        self.category = 1
        self.messages = []
        self.posted = []
        self.proof_requests = []
        self.proof = None

    def headers(self, caller):
        if caller == "anonymous":
            return {}
        actor, side = CALLERS[caller]
        token = crypto.issue_session(self.key, "hilum-relay", {**actor, "side": side, "method": "dev_jwt"})
        return {"Authorization": f"Bearer {token}"}

    def dispatch(self, request):
        path = request.url.path
        if path == "/v1/jwks":
            return httpx.Response(200, json={"keys": [self.jwk, self.peer.public_jwk()]})
        if path == "/v1/dev/login":
            identity = json.loads(request.content)
            token = crypto.issue_session(
                self.key, "hilum-relay", {**identity, "side": "clinical", "method": "dev_jwt"}
            )
            return httpx.Response(200, json={"token": token})
        if path == "/v1/directory/agents":
            if request.method == "POST":
                return httpx.Response(201, json=json.loads(request.content))
            return httpx.Response(
                200, json={"agents": [{**PEER, "kid": self.peer.kid, "public_jwk": self.peer.public_jwk()}]}
            )
        if path == "/v1/threads":
            return httpx.Response(200, json={"threads": []})
        if path == f"/v1/threads/{self.thread_id}":
            # Deliberately return data to every caller so the service must enforce membership.
            return httpx.Response(
                200,
                json={
                    "thread_id": self.thread_id,
                    "accession": ACCESSION,
                    "patient_ref": PATIENT,
                    "category": self.category,
                    "participants": [RAD, CLINICIAN, AGENT, PEER],
                },
            )
        if path == f"/v1/threads/{self.thread_id}/messages":
            if request.method == "POST":
                self.posted.append(json.loads(request.content))
                self.messages.append(self.posted[-1])
                return httpx.Response(202, json={"message_id": self.posted[-1]["message_id"]})
            return httpx.Response(
                200,
                json={
                    "messages": [
                        {"envelope": item, "relay_seq": i} for i, item in enumerate(self.messages, 1)
                    ],
                },
            )
        if path == f"/ext/openpacs/v1/threads/{self.thread_id}/acknowledgment-identity/{self.ack_id}":
            self.proof_requests.append(request)
            return httpx.Response(200, json=self.proof) if self.proof else httpx.Response(404)
        pytest.fail(f"Unexpected upstream request {request.method} {request.url}")


class RecordSelector:
    async def complete(self, request):
        if request.cassette_name == "radiologist.imaging":
            return LLMResponse("Series 4, right popliteal vein compression.", [], "local", "spec-selector", 0, {})
        candidates = json.loads(request.messages[-1].content)["records"]
        ref = "MedicationRequest/syn-medreq-enoxaparin"
        assert ref in candidates
        return LLMResponse(ref, [], "local", "spec-selector", 0, {})


@pytest.fixture
def harness(tmp_path, monkeypatch):
    relay = SyntheticRelay()
    traces = SnapshotTraces(None)
    skills_db = tmp_path / "spec-skills.sqlite3"
    monkeypatch.setenv("APP_PROFILE", "demo")
    monkeypatch.setenv("RAD_AGENT_ID", AGENT["participant_id"])
    monkeypatch.setenv("RELAY_URL", "http://relay.test")
    for name in ("RAD_AGENT_TOKEN", "RAD_REGISTRY_TOKEN", "LLM_CHAOS_OFFLINE"):
        monkeypatch.delenv(name, raising=False)

    @contextmanager
    def start(*, qido=None, **options):
        def dispatch(request):
            if request.url.host == "orthanc.test" and qido:
                return qido(request)
            assert request.url.host == "relay.test", request.url
            return relay.dispatch(request)

        config = dict(
            transport=httpx.MockTransport(dispatch),
            keypair=relay.agent,
            traces=traces,
            skills_path=skills_db,
            router=RecordSelector(),
            listen=False,
            fhir_base="",
            orthanc_url="http://orthanc.test" if qido else "",
        )
        with TestClient(create_app(**(config | options))) as client:
            yield client

    return relay, traces, skills_db, start


@pytest.mark.parametrize("profile", ["prod", "test"])
def test_chaos_route_is_demo_only(harness, monkeypatch, profile):
    relay, _, _, start = harness
    monkeypatch.setenv("APP_PROFILE", profile)
    with start() as client:
        for caller in ("participant", "anonymous"):
            assert (
                client.post(
                    f"{API}/demo/llm-chaos",
                    headers=relay.headers(caller),
                    json={"offline": True},
                ).status_code
                == 404
            )


@pytest.mark.parametrize("caller", ["anonymous", "patient", "agent"])
def test_chaos_requires_a_clinical_human(harness, caller):
    relay, _, _, start = harness
    with start() as client:
        assert (
            client.post(
                f"{API}/demo/llm-chaos",
                headers=relay.headers(caller),
                json={"offline": True},
            ).status_code
            == 403
        )
        result = json_response(
            client.post(f"{API}/chart-qa", json={"accession": ACCESSION, "question": "Why was enoxaparin stopped?"})
        )
        assert result["chaos_offline"] is False


def test_chaos_accepts_both_payloads_and_preserves_record_match(harness):
    relay, _, _, start = harness
    with start() as client:
        for request, enabled in [({"offline": True}, True), ({"llm_chaos_offline": False}, False)]:
            toggle = client.post(f"{API}/demo/llm-chaos", headers=relay.headers("participant"), json=request)
            assert json_response(toggle) == {"offline": enabled, "llm_chaos_offline": enabled}
            result = json_response(
                client.post(
                    f"{API}/chart-qa",
                    json={
                        "accession": ACCESSION,
                        "question": "Why was enoxaparin stopped?",
                    },
                )
            )
            assert result["chaos_offline"] is enabled
            assert result["label"] == "Record match"
            assert result["fhir_refs"] == ["MedicationRequest/syn-medreq-enoxaparin"]
            assert "hematoma" in result["answer"].lower()
            assert result["grounding_gate"] == ("REFUSED" if enabled else "UNLOCKED")
            if enabled:
                assert result["badge"] == "AI offline \u2014 deterministic"


@pytest.mark.parametrize("suffix", ["", "?stream=1"])
@pytest.mark.parametrize("caller", ["anonymous", "patient", "agent", "unrelated"])
def test_trace_feed_denies_nonparticipants(harness, caller, suffix):
    relay, _, _, start = harness
    with start() as client:
        response = client.get(
            f"{API}/threads/{relay.thread_id}/traces{suffix}", headers=relay.headers(caller)
        )
        assert response.status_code == 403


def test_trace_feed_returns_same_scoped_unlock_in_json_and_sse(harness):
    relay, traces, _, start = harness
    other_thread = str(uuid4())
    with start() as client:
        client.portal.call(
            lambda: traces.record(
                thread_id=other_thread,
                in_reply_to=str(uuid4()),
                role="radiologist",
                runtime="native",
                model="",
                tool_name="private_other_thread",
                result={"private": True},
            )
        )
        headers = relay.headers("participant")
        chart = json_response(
            client.post(
                f"{API}/chart-qa",
                headers=headers,
                json={
                    "thread_id": relay.thread_id,
                    "question": "Why was enoxaparin stopped?",
                    "client_request_id": "spec",
                },
            )
        )
        assert chart["grounding_gate"] == "UNLOCKED"
        assert chart["client_request_id"] == "spec"
        path = f"{API}/threads/{relay.thread_id}/traces"
        payload = json_response(client.get(path, headers=headers))
        assert payload["thread_id"] == relay.thread_id
        rows = payload["traces"]
        assert rows and all(row["thread_id"] == relay.thread_id for row in rows)
        (gate,) = [row for row in rows if row["tool_name"] == "grounding_gate"]
        assert gate["status"] == "UNLOCKED"
        assert gate["in_reply_to"] == chart["trigger_id"]
        assert gate["cited_refs"] == ["MedicationRequest/syn-medreq-enoxaparin"]

        stream = client.get(f"{path}?stream=1", headers={**headers, "Accept": "text/event-stream"})
        assert stream.status_code == 200
        assert stream.headers["content-type"].split(";")[0] == "text/event-stream"
        assert stream.headers["cache-control"] == "no-cache"
        events = [json.loads(line.removeprefix("data: ")) for line in stream.text.splitlines() if line]
        assert events == [{**row, "display": f"{row['tool_name']}: {row['status']}"} for row in rows]
        assert any(event["display"] == "grounding_gate: UNLOCKED" for event in events)


def test_health_and_model_selection_contract(harness, monkeypatch):
    relay, _, _, start = harness
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "ollama")
    monkeypatch.setenv("DEMO_MODE", "live")
    monkeypatch.setenv("LIVE_LLM_PROVIDER", "ollama")
    with start(router=None) as client:
        health = json_response(client.get("/healthz"))
        assert health["role"] == "radiologist" and health["ok"] is True
        assert health["contract_version"] == "1.1.0" and health["kid"] == relay.agent.kid
        denied = client.post(f"{API}/models/select", json={"provider": "openai", "model": "gpt-6.2-sol"})
        assert denied.status_code == 403
        model = "qwen2.5:3b"
        json_response(client.post(f"{API}/models/select", json={"provider": "ollama", "model": model}))
        listing = json_response(client.get(f"{API}/models"))["models"]
        assert any(row["provider"] == "ollama" and row["selected"] for row in listing)


@pytest.mark.parametrize(
    "case",
    [
        "MD",
        "DO",
        "PA",
        "NP",
        "no-proof",
        "anonymous",
        "tampered-jws",
        "other-signer",
        "wrong-thread",
        "wrong-ack",
        "readback",
        "RN",
        "radiologist",
        "nameless",
        "stale-category",
        "wrong-export-study",
        "wrong-signed-study",
    ],
)
def test_report_export_requires_matching_accountable_relay_proof(harness, case):
    relay, _, _, start = harness
    valid = case in {"MD", "DO", "PA", "NP"}
    role = "covering_provider" if case in {"DO", "NP"} else "ordering_provider"
    claim = {
        "thread_id": relay.thread_id,
        "ack_id": relay.ack_id,
        "message_id": relay.ack_id,
        "category": 1,
        "actor_display": "Taylor Example",
        "actor_credential": case if valid else "MD",
        "actor_role": role,
        "acknowledged_at": "2026-01-02T23:47:19-06:00",
    }
    claim.update(
        {
            "wrong-thread": {"thread_id": str(uuid4())},
            "wrong-ack": {"ack_id": str(uuid4())},
            "readback": {"note": "rad_noted: synthetic telephone readback"},
            "RN": {"actor_credential": "RN"},
            "radiologist": {"actor_role": "radiologist"},
            "nameless": {"actor_display": " "},
            "stale-category": {"category": 2},
            "wrong-signed-study": {"study_instance_uid": FOLLOWUP_STUDY},
        }.get(case, {})
    )
    if case == "NP":
        claim["study_instance_uid"] = STUDY
    if case != "no-proof":
        key = Ed25519PrivateKey.generate() if case == "other-signer" else relay.key
        relay.proof = crypto.sign(claim, key, "hilum-relay")
    if case == "tampered-jws":
        signature = relay.proof["signature"]
        protected, _, encoded = signature["jws"].split(".")
        raw = bytearray(decode64(encoded))
        raw[0] ^= 1
        signature["jws"] = f"{protected}..{encode64(raw)}"

    study = FOLLOWUP_STUDY if case == "wrong-export-study" else STUDY
    headers = relay.headers("anonymous" if case == "anonymous" else "radiologist")
    with start() as client:
        result = json_response(
            client.post(
                f"{API}/reports/{study}/export",
                headers=headers,
                json={
                    "thread_id": relay.thread_id,
                    "ack_id": relay.ack_id,
                    "accession": ACCESSION,
                    "findings": "Synthetic finding",
                    "include_dicom_sr": True,
                },
            )
        )
    assert result["study_instance_uid"] == study
    assert result["preliminary"] is True
    assert result["signed"] is False
    if case != "anonymous":
        (upstream,) = relay.proof_requests
        assert upstream.headers["authorization"] == headers["Authorization"]
    else:
        assert relay.proof_requests == []
    expected = (
        f"Category 1 finding communicated electronically to and acknowledged by Taylor Example, {case} "
        f"({role}), at 05:47:19 UTC on 2026-01-03; verification {relay.ack_id}."
    )
    assert result["communication_statement"] == (expected if valid else None)
    sr = dcmread(BytesIO(b64decode(result["dicom_sr"]["base64"])))
    assert sr.StudyInstanceUID == study
    assert sr.PreliminaryFlag == "PRELIMINARY" and sr.VerificationFlag == "UNVERIFIED"
    assert [item.TextValue for item in sr.ContentSequence] == (
        ["Synthetic finding", expected] if valid else ["Synthetic finding"]
    )


@pytest.mark.parametrize("preset", ["Liver window", "Lung window", "Bone window"])
def test_ct_window_allowed_on_ct_and_refused_on_ultrasound(harness, preset):
    _, _, _, start = harness
    with start() as client:
        path = f"{API}/hanging/interpret"
        ct = json_response(client.post(path, json={"text": preset, "current_modality": "CT"}))
        assert ct["command"] == "setWindowPreset"
        us = json_response(client.post(path, json={"text": preset, "current_modality": "US"}))
        assert us["ok"] is False and us["error"]["code"] == "INVALID_PARAMS"


def test_hanging_save_requires_explicit_confirmation_and_survives_restart(harness):
    _, _, skills_db, start = harness
    path = f"{API}/hanging/interpret"
    with start() as client:
        layout = json_response(
            client.post(
                path,
                json={
                    "text": "Hang liver MRI multiphasic with prior",
                    "current_modality": "MR",
                },
            )
        )
        assert layout["command"] == "openpacs.applyHangingProtocol"
        assert layout["params"]["protocol"]["prior"]["selector"] == "most_recent_matching"
        undo = json_response(client.post(path, json={"text": "undo", "last_command_id": layout["id"]}))
        assert undo["command"] == "openpacs.undo"
        assert undo["params"]["command_id"] == layout["id"]

        save = {"text": "Save as My Liver Layout", "last_command_id": layout["id"]}
        for flag in ({}, {"save_confirmed": False}):
            gate = json_response(client.post(path, json=save | flag))
            assert gate["human_gate_required"] is True
        for flag in ({"save_confirmed": "true"}, {"human_confirmed": True}):
            assert client.post(path, json=save | flag).status_code == 422
        assert json_response(client.get(f"{API}/workspace/skills")) == {"skills": []}
        confirmed = json_response(client.post(path, json=save | {"save_confirmed": True}))
        assert confirmed["command"] == "saveHangingProtocol"

    expected = {**layout["params"]["protocol"], "name": "My Liver Layout"}
    with start() as client:
        command = json_response(client.post(path, json={"text": "apply my liver layout"}))
        assert command["command"] == "openpacs.applyHangingProtocol"
        assert command["params"]["protocol"] == expected
    registry = VettedSkillRegistry(skills_db)
    try:
        assert registry.resolve("My Liver Layout") == expected
    finally:
        registry.close()


@pytest.mark.parametrize("name", ["Avery Example", STUDY, "SYN-MRN-000001"])
def test_confirmed_hanging_save_cannot_persist_sensitive_names(harness, name):
    _, _, _, start = harness
    path = f"{API}/hanging/interpret"
    with start() as client:
        layout = json_response(client.post(path, json={"text": "Hang liver MRI multiphasic with prior"}))
        assert (
            client.post(
                path,
                json={
                    "text": f"Save as {name}",
                    "last_command_id": layout["id"],
                    "save_confirmed": True,
                },
            ).status_code
            == 422
        )
        assert json_response(client.get(f"{API}/workspace/skills")) == {"skills": []}


def test_findings_draft_survives_qido_401_without_dispatch(harness):
    relay, _, _, start = harness
    requests = []

    def unauthorized(request):
        requests.append(request)
        return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="orthanc"'})

    with start(qido=unauthorized) as client:
        result = json_response(client.post(f"{API}/findings/draft", json={"study_instance_uid": STUDY}))
    (qido,) = requests
    assert qido.method == "GET"
    assert qido.url.path == f"/dicom-web/studies/{STUDY}/series"
    assert qido.headers["accept"] == "application/dicom+json"
    assert result["draft_only"] is True
    assert result["human_send_required"] is True
    assert (result["study_instance_uid"], result["accession"], result["category"]) == (STUDY, ACCESSION, 2)
    assert "right popliteal" in result["summary"].lower()
    assert result["key_image"]["series_instance_uid"] == SERIES
    assert re.fullmatch(r"2\.25\.\d+", result["key_image"]["sop_instance_uid"])
    assert result["fhir_refs"] == ["ImagingStudy/syn-img-a001"]
    assert relay.posted == []


@pytest.mark.parametrize("name", ["draft_order", "stage_order", "create_service_request"])
async def test_radiologist_tools_cannot_write_orders(harness, name):
    _, _, _, start = harness
    with start() as client:
        registry = tools_for(client.app.state.sources)
        assert {tool.name for tool in registry.specs} == {
            "dicomweb_list_series",
            "dicomweb_get_study_metadata",
            "lookup_guideline",
            "interpret_hanging_command",
        }
        assert await registry.call(
            ToolCall(
                "spec-order",
                name,
                {
                    "resourceType": "ServiceRequest",
                    "subject": {"reference": PATIENT},
                    "status": "draft",
                },
            )
        ) == {"error": "TOOL_NOT_PERMITTED"}
        result = await registry.call(
            ToolCall("spec-guideline", "lookup_guideline", {"guideline_id": GUIDELINE})
        )
        assert result["guideline_refs"] == [GUIDELINE]


def encode64(raw):
    return urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def decode64(encoded):
    return urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))


def canonical_ascii(value):
    # All keys and strings in these synthetic cryptographic vectors are ASCII.
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def sign_vector(unsigned, key, kid):
    protected = encode64(canonical_ascii({"alg": "EdDSA", "kid": kid}))
    signature = key.sign(f"{protected}.{encode64(canonical_ascii(unsigned))}".encode("ascii"))
    return unsigned | {
        "signature": {"alg": "EdDSA", "kid": kid, "jws": f"{protected}..{encode64(signature)}"}
    }


def envelope(relay, sender, kind, body):
    now = datetime.now(UTC).isoformat()
    return {
        "contract_version": "1.1.0",
        "thread_id": relay.thread_id,
        "message_id": str(uuid4()),
        "sender": sender,
        "type": kind,
        "body": body,
        "visibility": {"scope": "clinical_only"},
        "sequence": 1,
        "nonce": generate_nonce(),
        "created_at": now,
        "idempotency_key": str(uuid4()),
        "authn": {
            "issuer": "hilum-relay",
            "method": "dev_jwt",
            "auth_time": now,
            "subject_sha256": sha256(canonical_ascii(sender["participant_id"])).hexdigest(),
        },
    }


@pytest.mark.parametrize(
    "evidence", ["verified", "changed-on-reread", "tampered-finding", "tampered-question"]
)
def test_role_socket_publishes_only_grounding_gate_signed_peer_answers(harness, monkeypatch, evidence):
    relay, traces, _, start = harness
    clip = {"series_instance_uid": SERIES, "sop_instance_uid": SOP, "frame": 3}
    finding = sign_vector(
        envelope(
            relay,
            RAD,
            "finding",
            {
                "category": 2,
                "summary": "Acute right popliteal vein DVT",
                "accession": ACCESSION,
                "study_instance_uid": STUDY,
                "key_image": clip,
            },
        ),
        relay.key,
        "hilum-relay",
    )
    question = sign_vector(
        envelope(
            relay,
            PEER,
            "question",
            {
                "text": "Which ultrasound clip documents the reported finding?",
            },
        ),
        relay.peer._signing_handle,
        relay.peer.kid,
    )
    if evidence == "tampered-finding":
        finding["body"]["summary"] = "Changed after signing"
    if evidence == "tampered-question":
        question["body"]["text"] = "Changed after signing"
    relay.messages.extend([finding, question])
    paths, sockets, gate_results = [], [], []
    unlocks, signatures = [], []
    handled = Event()

    def qido(request):
        path = request.url.path
        paths.append(path)
        assert request.method == "GET"
        root = f"/dicom-web/studies/{STUDY}/series"
        assert path in (root, f"{root}/{SERIES}/instances")
        if path == root:
            return httpx.Response(
                200,
                json=[
                    {
                        "0020000E": {"Value": [SERIES]},
                        "00200011": {"Value": [4]},
                        "0008103E": {"Value": ["Right popliteal vein compression"]},
                    }
                ],
            )
        frames = 2 if evidence == "changed-on-reread" and paths.count(path) > 1 else 6
        return httpx.Response(200, json=[{"00080018": {"Value": [SOP]}, "00280008": {"Value": [frames]}}])

    class RoleSocket:
        async def send(self, data):
            frame = json.loads(data)
            assert frame["type"] == "auth"
            claims = crypto.session_claims(frame["token"], relay.jwk)
            assert all(claims[field] == value for field, value in AGENT.items())

        async def __aiter__(self):
            yield json.dumps({"type": "authenticated"})
            event = json.dumps(
                {"type": "message_accepted", "thread_id": relay.thread_id, "envelope": question}
            )
            yield event
            if evidence == "verified":
                yield event
            handled.set()
            await asyncio.Event().wait()

    @asynccontextmanager
    async def connect(url, **kwargs):
        sockets.append(str(url))
        yield RoleSocket()

    verify_and_sign = ClinicalGroundingGate.verify_and_sign
    record = SnapshotTraces.record
    sign = runner.sign_envelope

    async def observe_record(self, **kwargs):
        row = await record(self, **kwargs)
        if row.tool_name == "grounding_gate" and row.status == "UNLOCKED":
            unlocks.append(row.in_reply_to)
        return row

    def observe_sign(unsigned, key, kid):
        assert unlocks == [unsigned["in_reply_to"]]
        signatures.append(unsigned["message_id"])
        return sign(unsigned, key, kid)

    async def observe_gate(self, draft, **kwargs):
        assert not hasattr(draft, "signature")
        result = await verify_and_sign(self, draft, **kwargs)
        gate_results.append(result)
        return result

    monkeypatch.setattr("hilum.sdk.py.client.connect", connect)
    monkeypatch.setattr(ClinicalGroundingGate, "verify_and_sign", observe_gate)
    monkeypatch.setattr(SnapshotTraces, "record", observe_record)
    monkeypatch.setattr(runner, "sign_envelope", observe_sign)
    with start(qido=qido, listen=True) as client:
        assert handled.wait(5), "Role event was not consumed"
        rows = client.portal.call(traces.list_for_thread, relay.thread_id)
    assert sockets == ["ws://relay.test/v1/ws/role"]

    if evidence != "verified":
        assert not relay.posted and not signatures and not unlocks
        assert all(row.status != "UNLOCKED" and row.message_id is None for row in rows)
        if evidence == "changed-on-reread":
            (gate,) = gate_results
            assert not gate.unlocked and rows[-1].status == "REFUSED"
            assert len(paths) == 4
        else:
            assert gate_results == [] and paths == []
        return

    (answer,) = relay.posted
    (gate,) = gate_results
    assert gate.unlocked and answer == gate.signed_envelope
    assert signatures == [answer["message_id"]]
    assert len(paths) == 4
    validator().validate(answer)
    assert answer["contract_version"] == "1.1.0"
    assert answer["thread_id"] == relay.thread_id and answer["in_reply_to"] == question["message_id"]
    assert answer["sender"] == AGENT and answer["type"] == "answer" and answer["sequence"] == 1
    assert answer["authn"]["subject_sha256"] == sha256(canonical_ascii(AGENT["participant_id"])).hexdigest()
    assert answer["visibility"] == {"scope": "clinical_only"}
    assert not {"provenance", "draft_provenance"} & answer.keys()
    assert answer["body"]["answered_by"] == "agent_proposed"
    assert finding["message_id"] in answer["body"]["text"]
    assert answer["body"]["imaging_refs"] == [clip]
    assert answer["body"]["guideline_refs"] == [GUIDELINE]
    assert answer["body"]["context_items"] == [{"fhir_refs": ["ImagingStudy/syn-img-a001"]}]

    assert len(rows) == 3
    assert {row.tool_name for row in rows} == {"dicomweb_list_series", "lookup_guideline", "grounding_gate"}
    assert [row.status for row in rows if row.tool_name == "grounding_gate"] == ["UNLOCKED"]
    assert all(
        row.message_id == answer["message_id"]
        and row.in_reply_to == question["message_id"]
        and row.kid == relay.agent.kid
        for row in rows
    )
    ordered = sorted(rows, key=lambda row: (row.created_at, row.trace_id))
    digest = sha256(canonical_ascii([row.tool_result_sha256 for row in ordered])).hexdigest()
    trigger = question["message_id"][:16]
    assert re.fullmatch(rf"tr:[a-f0-9]{{32}}:{re.escape(trigger)}", answer["idempotency_key"])
    assert answer["idempotency_key"] == f"tr:{digest[:32]}:{trigger}"

    signature = answer["signature"]
    protected, detached, encoded = signature["jws"].split(".")
    assert detached == "" and signature["alg"] == "EdDSA" and signature["kid"] == relay.agent.kid
    assert json.loads(decode64(protected)) == {"alg": "EdDSA", "kid": relay.agent.kid}
    unsigned = {key: value for key, value in answer.items() if key != "signature"}
    public = Ed25519PublicKey.from_public_bytes(decode64(relay.agent.public_jwk()["x"]))
    public.verify(
        decode64(encoded),
        f"{protected}.{encode64(canonical_ascii(unsigned))}".encode("ascii"),
    )
