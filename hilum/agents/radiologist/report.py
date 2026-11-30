"""Encode a preliminary, unverified Basic Text SR without accessing image data."""

from base64 import b64encode
from datetime import UTC, datetime
from io import BytesIO

from pydicom import dcmwrite
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import BasicTextSRStorage, ExplicitVRLittleEndian, generate_uid


def code(value, scheme, meaning):
    item = Dataset()
    item.CodeValue, item.CodingSchemeDesignator, item.CodeMeaning = value, scheme, meaning
    return [item]


def dicom_sr(report):
    stamp = datetime.now(UTC)
    doc = Dataset()
    doc.file_meta = FileMetaDataset()
    doc.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    doc.SOPClassUID = BasicTextSRStorage
    doc.SOPInstanceUID, doc.SeriesInstanceUID = generate_uid(), generate_uid()
    doc.StudyInstanceUID = report["study_instance_uid"]
    doc.Modality, doc.SeriesNumber, doc.InstanceNumber = "SR", 1, 1
    doc.SpecificCharacterSet = "ISO_IR 192"
    doc.AccessionNumber = report["accession"] or ""
    doc.PatientName = doc.PatientID = doc.PatientBirthDate = doc.PatientSex = ""
    doc.StudyDate = doc.StudyTime = doc.StudyID = doc.ReferringPhysicianName = ""
    doc.Manufacturer = "OpenPACS"
    doc.ReferencedPerformedProcedureStepSequence = []
    doc.PerformedProcedureCodeSequence = []
    doc.ContentDate, doc.ContentTime = stamp.strftime("%Y%m%d"), stamp.strftime("%H%M%S")
    doc.CompletionFlag, doc.VerificationFlag, doc.PreliminaryFlag = "PARTIAL", "UNVERIFIED", "PRELIMINARY"
    doc.ValueType, doc.ContinuityOfContent = "CONTAINER", "SEPARATE"
    doc.ConceptNameCodeSequence = code("18748-4", "LN", "Diagnostic imaging study")
    doc.ContentSequence = []
    for label, meaning, value in [
        ("FINDINGS", "Findings", report["findings"]),
        ("IMPRESSION", "Impression", report["impression"]),
        ("COMMUNICATION", "Communication", report["communication_statement"]),
    ]:
        if value:
            item = Dataset()
            item.RelationshipType, item.ValueType = "CONTAINS", "TEXT"
            item.ConceptNameCodeSequence = code(label, "99OPENPACS", meaning)
            item.TextValue = value
            doc.ContentSequence.append(item)
    stream = BytesIO()
    dcmwrite(stream, doc, enforce_file_format=True)
    return {"media_type": "application/dicom", "base64": b64encode(stream.getvalue()).decode()}
