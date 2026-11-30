import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest

from hilum.agents.traces import AgentTraceRecorder, derive_trace_idempotency_key
from hilum.llm import LLMResponse
from hilum.llm.evidence import validator
from hilum.relay import crypto
from hilum.sdk.py import generate_nonce, sign_envelope, subject_hash, verify_envelope_or_raise

from .conftest import ACCESSION, PATIENT, PROVIDER, RAD, SERIES, STUDY

SOP = "2.25.12345678987654321"


def envelope(relay, sender, kind, body, seq=1):
    stamp = datetime.now(UTC).isoformat()
    authn = {
        "issuer": "hilum-relay",
        "method": "dev_jwt",
        "auth_time": stamp,
        "subject_sha256": subject_hash(sender["participant_id"]),
    }
    return dict(
        contract_version="1.1.0",
        thread_id=relay.tid,
        message_id=str(uuid4()),
        sender=sender,
        authn=authn,
        type=kind,
        body=body,
        sequence=seq,
        nonce=generate_nonce(),
        created_at=stamp,
        idempotency_key=str(uuid4()),
        visibility={"scope": "clinical_only"},
    )


def pair(relay, key_image=None):
    finding = envelope(
        relay,
        RAD,
        "finding",
        {
            "category": 2,
            "summary": "Acute right popliteal vein DVT",
            "accession": ACCESSION,
            "study_instance_uid": STUDY,
            **({"key_image": key_image} if key_image else {}),
        },
    )
    finding = crypto.sign(finding, relay.key, "hilum-relay")
    question = sign_envelope(
        envelope(relay, PROVIDER, "question", {"text": "Which ultrasound clip confirms the DVT?"}),
        relay.provider,
    )
    relay.messages.extend([finding, question])
    return finding, question


@pytest.mark.parametrize("live", [True, False])
async def test_grounded_a2a_answer_concurrent_duplicate_and_reconnect(service, relay, live):
    traces = AgentTraceRecorder(None)
    paths = []

    def dispatch(req):
        path = req.url.path
        if req.url.host != "orthanc":
            return relay.request(req)
        assert req.headers["accept"] == "application/dicom+json"
        paths.append(path)
        if path == f"/dicom-web/studies/{STUDY}/series":
            return httpx.Response(
                200,
                json=[
                    {
                        "0020000E": {"Value": [SERIES]},
                        "00200011": {"Value": [4]},
                        "0008103E": {"Value": ["R popliteal vein, compression"]},
                    }
                ],
            )
        assert path == f"/dicom-web/studies/{STUDY}/series/{SERIES}/instances"
        return httpx.Response(200, json=[{"00080018": {"Value": [SOP]}, "00280008": {"Value": [12]}}])

    finding, q = pair(
        relay, {"series_instance_uid": SERIES, "sop_instance_uid": SOP, "frame": 3} if live else None
    )
    with service(
        transport=httpx.MockTransport(dispatch), orthanc_url="http://orthanc" if live else "", traces=traces
    ) as client:
        state = client.app.state
        async with state.relay.client("agent-session") as session:
            relay.lose_reply = True
            with pytest.raises(httpx.ReadTimeout):
                await state.worker.handle(session, q, q["authn"])
            await asyncio.gather(*(state.worker.handle(session, q, q["authn"]) for _ in range(3)))
            assert len(relay.messages) == 3
            answer = relay.messages[-1]
            validator().validate(answer)
            verify_envelope_or_raise(answer, relay.rad.public_jwk())
            assert (
                answer["in_reply_to"] == q["message_id"]
                and answer["sequence"] == 1
                and answer["type"] == "answer"
            )
            assert answer["body"]["answered_by"] == "agent_proposed"
            assert "provenance" not in answer and "draft_provenance" not in answer
            assert finding["message_id"] in answer["body"]["text"] and "Series 4" in answer["body"]["text"]
            (image,) = answer["body"]["imaging_refs"]
            assert image["series_instance_uid"] == SERIES
            if live:
                assert image["sop_instance_uid"] == SOP and image["frame"] == 3
                assert paths.count(f"/dicom-web/studies/{STUDY}/series/{SERIES}/instances") == 2
            else:
                assert image["sop_instance_uid"].startswith("2.25.") and paths == []
            assert answer["body"]["guideline_refs"] == ["acr-actionable-findings-2014"]
            assert answer["body"]["context_items"] == [{"fhir_refs": ["ImagingStudy/syn-img-a001"]}]
            rows = await traces.list_for_thread(relay.tid)
            assert [r.tool_name for r in rows] == [
                "dicomweb_list_series",
                "lookup_guideline",
                "grounding_gate",
            ]
            assert rows[-1].status == "UNLOCKED"
            assert all(r.kid == relay.rad.kid and r.message_id == answer["message_id"] for r in rows)
            assert answer["idempotency_key"] == derive_trace_idempotency_key(
                [r.tool_result_sha256 for r in rows], q["message_id"]
            )
            assert answer["idempotency_key"].split(":")[-1] == q["message_id"][:16]
            _, q2 = pair(relay)
            await state.worker.catch_up(session, relay.tid, q["authn"])
            assert (
                relay.messages[-1]["sequence"] == 2 and relay.messages[-1]["in_reply_to"] == q2["message_id"]
            )


