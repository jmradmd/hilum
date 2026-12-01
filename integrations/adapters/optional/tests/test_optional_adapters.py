import asyncio
import hashlib
import hmac
import json
from unittest.mock import Mock
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from integrations.adapters.optional import create_optional_app, fhircast, hl7v2


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("MLLP_DISABLED", "1")
    with TestClient(create_optional_app(), follow_redirects=False) as test_client:
        yield test_client


def segment(name, fields):
    return "|".join([name, *(fields.get(i, "") for i in range(1, max(fields) + 1))])


def message(kind, *segments):
    return "\r".join([
        rf"MSH|^~\&|SENDER|FAC|HILUM|PACS|20260102030405-0600||{kind}|ctrl-1|P|2.5.1",
        "PID|1||OTHER^^^SYN^PI~SYN-MRN^^^SYN^MR",
        *segments, "",
    ])


def test_http_and_real_mllp_use_the_same_gate(monkeypatch):
    monkeypatch.delenv("MLLP_DISABLED", raising=False)
    monkeypatch.setenv("MLLP_HOST", "127.0.0.1")
    monkeypatch.setenv("MLLP_PORT", "0")
    app = create_optional_app()
    adt = message("ADT^A04", segment("PV1", {2: "O", 19: "SYN-VISIT"}))
    unsupported = message("ADT^A01")

    async def exchange(port):
        async with asyncio.timeout(5):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                # TCP may split frames and may deliver several back-to-back.
                writer.write(b"\x0b" + adt[:12].encode())
                await writer.drain()
                writer.write(adt[12:].encode() + b"\x1c\r\x0b" + unsupported.encode() + b"\x1c\r")
                await writer.drain()
                return [await reader.readuntil(b"\x1c\r"), await reader.readuntil(b"\x1c\r")]
            finally:
                writer.close()
                await writer.wait_closed()

    with TestClient(app) as client:
        response = client.post("/hl7v2/ingest", json={"message": adt})
        assert response.status_code == 200
        assert response.json()["event"] == {
            "type": "status", "code": "arrived", "status": "arrived", "message_type": "ADT^A04",
            "control_id": "ctrl-1", "timestamp": "2026-01-02T03:04:05-06:00", "patient_mrn": "SYN-MRN",
            "accession": "SYN-VISIT", "visit_number": "SYN-VISIT",
        }
        assert "\rMSA|AA|ctrl-1\r" in response.json()["ack"]
        success, error = client.portal.call(exchange, app.state.mllp_port)
        assert success.startswith(b"\x0bMSH") and b"\rMSA|AA|ctrl-1\r" in success
        assert error.startswith(b"\x0bMSH") and b"\rMSA|AE|ctrl-1|" in error
        negative = client.post("/hl7v2/ingest", content="nonsense")
        assert negative.status_code == 400
        assert "\rMSA|AE|" in negative.json()["ack"]
    assert app.state.mllp_port is None


@pytest.mark.parametrize("kind", ["ORM^O01", "OMI^O23"])
def test_hl7v2_order_mapping(client, kind):
    response = client.post("/hl7v2/ingest", content=message(
        kind, "ORC|NW|PLACER|SYN-ACC", segment("OBR", {4: "CT^Study^LN", 13: r"Pain \F\ fever"}),
        "NTE|1||Synthetic order note",
    ))
    assert response.status_code == 200
    order = response.json()["event"]
    assert order["type"] == "order" and order["order_control"] == "NW" and order["accession"] == "SYN-ACC"
    assert order["procedure_code"] == "CT" and order["clinical_indication"] == "Pain | fever\nSynthetic order note"


def test_hl7v2_result_sections_and_observation_status(client):
    response = client.post("/hl7v2/ingest", content=message(
        "ORU^R01", segment("OBR", {3: "SYN-ACC", 25: "F"}),
        segment("OBX", {2: "TX", 3: "18782-3^Findings^LN", 5: "Finding one~Finding two", 11: "F"}),
        "NTE|1||Finding note",
        segment("OBX", {2: "FT", 3: "19005-8^Impression^LN", 5: "Synthetic impression", 11: "F"}),
    ))
    assert response.status_code == 200
    result = response.json()["event"]
    assert result["type"] == "result" and result["accession"] == "SYN-ACC"
    assert result["observation_status"] == "F" and result["findings"] == "Finding one\nFinding two\nFinding note"
    assert result["impression"] == "Synthetic impression"


