from base64 import b64decode
from io import BytesIO

import httpx
import pytest
from pydicom import dcmread
from pydicom.uid import ComprehensiveSRStorage, EnhancedCTImageStorage

from .conftest import ACCESSION, PATIENT, SERIES, STUDY

PATH = f"/r/v1/reports/{STUDY}/export"
MEASUREMENT = {"id": "m-1", "concept_name": "Diameter", "value": 7.25, "unit": "mm", "origin": "human"}
IMAGE = {
    "referenced_study_instance_uid": STUDY,
    "referenced_series_instance_uid": SERIES,
    "referenced_sop_class_uid": str(EnhancedCTImageStorage),
    "referenced_sop_instance_uid": "2.25.124",
}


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
    assert "CurrentRequestedProcedureEvidenceSequence" not in sr
    assert "ContentSequence" not in number  # UID-only tracking is not an IMAGE reference.
    for group in (first, second):
        (template,) = group.ContentTemplateSequence
        assert (template.MappingResource, template.TemplateIdentifier) == ("DCMR", "1501")
    assert tracking.RelationshipType == tracking_uid.RelationshipType == "HAS OBS CONTEXT"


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


def decode_sr(response):
    assert response.status_code == 200, response.text
    return dcmread(BytesIO(b64decode(response.json()["dicom_sr"]["base64"], validate=True)))


def test_sr_export_narrative_without_measurement_template(service, relay):
    with service() as client:
        response = client.post(PATH, headers={"Authorization": relay.token()}, json={
            "thread_id": relay.tid, "ack_id": relay.ack, "include_dicom_sr": True,
        })
    sr = decode_sr(response)
    (title,) = sr.ConceptNameCodeSequence
    assert (title.CodingSchemeDesignator, title.CodeValue, title.CodeMeaning) == ("LN", "18748-4", "Diagnostic imaging study")
    assert "ContentTemplateSequence" not in sr
    (statement,) = sr.ContentSequence
    assert statement.TextValue == response.json()["communication_statement"]
    assert relay.ack in statement.TextValue


@pytest.mark.parametrize("body", [{}, {"findings": [" ", "\t"], "impression": "\n"}])
def test_sr_export_empty_returns_no_artifacts(service, body):
    with service() as client:
        response = client.post(PATH, json={**body, "include_dicom_sr": True})
    assert response.status_code == 400
    assert set(response.json()) == {"detail"}


@pytest.mark.parametrize(("unit", "code", "want_sr"), [
    ("HU", "mm", True), ("mm", "[hnsf'U]", False), ("unknown", None, True),
])
def test_sr_export_conflicting_or_unsupported_units(service, unit, code, want_sr):
    with service() as client:
        response = client.post(PATH, json={
            "include_dicom_sr": want_sr,
            "measurements": [{**MEASUREMENT, "concept_name": "Annotation", "unit": unit, "unit_code": code}],
        })
    assert response.status_code == 400
    assert set(response.json()) == {"detail"}


def test_sr_export_quantity_codes_and_original_annotation(service):
    annotations = [("Diameter", "mm", "mm"), ("CT attenuation", "HU", "[hnsf'U]"), ("Free label", "HU", "[hnsf'U]")]
    with service() as client:
        sr = decode_sr(client.post(PATH, json={
            "include_dicom_sr": True, "measurements": [
                {**MEASUREMENT, "concept_name": label, "unit": unit, "unit_code": code, "tracking_id": "Track 1"}
                for label, unit, code in annotations
            ],
        }))
    quantities = []
    groups = sr.ContentSequence[-1].ContentSequence
    for group, (_, unit, code) in zip(groups, annotations, strict=True):
        number = group.ContentSequence[-1]
        (quantity,) = number.ConceptNameCodeSequence
        quantities.append((quantity.CodingSchemeDesignator, quantity.CodeValue, quantity.CodeMeaning))
        (units,) = number.MeasuredValueSequence[0].MeasurementUnitsCodeSequence
        assert (units.CodingSchemeDesignator, units.CodeValue, units.CodeMeaning) == ("UCUM", code, unit)
    assert quantities == [
        ("SCT", "81827009", "Diameter"),
        ("DCM", "110850", "X-Ray Attenuation"),
        ("99OPENPACS", "MEASUREMENT", "Measurement"),
    ]
    (annotation,) = groups[-1].ContentSequence[-1].ContentSequence
    assert (annotation.ValueType, annotation.TextValue) == ("TEXT", "Free label")