@pytest.mark.parametrize(
    "corrupt", ["finding", "question", "audience", "absent", "wrong_patient", "wrong_sop", "chaos"]
)
async def test_no_answer_without_verified_question_finding_and_clip(service, relay, corrupt):
    traces = AgentTraceRecorder(None)
    f, q = pair(relay, {"sop_instance_uid": "2.25.13"} if corrupt == "wrong_sop" else None)
    if corrupt == "finding":
        f["body"]["summary"] = "Changed finding"
    elif corrupt == "question":
        q["body"]["text"] = "Changed request"
    elif corrupt == "audience":
        q["visibility"]["scope"] = "all_participants"
    elif corrupt == "absent":
        relay.messages.remove(f)
    elif corrupt == "wrong_patient":
        relay.thread["patient_ref"] = "Patient/syn-patient-caseb"
    elif corrupt == "chaos":
        await traces.set_chaos_offline(True)
    with service(traces=traces) as client:
        state = client.app.state
        async with state.relay.client("agent-session") as session:
            await state.worker.handle(session, q, q["authn"])
    assert not any(m["type"] == "answer" for m in relay.messages)
    assert not any(r.status == "UNLOCKED" for r in await traces.list_for_thread(relay.tid))


def test_sse_content_and_authorization(service, relay):
    class FiniteTraces(AgentTraceRecorder):
        async def subscribe(self, thread_id):
            for row in await self.list_for_thread(thread_id):
                yield row

    with service(traces=FiniteTraces(None)) as client:
        headers = {"Authorization": relay.token()}
        qa = client.post(
            "/r/v1/chart-qa", headers=headers, json={"thread_id": relay.tid, "question": "Creatinine?"}
        )
        assert qa.json()["grounding_gate"] == "UNLOCKED"
        result = client.get(f"/r/v1/threads/{relay.tid}/traces?stream=1", headers=headers)
        assert result.headers["content-type"].startswith("text/event-stream")
        assert result.headers["cache-control"] == "no-cache" and result.headers["x-accel-buffering"] == "no"
        events = [json.loads(chunk.removeprefix("data: ")) for chunk in result.text.strip().split("\n\n")]
        assert events[-1]["display"] == "grounding_gate: UNLOCKED" and events[-1]["kid"] == relay.rad.kid
        assert events[-1]["cited_refs"] == ["Observation/syn-obs-creatinine"]


def test_live_fhir_independent_read_detects_change(service, relay):
    reads = []
    resource = {
        "resourceType": "Observation",
        "id": "obs1",
        "subject": {"reference": PATIENT},
        "status": "final",
        "code": {"text": "Creatinine"},
        "valueQuantity": {"value": 1.1, "unit": "mg/dL"},
    }

    def dispatch(req):
        if req.url.host != "fhir":
            return relay.request(req)
        reads.append(req.url.path)
        if req.url.path.endswith("/obs1"):
            value = 1.1 if reads.count("/Observation/obs1") == 1 else 1.9
            return httpx.Response(200, json={**resource, "valueQuantity": {"value": value, "unit": "mg/dL"}})
        assert req.url.params["patient"] == PATIENT
        return httpx.Response(
            200,
            json={
                "resourceType": "Bundle",
                "entry": [{"resource": resource}] if req.url.path == "/Observation" else [],
            },
        )

    with service(fhir_base="http://fhir", transport=httpx.MockTransport(dispatch)) as client:
        result = client.post(
            "/r/v1/chart-qa", json={"patient_ref": PATIENT, "question": "Creatinine?"}
        ).json()
        assert result["grounding_gate"] == "REFUSED" and not result["fhir_refs"]
        assert reads.count("/Observation/obs1") == 2


@pytest.mark.parametrize(
    "payload,status",
    [
        ({"command": "setLayout", "params": {"rows": 2, "columns": 1}}, "setLayout"),
        ({"command": "setWindowPreset", "params": {"preset": "lung"}}, "INVALID_PARAMS"),
        ({"command": "setLayout", "params": {"rows": 2, "columns": 1, "callback": "bad"}}, "INVALID_PARAMS"),
        ({"command": "saveHangingProtocol", "params": {"name": "My CT"}}, "INVALID_PARAMS"),
    ],
)
def test_model_hanging_output_is_data_only(service, payload, status):
    class Router:
        async def complete(self, request):
            return LLMResponse(json.dumps(payload), [], "local", "test", 0, {})

    with service(router=Router()) as client:
        result = client.post(
            "/r/v1/hanging/interpret", json={"text": "an unknown utterance", "current_modality": "US"}
        ).json()
        assert result.get("error", {}).get("code", result["command"]) == status