@pytest.mark.parametrize("second_pid", [False, True])
async def test_hl7v2_two_result_groups_bind_to_only_one_patient(client, second_pid):
    observation = segment("OBX", {2: "TX", 3: "18782-3", 5: "Synthetic result", 11: "F"})
    groups = ["OBR|1||SYN-A", observation]
    if second_pid:
        groups.append("PID|2||SYN-SECOND")
    raw = message("ORU^R01", *groups, "OBR|2||SYN-B", observation)
    response = client.post("/hl7v2/ingest", content=raw)
    ack = "\rMSA|AE|ctrl-1|" if second_pid else "\rMSA|AA|ctrl-1\r"
    assert response.status_code == (400 if second_pid else 200)
    assert ack in response.json()["ack"]
    if second_pid:
        assert "event" not in response.json()
    else:
        event = response.json()["event"]
        assert event["patient_mrn"] == "SYN-MRN"
        assert [result["accession"] for result in event["results"]] == ["SYN-A", "SYN-B"]

    reader = asyncio.StreamReader()
    reader.feed_data(hl7v2.SB + raw.encode() + hl7v2.END)
    reader.feed_eof()
    writer = Mock(spec=asyncio.StreamWriter)
    await hl7v2.mllp_connection(reader, writer)
    writer.write.assert_called_once()
    assert ack.encode() in writer.write.call_args.args[0]


async def test_mllp_idle_frame_read_closes_connection(monkeypatch):
    timeout = asyncio.timeout

    def immediate_timeout(seconds):
        assert seconds == 30
        return timeout(0)

    monkeypatch.setattr(asyncio, "timeout", immediate_timeout)
    reader = asyncio.StreamReader()
    reader.feed_data(hl7v2.SB)
    writer = Mock(spec=asyncio.StreamWriter)
    await asyncio.wait_for(hl7v2.mllp_connection(reader, writer), 1)
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()
    writer.write.assert_not_called()


@pytest.mark.parametrize("path", ["/hub", "/hub/case", "/fhir/subscriptions/sub-1/notify"])
@pytest.mark.parametrize("declared", [False, True])
async def test_adapter_body_limit_stops_reading(path, declared):
    limit = 1024 * 1024
    reads = []

    async def chunks():
        for chunk in (b" " * limit, b" ", b"trailing data"):
            reads.append(len(chunk))
            yield chunk

    headers = {"Content-Length": str(limit + 1 + len(b"trailing data"))} if declared else {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_optional_app()), base_url="http://test") as client:
        response = await client.post(path, headers=headers, content=chunks())
    assert response.status_code == 413
    assert reads == ([] if declared else [limit, 1])


def test_fhircast_accepts_exact_body_limit(client):
    event = b'{"event":"Patient-open"}'
    assert client.post("/hub/case", content=event.ljust(1024 * 1024)).status_code == 200


def test_fhir_subscription_signatures_and_idempotency(client, monkeypatch):
    path = "/fhir/subscriptions/sub-1/notify"
    bundle = {
        "resourceType": "Bundle", "id": "notice-1", "type": "subscription-notification", "entry": [
            {"resource": {"resourceType": "SubscriptionStatus", "type": "event-notification",
                          "subscription": {"reference": "Subscription/sub-1"},
                          "notificationEvent": [{"focus": {"reference": "ImagingStudy/study-1"}}]}},
            {"resource": {"resourceType": "ImagingStudy", "id": "study-1"}},
        ],
    }

    def credentials(obj):
        body = json.dumps(obj).encode()
        return body, {"X-Hub-Signature-256": "sha256=" + hmac.new(b"test-key", body, hashlib.sha256).hexdigest()}

    monkeypatch.delenv("FHIR_SUBSCRIPTION_HMAC_SECRET", raising=False)
    body, headers = credentials(bundle)
    assert client.post(path, content=body, headers=headers).status_code == 503
    monkeypatch.setenv("FHIR_SUBSCRIPTION_HMAC_SECRET", "test-key")
    assert client.post(path, content=body).status_code == 401
    assert client.post(path, content=body, headers={"X-Hilum-Signature": "0" * 64}).status_code == 403
    assert client.post(path, content=body + b" ", headers=headers).status_code == 403
    result = client.post(path, content=body, headers=headers)
    assert result.status_code == 200 and result.json()["duplicate"] is False
    assert result.json()["event"]["focus"] == ["ImagingStudy/study-1"]
    assert client.post(path, content=body, headers=headers).json()["duplicate"] is True
    body, headers = credentials({**bundle, "timestamp": "2026-01-01T00:00:00Z"})
    assert client.post(path, content=body, headers=headers).status_code == 409
    body, headers = credentials({"resourceType": "Bundle", "type": "history", "entry": [
        {"resource": {"resourceType": "DiagnosticReport", "id": "synthetic-report"}},
    ]})
    history = client.post(path, content=body, headers={"X-Hilum-Signature": next(iter(headers.values()))})
    assert history.json()["event"]["resource_refs"] == ["DiagnosticReport/synthetic-report"]


