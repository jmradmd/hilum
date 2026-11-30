from base64 import b64decode
from io import BytesIO

import pytest
from pydicom import dcmread
from pydicom.uid import ComprehensiveSRStorage

from .conftest import ACCESSION, PATIENT, STUDY

PATH = f"/r/v1/reports/{STUDY}/export"
MEASUREMENT = {"id": "m-1", "concept_name": "Diameter", "value": 7.25, "unit": "mm", "origin": "human"}


def test_preliminary_fhir_and_measurement_sr(service, relay):
    with service() as client:
        response = client.post(PATH, headers={"Authorization": relay.token()}, json={
            "thread_id": relay.tid, "ack_id": relay.ack, "accession": ACCESSION, "include_dicom_sr": True,
            "findings": ["Synthetic finding"], "impression": "Synthetic impression",
            "measurements": [
                {**MEASUREMENT, "tracking_uid": "2.25.123", "tracking_id": "Lesion 1",
                 "referenced_sop_instance_uid": "2.25.124", "frame_number": 2},
                {"label": "Attenuation", "value": -20, "unit": "HU", "origin": "agent_proposed", "accepted": True},
            ],
        })
    assert response.status_code == 200
    result = response.json()
    assert result["preliminary"] and result["signed"] is False
    fhir = result["diagnostic_report"]
    assert fhir["resourceType"] == "DiagnosticReport" and fhir["status"] == "preliminary"
    assert fhir["subject"] == {"reference": PATIENT}
    assert fhir["basedOn"] == [{"reference": "ServiceRequest/syn-sr-duplex"}]
    assert fhir["conclusion"] == "Synthetic impression"
    assert any(identifier["value"] == ACCESSION for identifier in fhir["identifier"])

    sr = dcmread(BytesIO(b64decode(result["dicom_sr"]["base64"])))
    assert sr.SOPClassUID == sr.file_meta.MediaStorageSOPClassUID == ComprehensiveSRStorage
    assert sr.Modality == "SR" and sr.StudyInstanceUID == STUDY
    assert (sr.CompletionFlag, sr.VerificationFlag, sr.PreliminaryFlag) == ("PARTIAL", "UNVERIFIED", "PRELIMINARY")
    (template,) = sr.ContentTemplateSequence
    assert (template.MappingResource, template.TemplateIdentifier) == ("DCMR", "1500")
    assert sr.ConceptNameCodeSequence[0].CodeValue == "126000"
    assert sr.ContentSequence[-1].TextValue == result["communication_statement"]
    (measurements,) = [item for item in sr.ContentSequence if item.ConceptNameCodeSequence[0].CodeValue == "126010"]
    first, second = measurements.ContentSequence
    assert first.ConceptNameCodeSequence[0].CodeValue == "125007"
    tracking, tracking_uid, source, frame, number = first.ContentSequence
    assert (tracking.TextValue, tracking_uid.UID, source.UID, frame.TextValue) == ("Lesion 1", "2.25.123", "2.25.124", "2")
    assert number.ValueType == "NUM"
    (value,) = number.MeasuredValueSequence
    assert value.NumericValue == 7.25 and value.MeasurementUnitsCodeSequence[0].CodeValue == "mm"
    assert second.ContentSequence[-1].MeasuredValueSequence[0].MeasurementUnitsCodeSequence[0].CodeValue == "[hnsf'U]"


@pytest.mark.parametrize("changes", [
    {"origin": "agent_proposed"}, {"origin": "agent_proposed", "accepted": False},
    {"origin": "agent_proposed", "accepted": "true"}, {"value": None}, {"value": "7"},
    {"value": True}, {"value": "NaN"},
])
def test_bad_measurements_block_every_export(service, changes):
    with service() as client:
        response = client.post(PATH, json={"measurements": [{**MEASUREMENT, **changes}]})
    assert response.status_code == 400
    assert "diagnostic_report" not in response.json()


def test_missing_value_and_forbidden_extra_fields(service):
    with service() as client:
        missing = {key: value for key, value in MEASUREMENT.items() if key != "value"}
        assert client.post(PATH, json={"measurements": [missing]}).status_code == 400
        assert client.post(PATH, json={"measurements": [{**MEASUREMENT, "signed": True}]}).status_code == 422
        assert client.post(PATH, json={"signed": True}).status_code == 422
        assert "dicom_sr" not in client.post(PATH).json()