def test_lifespan_registers_public_key_and_answers_role_socket(service, relay, monkeypatch):
    from contextlib import asynccontextmanager
    from threading import Event
    from hilum.relay.crypto import issue_session, session_claims

    _, q = pair(relay)
    ready = Event()
    card, frames, urls = [], [], []
    tokens = {}

    def dispatch(req):
        path = req.url.path
        if path == "/v1/dev/login":
            identity = json.loads(req.content)
            token = issue_session(
                relay.key, "hilum-relay", {**identity, "method": "dev_jwt", "side": "clinical"}
            )
            tokens[identity["role"]] = token
            return httpx.Response(200, json={"token": token})
        if path == "/v1/directory/agents" and req.method == "POST":
            assert req.headers["authorization"] == "Bearer " + tokens["admin"]
            card.append(json.loads(req.content))
            return httpx.Response(201, json=card[-1])
        if path == "/v1/threads":
            # The question arrives just after this subscription's catch-up snapshot.
            assert req.headers["authorization"] == "Bearer " + tokens["radiologist"]
            return httpx.Response(200, json={"threads": []})
        response = relay.request(req)
        if req.method == "POST" and path.endswith("/messages"):
            ready.set()
        return response

    class Socket:
        async def send(self, data):
            frames.append(json.loads(data))

        async def __aiter__(self):
            yield json.dumps({"type": "authenticated"})
            yield json.dumps({"type": "message_accepted", "thread_id": relay.tid, "envelope": q})
            await asyncio.Event().wait()

    @asynccontextmanager
    async def connect(url, **kwargs):
        urls.append(url)
        yield Socket()

    monkeypatch.setattr("hilum.sdk.py.client.connect", connect)
    with service(listen=True, transport=httpx.MockTransport(dispatch)):
        assert ready.wait(3)
        assert urls[0].endswith("/v1/ws/role") and frames[0]["type"] == "auth"
        assert session_claims(frames[0]["token"], relay.issuer)["actor_type"] == "agent"
        (registration,) = card
        assert registration["agent_card"]["agent_id"] == "radiologist-agent"
        assert registration["public_jwk"] == relay.rad.public_jwk() and "d" not in registration["public_jwk"]
        answer = relay.messages[-1]
        assert answer["authn"]["subject_sha256"] == subject_hash("radiologist-agent")
        assert answer["in_reply_to"] == q["message_id"]
        verify_envelope_or_raise(answer, relay.rad.public_jwk())


def test_missing_live_instances_cannot_be_replaced_with_seed(service):
    def dispatch(req):
        if req.url.path.endswith("/series"):
            return httpx.Response(200, json=[{"0020000E": {"Value": [SERIES]}, "00200011": {"Value": [4]}}])
        assert req.url.path.endswith("/instances")
        return httpx.Response(503)

    with service(orthanc_url="http://orthanc", transport=httpx.MockTransport(dispatch)) as client:
        res = client.post("/r/v1/findings/draft", json={"accession": ACCESSION})
        assert res.status_code == 422


def test_live_model_selects_only_a_reverified_patient_record(service):
    class Router:
        async def complete(self, req):
            assert not req.tools
            options = json.loads(req.messages[-1].content)
            assert "Observation/syn-obs-egfr" in options["records"]
            assert options["question"] == "What is the renal filtration estimate?"
            return LLMResponse("Observation/syn-obs-egfr", [], "local", "selector", 0, {})

    with service(router=Router()) as client:
        res = client.post(
            "/r/v1/chart-qa",
            json={"question": "What is the renal filtration estimate?", "accession": ACCESSION},
        )
        assert res.json()["grounding_gate"] == "UNLOCKED"
        assert res.json()["fhir_refs"] == ["Observation/syn-obs-egfr"] and "54" in res.json()["answer"]


async def test_guideline_changed_after_tool_receipt_refuses_signature(service, relay, monkeypatch):
    from hilum.agents.radiologist import turns

    original = turns.guideline
    reads = 0

    def guideline(identifier):
        nonlocal reads
        reads += 1
        result = original(identifier)
        if reads == 2:
            result["guideline"]["source"] = "Changed after lookup"
        return result

    monkeypatch.setattr(turns, "guideline", guideline)
    traces = AgentTraceRecorder(None)
    _, question = pair(relay)
    with service(traces=traces) as client:
        state = client.app.state
        async with state.relay.client("agent-session") as session:
            await state.worker.handle(session, question, question["authn"])
    assert reads == 2 and relay.messages[-1] == question
    rows = await traces.list_for_thread(relay.tid)
    assert rows[-1].tool_name == "grounding_gate" and rows[-1].status == "REFUSED"
    assert all(r.message_id is None for r in rows)
