"""Unsigned preliminary FHIR DiagnosticReport and DICOM measurement SR exports."""

import logging
from base64 import b64encode
from datetime import UTC, datetime
from io import BytesIO
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, uuid5

from pydicom import dcmwrite
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ComprehensiveSRStorage, ExplicitVRLittleEndian, generate_uid
from pydicom.valuerep import format_number_as_ds
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StrictBool, model_validator

from .report import code
from .sources import Sources, identifiers, patient_of, ref_of

LOG = logging.getLogger(__name__)
UID = Annotated[str, Field(pattern=r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))+$", max_length=64)]
Label = Annotated[str, Field(min_length=1, max_length=64)]
ACCESSION_SYSTEM = "http://terminology.hl7.org/CodeSystem/v2-0203"


class MeasurementInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: Label | None = None
    label: Label = Field("Measurement", validation_alias=AliasChoices("label", "concept_name"))
    value: float = Field(strict=True, allow_inf_nan=False)
    unit: Label
    unit_code: Annotated[str, Field(min_length=1, max_length=16)] | None = None
    origin: Literal["human", "human_accepted", "agent_proposed"]
    accepted: StrictBool = False
    tracking_id: Label | None = None
    tracking_uid: UID | None = None
    referenced_sop_instance_uid: UID | None = None
    referenced_sop_class_uid: UID | None = None
    frame_number: Annotated[int, Field(strict=True, ge=1, le=2147483647)] | None = None

    @model_validator(mode="after")
    def check_reference(self):
        if (self.frame_number is not None or self.referenced_sop_class_uid) and not self.referenced_sop_instance_uid:
            raise ValueError("A frame or SOP Class UID requires a referenced SOP Instance UID")
        if not self.unit_code and self.unit != "HU" and len(self.unit) > 16:
            raise ValueError("A unit longer than 16 characters requires a UCUM unit code")
        return self


async def study_context(sources: Sources, study_uid: str, accession: str | None, statement: str | None):
    # A legacy unauthenticated export must not become a lookup for live patient identifiers.
    if sources.fhir and not statement:
        return None
    try:
        return await sources.study(study_instance_uid=study_uid, accession=accession)
    except ValueError:
        LOG.info("No unique study context for preliminary export")
        return None


def diagnostic_report(report: dict, study: dict | None) -> dict:
    accession = identifiers(study)[1] if study else report["accession"]
    patient = patient_of(study) if study else None
    identifiers_out = [{"system": "urn:dicom:uid", "value": "urn:oid:" + report["study_instance_uid"]}]
    if accession:
        identifiers_out.append({
            "type": {"coding": [{"system": ACCESSION_SYSTEM, "code": "ACSN"}]},
            "value": accession,
        })
    output = {
        "resourceType": "DiagnosticReport",
        "status": "preliminary",
        "code": {"coding": [{"system": "http://loinc.org", "code": "18748-4", "display": "Diagnostic imaging study"}]},
        "subject": {"reference": patient} if patient else {
            "extension": [{"url": "http://hl7.org/fhir/StructureDefinition/data-absent-reason", "valueCode": "unknown"}],
        },
        "identifier": identifiers_out,
    }
    if conclusion := report["impression"] or report["findings"]:
        output["conclusion"] = conclusion
    if study:
        output["imagingStudy"] = [{"reference": ref_of(study)}]
        if based_on := study.get("basedOn"):
            output["basedOn"] = based_on
    return output


def content(value_type, name, relationship="CONTAINS", scheme="DCM"):
    item = Dataset()
    item.RelationshipType, item.ValueType = relationship, value_type
    if name:
        item.ConceptNameCodeSequence = code(name[0], scheme, name[1])
    return item


def container(name, children):
    item = content("CONTAINER", name)
    item.ContinuityOfContent, item.ContentSequence = "SEPARATE", children
    return item


def text(name, value, relationship="CONTAINS", scheme="DCM"):
    item = content("TEXT", name, relationship, scheme)
    item.TextValue = value
    return item


def coded(name, value, relationship):
    item = content("CODE", name, relationship)
    item.ConceptCodeSequence = code(*value)
    return item


