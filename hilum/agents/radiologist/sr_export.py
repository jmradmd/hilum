"""Unsigned preliminary FHIR DiagnosticReport and DICOM SR exports."""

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
from pydantic import AliasChoices, AliasPath, BaseModel, ConfigDict, Field, StrictBool, model_validator

from .report import code
from .sources import Sources, identifiers, patient_of, ref_of

LOG = logging.getLogger(__name__)
UID = Annotated[str, Field(pattern=r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))+$", max_length=64)]
Label = Annotated[str, Field(min_length=1, max_length=64)]
ACCESSION_SYSTEM = "http://terminology.hl7.org/CodeSystem/v2-0203"
UCUM_CODES = {"mm": "mm", "HU": "[hnsf'U]"}
CT_ATTENUATION = (("110850", "DCM", "X-Ray Attenuation"), "HU")
QUANTITIES = {
    "diameter": (("81827009", "SCT", "Diameter"), "mm"),
    "attenuation": CT_ATTENUATION,
    "ct attenuation": CT_ATTENUATION,
}
GENERIC_MEASUREMENT = ("MEASUREMENT", "99OPENPACS", "Measurement")


class ExportError(ValueError):
    """The requested content cannot be represented as a preliminary SR."""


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
    referenced_study_instance_uid: UID | None = None
    referenced_series_instance_uid: UID | None = None
    referenced_sop_instance_uid: UID | None = None
    referenced_sop_class_uid: UID | None = None
    frame_number: Annotated[int, Field(strict=True, ge=1, le=2147483647)] | None = None

    @model_validator(mode="after")
    def check_measurement(self):
        if self.origin == "agent_proposed" and not self.accepted:
            raise ValueError("Agent-proposed measurements require explicit human acceptance")
        if (self.frame_number is not None or self.referenced_sop_class_uid) and not self.referenced_sop_instance_uid:
            raise ValueError("A frame or SOP Class UID requires a referenced SOP Instance UID")
        if (self.referenced_study_instance_uid or self.referenced_series_instance_uid) and not self.referenced_sop_class_uid:
            raise ValueError("A source hierarchy requires a referenced SOP class and instance")
        if self.unit not in UCUM_CODES:
            raise ValueError("Unsupported measurement unit")
        if self.unit_code is not None and self.unit_code != UCUM_CODES[self.unit]:
            raise ValueError("UCUM code does not match the measurement unit")
        quantity = QUANTITIES.get(self.label.casefold())
        if quantity and self.unit != quantity[1]:
            raise ValueError("Measurement unit does not match the named quantity")
        return self


class SourceImage(BaseModel):
    study_uid: UID = Field(validation_alias=AliasPath("0020000D", "Value", 0))
    series_uid: UID = Field(validation_alias=AliasPath("0020000E", "Value", 0))
    class_uid: UID = Field(validation_alias=AliasPath("00080016", "Value", 0))
    instance_uid: UID = Field(validation_alias=AliasPath("00080018", "Value", 0))
    frames: int = Field(validation_alias=AliasPath("00280008", "Value", 0), gt=0)


async def read_source_images(sources: Sources, study_uid: str, instance_uids: set[str]) -> dict[str, SourceImage]:
    if not sources.orthanc:
        raise ExportError("No source metadata available for the referenced image")
    images = {}
    for uid in sorted(instance_uids):
        rows = await sources.qido(
            f"studies/{study_uid}/instances", strict=True, SOPInstanceUID=uid,
            includefield=["0020000D", "0020000E", "00080016", "00080018", "00280008"],
        )
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise ExportError("No unique source instance in the requested study")
        # A single-frame image omits Number of Frames. A present but invalid value must fail validation.
        images[uid] = SourceImage.model_validate({"00280008": {"Value": [1]}, **rows[0]})
    return images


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


def template(identifier):
    item = Dataset()
    item.MappingResource, item.TemplateIdentifier = "DCMR", identifier
    return [item]


def sop_reference(class_uid, instance_uid):
    item = Dataset()
    item.ReferencedSOPClassUID, item.ReferencedSOPInstanceUID = class_uid, instance_uid
    return item


