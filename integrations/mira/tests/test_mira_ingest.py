from base64 import b64encode
from hashlib import sha256
from io import BytesIO

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydicom import dcmwrite
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid

from integrations.mira import get_router
from integrations.mira.ingest import orthanc_client


def dicom(**attrs):
    doc = Dataset()
    doc.file_meta = FileMetaDataset()
    doc.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    doc.SOPClassUID = CTImageStorage
    doc.SOPInstanceUID, doc.StudyInstanceUID, doc.SeriesInstanceUID = (generate_uid() for i in range(3))
    doc.PatientIdentityRemoved = "YES"
    doc.PatientName = "ANON"
    doc.PatientID = "SYN-001"
    doc.BurnedInAnnotation = "NO"
    for key, value in attrs.items():
        setattr(doc, key, value)
    output = BytesIO()
    dcmwrite(output, doc, enforce_file_format=True)
    return output.getvalue(), doc.SOPInstanceUID


def artifact(payload):
    return {"base64": b64encode(payload).decode("ascii"), "sha256": sha256(payload).hexdigest()}


def manifest(*artifacts):
    return {"dataset_id": "synthetic-set", "license": "synthetic DUA",
            "controlled_access_approved": True, "artifacts": list(artifacts)}


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setenv("ORTHANC_URL", "http://orthanc.example.test")
    monkeypatch.setenv("ORTHANC_USERNAME", "mira-user")
    monkeypatch.setenv("ORTHANC_ADMIN_PASSWORD", "test-password")
    requests = []
    upstream = {"status": 200}

    def record(request):
        requests.append(request)
        return httpx.Response(upstream["status"], json=upstream.get("response"))

    async def injected_client():
        async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
            yield client

    app = FastAPI()
    app.include_router(get_router())
    app.dependency_overrides[orthanc_client] = injected_client
    with TestClient(app) as client:
        yield client, requests, upstream


def test_manifest_and_controlled_access_gates(service):
    client, requests, _ = service
    assert client.post("/mira/ingest", json={}).status_code == 422
    payload, _ = dicom()
    full = manifest(artifact(payload))
    for data in ({**full, "controlled_access_approved": False},
                 {k: v for k, v in full.items() if k != "controlled_access_approved"}):
        assert client.post("/mira/ingest", json=data).status_code == 403
    assert client.post("/mira/ingest", json={**full, "license": None, "dua_attestation": False}).status_code == 422
    assert requests == []


def test_checksum_blocks_entire_manifest_before_stow(service):
    client, requests, _ = service
    first, _ = dicom()
    second, _ = dicom()
    response = client.post("/mira/ingest", json=manifest(artifact(first), {**artifact(second), "sha256": "0" * 64}))
    assert response.status_code == 422 and "SHA-256" in response.json()["detail"]
    assert requests == []


def test_ambiguous_artifact_rejected_before_stow(service):
    client, requests, _ = service
    payload, _ = dicom()
    ambiguous = {**artifact(payload), "path": "synthetic.dcm"}
    assert client.post("/mira/ingest", json=manifest(ambiguous)).status_code == 422
    assert requests == []


@pytest.mark.parametrize("attributes", [
    {"PatientIdentityRemoved": "NO"}, {"PatientName": "Identifying^Name"},
    {"PatientBirthDate": "19800615"}, {"InstitutionName": "Identifying institution"},
    {"ReferringPhysicianName": "Identifying^Physician"}, {"BurnedInAnnotation": "YES"},
])
def test_dicom_gate_rejects_phi_even_with_identity_removal_flag(service, attributes):
    client, requests, _ = service
    payload, _ = dicom(**attributes)
    response = client.post("/mira/ingest", json=manifest(artifact(payload)))
    assert response.status_code == 422 and "de-identification" in response.json()["detail"]
    assert requests == []


def test_deidentified_manifest_stows_the_exact_verified_bytes(service, monkeypatch, tmp_path):
    client, requests, _ = service
    monkeypatch.setenv("MIRA_IMPORT_ROOT", str(tmp_path))
    first, first_uid = dicom()
    second, second_uid = dicom()
    (tmp_path / "synthetic.dcm").write_bytes(second)
    response = client.post("/mira/ingest", json=manifest(
        artifact(first), {"path": "synthetic.dcm", "sha256": sha256(second).hexdigest()},
    ))
    assert response.status_code == 200
    assert response.json() == {
        "dataset_id": "synthetic-set", "orthanc_status": 200, "artifacts": [
            {"sha256": sha256(first).hexdigest(), "sop_instance_uid": first_uid},
            {"sha256": sha256(second).hexdigest(), "sop_instance_uid": second_uid},
        ],
    }
    (request,) = requests
    assert str(request.url) == "http://orthanc.example.test/dicom-web/studies"
    assert request.method == "POST"
    assert request.headers["authorization"] == "Basic " + b64encode(b"mira-user:test-password").decode("ascii")
    content_type = request.headers["content-type"]
    assert content_type.startswith('multipart/related; type="application/dicom"; boundary=')
    boundary = b"--" + content_type.split("boundary=")[1].encode("ascii")
    assert request.content.split(boundary) == [
        b"", b"\r\nContent-Type: application/dicom\r\n\r\n" + first + b"\r\n",
        b"\r\nContent-Type: application/dicom\r\n\r\n" + second + b"\r\n", b"--\r\n",
    ]


def test_mira_rejects_traversal_and_incomplete_upstream_store(service, monkeypatch, tmp_path):
    client, requests, upstream = service
    monkeypatch.setenv("MIRA_IMPORT_ROOT", str(tmp_path))
    negative = client.post("/mira/ingest", json=manifest({"path": "../synthetic.dcm", "sha256": "0" * 64}))
    assert negative.status_code == 422 and requests == []
    upstream.update(status=202, response={"00081198": {"Value": [{}]}})
    payload, _ = dicom()
    assert client.post("/mira/ingest", json=manifest(artifact(payload))).status_code == 502
    assert len(requests) == 1