def measurement_group(measurement: MeasurementInput):
    tracking = text(
        ("112039", "Tracking Identifier"),
        measurement.tracking_id or measurement.id or measurement.label,
        "HAS OBS CONTEXT",
    )
    uid = content("UIDREF", ("112040", "Tracking Unique Identifier"), "HAS OBS CONTEXT")
    uid.UID = measurement.tracking_uid or generate_uid()

    number = content("NUM", ("MEASUREMENT", measurement.label), scheme="99OPENPACS")
    measured = Dataset()
    measured.NumericValue = format_number_as_ds(measurement.value)
    measured.FloatingPointValue = measurement.value
    unit_code = measurement.unit_code or ("[hnsf'U]" if measurement.unit == "HU" else measurement.unit)
    measured.MeasurementUnitsCodeSequence = code(unit_code, "UCUM", measurement.unit)
    number.MeasuredValueSequence = [measured]
    children = [tracking, uid]
    if measurement.referenced_sop_instance_uid:
        if measurement.referenced_sop_class_uid:
            image = content("IMAGE", ("121112", "Source of Measurement"), "INFERRED FROM")
            reference = Dataset()
            reference.ReferencedSOPInstanceUID = measurement.referenced_sop_instance_uid
            reference.ReferencedSOPClassUID = measurement.referenced_sop_class_uid
            if measurement.frame_number is not None:
                reference.ReferencedFrameNumber = measurement.frame_number
            image.ReferencedSOPSequence = [reference]
            number.ContentSequence = [image]
        else:
            # An IMAGE reference needs a SOP class. Preserve the supplied UID without guessing one.
            ref = content("UIDREF", ("SOURCE_UID", "Source SOP Instance UID"), "HAS OBS CONTEXT", "99OPENPACS")
            ref.UID = measurement.referenced_sop_instance_uid
            children.append(ref)
            if measurement.frame_number is not None:
                children.append(text(
                    ("SOURCE_FRAME", "Source frame number"), str(measurement.frame_number),
                    "HAS OBS CONTEXT", "99OPENPACS",
                ))
    return container(("125007", "Measurement Group"), [*children, number])


def dicom_sr(report: dict, measurements: list[MeasurementInput]) -> dict:
    stamp = datetime.now(UTC)
    doc = Dataset()
    doc.file_meta = FileMetaDataset()
    doc.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    doc.SOPClassUID = doc.file_meta.MediaStorageSOPClassUID = ComprehensiveSRStorage
    doc.SOPInstanceUID, doc.SeriesInstanceUID = generate_uid(), generate_uid()
    doc.StudyInstanceUID = report["study_instance_uid"]
    doc.Modality, doc.SeriesNumber, doc.InstanceNumber = "SR", 1, 1
    doc.SpecificCharacterSet = "ISO_IR 192"
    accession = report["accession"] or ""
    doc.AccessionNumber = accession if len(accession) <= 16 and "\\" not in accession else ""
    doc.PatientName = doc.PatientID = doc.PatientBirthDate = doc.PatientSex = ""
    doc.StudyDate = doc.StudyTime = doc.StudyID = doc.ReferringPhysicianName = ""
    doc.Manufacturer = "OpenPACS"
    doc.ReferencedPerformedProcedureStepSequence = []
    doc.PerformedProcedureCodeSequence = []
    doc.ContentDate, doc.ContentTime = stamp.strftime("%Y%m%d"), stamp.strftime("%H%M%S")
    doc.CompletionFlag, doc.VerificationFlag, doc.PreliminaryFlag = "PARTIAL", "UNVERIFIED", "PRELIMINARY"
    doc.ValueType, doc.ContinuityOfContent = "CONTAINER", "SEPARATE"
    doc.ConceptNameCodeSequence = code("126000", "DCM", "Imaging Measurement Report")
    template = Dataset()
    template.MappingResource, template.TemplateIdentifier = "DCMR", "1500"
    doc.ContentTemplateSequence = [template]
    doc.ContentSequence = []
    if measurements:
        observer = content("UIDREF", ("121012", "Device Observer UID"), "HAS OBS CONTEXT")
        observer.UID = f"2.25.{uuid5(NAMESPACE_URL, 'https://openpacs.org/radiologist/sr-export').int}"
        doc.ContentSequence.extend([
            coded(("121049", "Language of Content Item and Descendants"), ("en", "RFC5646", "English"), "HAS CONCEPT MOD"),
            coded(("121005", "Observer Type"), ("121007", "DCM", "Device"), "HAS OBS CONTEXT"),
            observer,
            coded(("121058", "Procedure reported"), ("363679005", "SCT", "Imaging procedure"), "HAS CONCEPT MOD"),
            container(("126010", "Imaging Measurements"), [measurement_group(m) for m in measurements]),
        ])
    for label, meaning, value in [
        ("FINDINGS", "Findings", report["findings"]),
        ("IMPRESSION", "Impression", report["impression"]),
        ("COMMUNICATION", "Communication", report["communication_statement"]),
    ]:
        if value:
            doc.ContentSequence.append(text((label, meaning), value, scheme="99OPENPACS"))
    stream = BytesIO()
    dcmwrite(stream, doc, enforce_file_format=True)
    return {"media_type": "application/dicom", "base64": b64encode(stream.getvalue()).decode("ascii")}