def test_fhircast_subscription_and_version_guard(client):
    metadata = client.get("/.well-known/fhircast-configuration").json()
    assert metadata["hubUrl"].endswith("/hub") and metadata["fhircastVersion"] == "3.0.0"
    assert metadata["websocketSupport"] is True and "DiagnosticReport-update" in metadata["eventsSupported"]
    sub = client.post("/hub", data={
        "hub.mode": "subscribe", "hub.topic": "case", "hub.events": "DiagnosticReport-open,DiagnosticReport-update",
        "hub.channel.type": "websocket", "hub.lease": "120",
    })
    assert sub.status_code == 202
    endpoint = sub.json()["hub.channel.endpoint"]
    with client.websocket_connect(urlsplit(endpoint).path) as socket:
        assert socket.receive_json()["hub.topic"] == "case"
        opened = client.post("/hub/case", json={"event": {"hub.event": "DiagnosticReport-open", "context": []}})
        version = opened.json()["versionId"]
        assert opened.status_code == 200 and socket.receive_json()["event"]["context.versionId"] == version
        stale = client.post("/hub/case", json={"event": "DiagnosticReport-update", "context": {"versionId": "0"}})
        assert stale.status_code == 409
        put = {"event": {"hub.event": "DiagnosticReport-update", "context.versionId": version, "context": []}}
        assert client.post("/hub/case", json={**put, "versionId": "0"}).status_code == 409
        updated = client.post("/hub/case", json=put)
        assert updated.status_code == 200 and int(updated.json()["versionId"]) == int(version) + 1
        assert socket.receive_json()["event"]["context.priorVersionId"] == version
        assert client.post("/hub/case", json=put).status_code == 409
        removed = client.post("/hub", data={
            "hub.mode": "unsubscribe", "hub.topic": "case", "hub.channel.type": "websocket",
            "hub.channel.endpoint": endpoint,
        })
        assert removed.status_code == 200 and socket.receive()["type"] == "websocket.close"


def test_fhircast_rest_hook_requires_configured_destination(client, monkeypatch):
    request = {
        "hub.mode": "subscribe", "hub.topic": "case", "hub.events": "Patient-open",
        "hub.channel.type": "rest-hook", "hub.callback": "https://subscriber.example.test/receive",
    }
    monkeypatch.delenv("FHIRCAST_REST_HOOK_CALLBACKS", raising=False)
    assert client.post("/hub", json=request).status_code == 403
    monkeypatch.setenv("FHIRCAST_REST_HOOK_CALLBACKS", request["hub.callback"])
    accepted = client.post("/hub", json=request)
    assert accepted.status_code == 202 and accepted.json()["hub.callback"] == request["hub.callback"]
    assert client.post("/hub", json={**request, "hub.mode": "unsubscribe"}).status_code == 200


def test_fhircast_capacity_preserves_leases_and_allows_renewal(client):
    params = {"hub.mode": "subscribe", "hub.topic": "case", "hub.events": "Patient-open", "hub.channel.type": "websocket"}
    endpoint = client.post("/hub", json=params).json()["hub.channel.endpoint"]
    hub = client.app.state.fhircast_hub
    hub.subscriptions.update({f"token-{i}": fhircast.Subscription("other", frozenset(), float("inf")) for i in range(1023)})
    assert client.post("/hub", json=params).status_code == 503
    renewal = {**params, "hub.channel.endpoint": endpoint}
    assert client.post("/hub", json=renewal).json()["hub.channel.endpoint"] == endpoint
    assert len(hub.subscriptions) == 1024
    hub.subscriptions["token-0"].expires = 0
    assert client.post("/hub", json=params).status_code == 202
    assert len(hub.subscriptions) == 1024 and "token-0" not in hub.subscriptions


