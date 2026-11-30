"""Wave 2 unsigned DICOM SR TID-1500 export, Viewer Bridge & optional adapters acceptance tests."""
from base64 import b64decode
from io import BytesIO
from uuid import uuid4

import pytest
from pydicom import dcmread
from pydicom.uid import ComprehensiveSRStorage

from tests.conftest import json_response


@pytest.mark.live
def test_unsigned_dicom_sr_tid1500_export_and_fail_closed(client, service, auth, sent_finding, finding_body):
    rad = service("radiologist")
    study_uid = finding_body["study_instance_uid"]
    path = f"{rad}/r/v1/reports/{study_uid}/export"

    # Unaccepted agent_proposed measurement MUST fail closed with HTTP 400.
    rejected = client.post(path, headers=auth("radiologist"), json={
        "accession": finding_body["accession"],
        "include_dicom_sr": True,
        "measurements": [{
            "id": "m-unaccepted", "label": "Diameter", "value": 12.5, "unit": "mm",
            "origin": "agent_proposed", "accepted": False,
        }],
    })
    assert rejected.status_code == 400
    assert "diagnostic_report" not in rejected.json()

    # Valid human + human-accepted measurements produce unsigned preliminary FHIR + DICOM SR TID-1500.
    resp = json_response(client.post(path, headers=auth("radiologist"), json={
        "accession": finding_body["accession"],
        "include_dicom_sr": True,
        "findings": [finding_body["summary"]],
        "impression": finding_body["summary"],
        "measurements": [
            {"id": "m-1", "label": "Diameter", "value": 7.25, "unit": "mm", "origin": "human"},
            {"id": "m-2", "label": "Attenuation", "value": -20.0, "unit": "HU",
             "origin": "agent_proposed", "accepted": True},
        ],
    }))
    assert resp["preliminary"] is True
    assert resp["signed"] is False
    fhir = resp["diagnostic_report"]
    assert fhir["resourceType"] == "DiagnosticReport"
    assert fhir["status"] == "preliminary"

    sr_bytes = b64decode(resp["dicom_sr"]["base64"])
    sr = dcmread(BytesIO(sr_bytes))
    assert sr.SOPClassUID == ComprehensiveSRStorage
    assert str(sr.SOPClassUID) == "1.2.840.10008.5.1.4.1.1.88.33"
    assert sr.Modality == "SR"
    assert sr.StudyInstanceUID == study_uid
    assert sr.CompletionFlag == "PARTIAL"
    assert sr.VerificationFlag == "UNVERIFIED"
    (template,) = sr.ContentTemplateSequence
    assert (template.MappingResource, template.TemplateIdentifier) == ("DCMR", "1500")


@pytest.mark.live
def test_bridge_and_optional_adapters_mounted(client, service):
    bridge_health = json_response(client.get(service("bridge") + "/healthz"))
    assert bridge_health["ok"] is True

    adapters = service("adapters")
    fhircast = json_response(client.get(adapters + "/.well-known/fhircast-configuration"))
    assert "eventsSupported" in fhircast or "fhircastVersion" in fhircast

    iid = json_response(client.get(adapters + "/iid/launch", params={
        "requestType": "STUDY",
        "accessionNumber": "SYN-ACC-A001",
        "format": "json",
    }))
    assert iid["url"].startswith("/openpacs?")

    hl7 = "MSH|^~\\&|HIS|HOSP|HILUM|RAD|20261130120000||ADT^A04|" + uuid4().hex[:12] + "|P|2.5.1\rPID|1||syn-patient-casea\rPV1|1|E\r"
    ingested = client.post(adapters + "/hl7v2/ingest", content=hl7, headers={"Content-Type": "text/plain"})
    assert ingested.status_code in (200, 202)
