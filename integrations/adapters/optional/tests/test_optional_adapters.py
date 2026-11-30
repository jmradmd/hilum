import asyncio
import hashlib
import hmac
import json
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from integrations.adapters.optional import create_optional_app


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


def test_iid_launch_and_redirect(client):
    response = client.get("/iid/launch?requestType=STUDY&studyUID=2.25.123%2C2.25.124&viewerType=IHE_BIR&format=json")
    assert response.json() == {"url": "/openpacs?StudyInstanceUIDs=2.25.123%2C2.25.124&viewerType=IHE_BIR"}
    response = client.get("/iid/launch?requestType=PATIENT&patientID=SYN%5E%5E%5EHospital")
    assert response.status_code == 303 and response.headers["location"] == "/openpacs?patientId=SYN%5E%5E%5EHospital"
    response = client.get("/iid/launch?requestType=STUDY&accessionNumber=SYN-ACC")
    assert response.headers["location"] == "/openpacs?accessionNumber=SYN-ACC"


@pytest.mark.parametrize("query", [
    "requestType=STUDY&studyUID=2.25.123%0d%0aLocation%3Aevil",
    "requestType=PATIENT&patientID=abc%26redirect%3D%2F%2Fbad.example",
    "requestType=PATIENT&patientID=abc^^^Hospital",
    "requestType=STUDY&studyUID=2.25.123&studyUID=2.25.124",
    "requestType=STUDY&studyUID=2.25.%GG", "requestType=PATIENT&patientID=%2561",
])
def test_iid_rejects_malformed_and_injection_parameters(client, query):
    assert client.get("/iid/launch?" + query).status_code == 400