def test_fhircast_evicts_least_recently_used_version(client):
    hub = client.app.state.fhircast_hub = fhircast.Hub()
    hub.versions.update((f"topic-{i}", 1) for i in range(4096))
    assert client.post("/hub/topic-0", json={"event": "Patient-open"}).json()["versionId"] == "2"
    assert client.post("/hub/new", json={"event": "Patient-open"}).json()["versionId"] == "1"
    assert len(hub.versions) == 4096
    assert hub.versions["topic-0"] == 2 and "topic-1" not in hub.versions


def test_iid_launch_and_redirect(client):
    response = client.get("/iid/launch?requestType=STUDY&studyUID=2.25.123%2C2.25.124&viewerType=IHE_BIR&format=json")
    assert response.json() == {"url": "/openpacs?StudyInstanceUIDs=2.25.123%2C2.25.124&viewerType=IHE_BIR"}
    response = client.get("/iid/launch?requestType=PATIENT&patientID=SYN%5E%5E%5EHospital")
    assert response.status_code == 303 and response.headers["location"] == "/openpacs?patientId=SYN%5E%5E%5EHospital"
    response = client.get("/iid/launch?requestType=STUDY&accessionNumber=SYN-ACC")
    assert response.headers["location"] == "/openpacs?accessionNumber=SYN-ACC"


@pytest.mark.parametrize(("iid_selector", "viewer_selector"), [
    ({"requestType": "STUDY", "studyUID": "2.25.123,2.25.124"}, {"StudyInstanceUIDs": "2.25.123,2.25.124"}),
    ({"requestType": "STUDY", "accessionNumber": "SYN-ACC"}, {"accessionNumber": "SYN-ACC"}),
    ({"requestType": "PATIENT", "patientID": "SYN^^^Hospital&2.25&ISO"}, {"patientId": "SYN^^^Hospital&2.25&ISO"}),
])
def test_iid_handoff_reaches_configured_viewer(client, monkeypatch, iid_selector, viewer_selector):
    viewer_url = "https://viewer.example.test"
    monkeypatch.setenv("OPENPACS_VIEWER_URL", viewer_url + "/")
    first = client.get("/iid/launch", params={**iid_selector, "viewerType": "IHE_FULL"})
    assert first.status_code == 303 and first.headers["location"].startswith("/openpacs?")
    handoff = client.get(first.headers["location"])
    assert handoff.status_code == 303
    assert handoff.headers["location"] == viewer_url + first.headers["location"]

    viewer = FastAPI()

    @viewer.get("/openpacs")
    async def opened(request: Request):
        return dict(request.query_params)

    with TestClient(viewer, base_url=viewer_url) as destination:
        assert destination.get(handoff.headers["location"]).json() == {**viewer_selector, "viewerType": "IHE_FULL"}


def test_iid_handoff_defaults_to_viewer_but_refuses_self_loop(client, monkeypatch):
    query = "/openpacs?StudyInstanceUIDs=2.25.123"
    monkeypatch.delenv("OPENPACS_VIEWER_URL", raising=False)
    assert client.get(query).headers["location"] == "http://localhost:3000" + query
    monkeypatch.setenv("OPENPACS_VIEWER_URL", "http://TESTSERVER:80")
    response = client.get(query)
    assert response.status_code == 503 and "location" not in response.headers


@pytest.mark.parametrize("query", [
    "StudyInstanceUIDs=2.25.01", "accessionNumber=SYN&patientId=SYN", "patientId=SYN%5E%5E%5E",
    "patientId=SYN&viewerType=other", "patientId=SYN&patientId=OTHER", "redirect=other",
])
def test_iid_handoff_validates_viewer_parameters(client, query):
    assert client.get("/openpacs?" + query).status_code == 400


@pytest.mark.parametrize("query", [
    "requestType=STUDY&studyUID=2.25.123%0d%0aLocation%3Aevil",
    "requestType=PATIENT&patientID=abc%26redirect%3D%2F%2Fbad.example",
    "requestType=PATIENT&patientID=abc^^^Hospital",
    "requestType=STUDY&studyUID=2.25.123&studyUID=2.25.124",
    "requestType=STUDY&studyUID=2.25.%GG", "requestType=PATIENT&patientID=%2561",
])
def test_iid_rejects_malformed_and_injection_parameters(client, query):
    assert client.get("/iid/launch?" + query).status_code == 400