def evidence_sequence(study_uid: str, measurements: list[MeasurementInput], images: dict[str, SourceImage]):
    by_series: dict[str, dict[str, SourceImage]] = {}
    for m in measurements:
        if not m.referenced_sop_class_uid or not m.referenced_sop_instance_uid:
            continue
        image = images.get(m.referenced_sop_instance_uid)
        if (image is None or image.study_uid != study_uid or image.instance_uid != m.referenced_sop_instance_uid
                or image.class_uid != m.referenced_sop_class_uid
                or m.referenced_study_instance_uid not in (None, image.study_uid)
                or m.referenced_series_instance_uid not in (None, image.series_uid)):
            raise ExportError("Image reference does not match the source study, series, class and instance")
        if m.frame_number is not None and m.frame_number > image.frames:
            raise ExportError("Referenced frame is outside the source instance")
        by_series.setdefault(image.series_uid, {})[image.instance_uid] = image
    if not by_series:
        return []
    study = Dataset()
    study.StudyInstanceUID = study_uid
    study.ReferencedSeriesSequence = []
    for series_uid, instances in by_series.items():
        series = Dataset()
        series.SeriesInstanceUID = series_uid
        series.ReferencedSOPSequence = [sop_reference(i.class_uid, i.instance_uid) for i in instances.values()]
        study.ReferencedSeriesSequence.append(series)
    return [study]


def measurement_group(measurement: MeasurementInput):
    tracking = text(
        ("112039", "Tracking Identifier"),
        measurement.tracking_id or measurement.id or measurement.label,
        "HAS OBS CONTEXT",
    )
    uid = content("UIDREF", ("112040", "Tracking Unique Identifier"), "HAS OBS CONTEXT")
    uid.UID = measurement.tracking_uid or generate_uid()

    quantity = QUANTITIES.get(measurement.label.casefold())
    number = content("NUM", None)
    number.ConceptNameCodeSequence = code(*(quantity[0] if quantity else GENERIC_MEASUREMENT))
    measured = Dataset()
    measured.NumericValue = format_number_as_ds(measurement.value)
    measured.FloatingPointValue = measurement.value
    measured.MeasurementUnitsCodeSequence = code(UCUM_CODES[measurement.unit], "UCUM", measurement.unit)
    number.MeasuredValueSequence = [measured]
    children = [tracking, uid]
    number_children = []
    if not quantity:
        number_children.append(text(("LABEL", "Measurement label"), measurement.label, "HAS CONCEPT MOD", "99OPENPACS"))
    if measurement.referenced_sop_instance_uid:
        if measurement.referenced_sop_class_uid:
            image = content("IMAGE", ("121112", "Source of Measurement"), "INFERRED FROM")
            reference = sop_reference(measurement.referenced_sop_class_uid, measurement.referenced_sop_instance_uid)
            if measurement.frame_number is not None:
                reference.ReferencedFrameNumber = measurement.frame_number
            image.ReferencedSOPSequence = [reference]
            number_children.append(image)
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
    if number_children:
        number.ContentSequence = number_children
    group = container(("125007", "Measurement Group"), [*children, number])
    group.ContentTemplateSequence = template("1501")
    return group


def dicom_sr(report: dict, measurements: list[MeasurementInput], images: dict[str, SourceImage] | None = None) -> dict:
    narrative = [
        text((label, meaning), value, scheme="99OPENPACS")
        for label, meaning, value in [
            ("FINDINGS", "Findings", report["findings"]),
            ("IMPRESSION", "Impression", report["impression"]),
            ("COMMUNICATION", "Communication", report["communication_statement"]),
        ] if value and value.strip()
    ]
    if not narrative and not measurements:
        raise ExportError("A preliminary SR requires narrative or measurements")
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
    doc.ContentSequence = []
    if measurements:
        if evidence := evidence_sequence(doc.StudyInstanceUID, measurements, images or {}):
            doc.CurrentRequestedProcedureEvidenceSequence = evidence
        doc.ConceptNameCodeSequence = code("126000", "DCM", "Imaging Measurement Report")
        doc.ContentTemplateSequence = template("1500")
        observer = content("UIDREF", ("121012", "Device Observer UID"), "HAS OBS CONTEXT")
        observer.UID = f"2.25.{uuid5(NAMESPACE_URL, 'https://openpacs.org/radiologist/sr-export').int}"
        doc.ContentSequence.extend([
            coded(("121049", "Language of Content Item and Descendants"), ("en", "RFC5646", "English"), "HAS CONCEPT MOD"),
            coded(("121005", "Observer Type"), ("121007", "DCM", "Device"), "HAS OBS CONTEXT"),
            observer,
            coded(("121058", "Procedure reported"), ("363679005", "SCT", "Imaging procedure"), "HAS CONCEPT MOD"),
            container(("126010", "Imaging Measurements"), [measurement_group(m) for m in measurements]),
        ])
    else:
        doc.ConceptNameCodeSequence = code("18748-4", "LN", "Diagnostic imaging study")
    doc.ContentSequence.extend(narrative)
    stream = BytesIO()
    dcmwrite(stream, doc, enforce_file_format=True)
    return {"media_type": "application/dicom", "base64": b64encode(stream.getvalue()).decode("ascii")}