@pytest.fixture
def image_service(service, relay):
    def request(req):
        if req.url.host != "pacs.test":
            return relay.request(req)
        assert req.url.path == f"/dicom-web/studies/{STUDY}/instances"
        if req.url.params["SOPInstanceUID"] != IMAGE["referenced_sop_instance_uid"]:
            return httpx.Response(200, json=[])
        row = {tag: {"vr": "UI", "Value": [IMAGE[key]]} for tag, key in [
            ("0020000D", "referenced_study_instance_uid"), ("0020000E", "referenced_series_instance_uid"),
            ("00080016", "referenced_sop_class_uid"), ("00080018", "referenced_sop_instance_uid"),
        ]}
        row["00280008"] = {"vr": "IS", "Value": [2]}
        return httpx.Response(200, json=[row])

    return service(orthanc_url="http://pacs.test", transport=httpx.MockTransport(request))


def test_sr_export_two_frames_one_evidence_instance(image_service, relay):
    with image_service as client:
        sr = decode_sr(client.post(PATH, headers={"Authorization": relay.token()}, json={
            "include_dicom_sr": True,
            "measurements": [
                {**MEASUREMENT, "referenced_sop_class_uid": IMAGE["referenced_sop_class_uid"],
                 "referenced_sop_instance_uid": "2.25.124", "frame_number": 1},
                {**MEASUREMENT, **IMAGE, "frame_number": 2},
            ],
        }))
    (study,) = sr.CurrentRequestedProcedureEvidenceSequence
    (series,) = study.ReferencedSeriesSequence
    (instance,) = series.ReferencedSOPSequence
    assert study.StudyInstanceUID == sr.StudyInstanceUID == STUDY
    assert series.SeriesInstanceUID == SERIES != sr.SeriesInstanceUID
    assert (instance.ReferencedSOPClassUID, instance.ReferencedSOPInstanceUID) == (EnhancedCTImageStorage, "2.25.124")
    assert "ReferencedFrameNumber" not in instance
    for frame, group in zip((1, 2), sr.ContentSequence[-1].ContentSequence, strict=True):
        (number,) = [child for child in group.ContentSequence if child.ValueType == "NUM"]
        (image,) = number.ContentSequence
        assert (number.RelationshipType, image.RelationshipType, image.ValueType) == ("CONTAINS", "INFERRED FROM", "IMAGE")
        (ref,) = image.ReferencedSOPSequence
        assert (ref.ReferencedSOPClassUID, ref.ReferencedSOPInstanceUID, ref.ReferencedFrameNumber) == (
            instance.ReferencedSOPClassUID, instance.ReferencedSOPInstanceUID, frame,
        )


@pytest.mark.parametrize("change", [
    {"referenced_study_instance_uid": "2.25.999"}, {"referenced_series_instance_uid": "2.25.999"},
    {"referenced_sop_class_uid": "2.25.999"}, {"referenced_sop_instance_uid": "2.25.999"}, {"frame_number": 3},
])
def test_sr_export_rejects_mismatched_image_metadata(image_service, relay, change):
    with image_service as client:
        response = client.post(PATH, headers={"Authorization": relay.token()}, json={
            "include_dicom_sr": True, "measurements": [{**MEASUREMENT, **IMAGE, **change}],
        })
    assert response.status_code == 400
    assert set(response.json()) == {"detail"}


def test_sr_export_no_unauthenticated_source_lookup(service, relay):
    with service(orthanc_url="http://pacs.test", fhir_base="http://fhir.test") as client:
        response = client.post(PATH, json={"include_dicom_sr": True, "measurements": [{**MEASUREMENT, **IMAGE}]})
    assert response.status_code == 403
    assert set(response.json()) == {"detail"}
    assert not relay.requests
