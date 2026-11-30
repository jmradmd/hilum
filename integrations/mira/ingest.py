"""Verify a controlled-access manifest and STOW only the checked DICOM bytes."""

import base64
import binascii
import hashlib
import hmac
import logging
import os
import stat
from collections.abc import AsyncIterator
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StrictBool, model_validator
from pydicom import dcmread
from pydicom.errors import InvalidDicomError
from pydicom.uid import UID
from starlette.concurrency import run_in_threadpool

router = APIRouter()
LOG = logging.getLogger(__name__)
MAX_BYTES = 64 * 1024 * 1024
ATTESTATION = Annotated[str, Field(min_length=1, max_length=2048)]
PHI_TAGS = {
    "AccessionNumber", "StudyID", "PatientBirthDate", "PatientBirthTime", "OtherPatientIDs",
    "OtherPatientIDsSequence", "OtherPatientNames", "IssuerOfPatientID", "IssuerOfPatientIDQualifiersSequence",
    "PatientAddress", "PatientTelephoneNumbers", "PatientTelecomInformation", "PatientComments", "PatientMotherBirthName",
    "InstitutionName", "InstitutionAddress", "InstitutionalDepartmentName", "ReferringPhysicianName",
    "ReferringPhysicianAddress", "ReferringPhysicianTelephoneNumbers", "PhysiciansOfRecord",
    "PerformingPhysicianName", "OperatorsName", "MedicalRecordLocator", "ResponsiblePerson",
    "ResponsibleOrganization", "OriginalAttributesSequence", "EncryptedAttributesSequence", "DigitalSignaturesSequence",
    "ContentSequence", "EncapsulatedDocument", "OverlayData", "GraphicAnnotationSequence",
}
SAFE_NAMES = {
    "ANON", "ANONYMOUS", "ANON^ANON", "ANONYMIZED", "DEIDENTIFIED", "DE-IDENTIFIED", "SYNTHETIC", "SYNTHETIC^PATIENT",
}
PIXEL_TAGS = {"PixelData", "FloatPixelData", "DoubleFloatPixelData"}


class Artifact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$", validation_alias=AliasChoices("sha256", "expected_sha256"))
    path: str | None = Field(default=None, min_length=1, max_length=1024)
    base64: str | None = Field(
        default=None, min_length=4, max_length=4 * ((MAX_BYTES + 2) // 3),
        validation_alias=AliasChoices("base64", "payload_base64", "dicom_base64"),
    )

    @model_validator(mode="after")
    def require_payload(self):
        if self.path is None and self.base64 is None:
            raise ValueError("A DICOM path or base64 payload is required")
        return self


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    dataset_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
    license: ATTESTATION | None = Field(default=None, validation_alias=AliasChoices("license", "license_attestation"))
    dua_attestation: StrictBool | ATTESTATION | None = Field(
        default=None, validation_alias=AliasChoices("dua_attestation", "dua_accepted", "dua"),
    )
    controlled_access_approved: StrictBool = False
    artifacts: list[Artifact] = Field(min_length=1, max_length=32)


def read_path(path: str, limit: int) -> bytes:
    root = os.getenv("MIRA_IMPORT_ROOT")
    if not root:
        raise HTTPException(503, "MIRA path-based imports are not configured")
    try:
        parts = path.split("/")
        if any(part in {"", ".", ".."} or "\\" in part or "\x00" in part for part in parts):
            raise ValueError("Expected relative artifact path")
        with ExitStack() as stack:
            directory = os.open(Path(root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, directory)
            for name in parts[:-1]:
                directory = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    raise ValueError("Expected regular artifact file")
                return file.read(limit + 1)
    except (OSError, ValueError) as exc:
        raise HTTPException(422, "Invalid or unreadable MIRA artifact path") from exc


def validate_dicom(payload: bytes) -> str:
    try:
        dataset = dcmread(BytesIO(payload))
        instance, sop_class = UID(dataset.SOPInstanceUID), UID(dataset.SOPClassUID)
        if (
            not instance.is_valid or not sop_class.is_valid
            or instance != dataset.file_meta.MediaStorageSOPInstanceUID
            or sop_class != dataset.file_meta.MediaStorageSOPClassUID
            or not UID(dataset.StudyInstanceUID).is_valid or not UID(dataset.SeriesInstanceUID).is_valid
        ):
            raise ValueError("DICOM identity mismatch")
        if dataset.get("PatientIdentityRemoved") != "YES":
            raise ValueError("DICOM patient identity removal is not attested")
        has_pixels = False
        for element in dataset.iterall():
            keyword, value = element.keyword, element.value
            if keyword == "BurnedInAnnotation" and value != "NO":
                raise ValueError("Burned-in annotations are present or unverified")
            if keyword == "RecognizableVisualFeatures" and value not in ("NO", "", None):
                raise ValueError("Recognizable visual features are present")
            if element.tag.is_private or element.tag.group & 0xFFE0 == 0x6000:
                raise ValueError("Private DICOM attributes and overlays are not accepted")
            if keyword == "PatientName" and str(value).strip("^ ").upper() in SAFE_NAMES:
                continue
            if (keyword in PHI_TAGS or element.VR == "PN") and not element.is_empty:
                raise ValueError("Potential identifying DICOM attribute")
            has_pixels |= keyword in PIXEL_TAGS
        if has_pixels and dataset.get("BurnedInAnnotation") != "NO":
            raise ValueError("Missing clean pixel data attestation")
    except (InvalidDicomError, AttributeError, ValueError, TypeError, EOFError, OSError, NotImplementedError) as exc:
        raise HTTPException(422, "Invalid DICOM or de-identification gate failed") from exc
    return str(instance)


def verify_artifacts(artifacts: list[Artifact]) -> tuple[list[dict[str, str]], list[bytes]]:
    receipt, payloads, seen = [], [], set()
    remaining = MAX_BYTES
    for artifact in artifacts:
        if artifact.base64 is not None:
            if len(artifact.base64) > 4 * ((remaining + 2) // 3):
                raise HTTPException(413, "MIRA batch exceeds the DICOM size limit")
            try:
                payload = base64.b64decode(artifact.base64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HTTPException(422, "Invalid base64 DICOM payload") from exc
        elif artifact.path is not None:
            payload = read_path(artifact.path, remaining)
        else:
            raise HTTPException(422, "A DICOM path or base64 payload is required")
        remaining -= len(payload)
        if remaining < 0:
            raise HTTPException(413, "MIRA batch exceeds the DICOM size limit")
        digest = hashlib.sha256(payload).hexdigest()
        if not hmac.compare_digest(digest, artifact.sha256.lower()):
            raise HTTPException(422, "MIRA artifact SHA-256 mismatch")
        instance = validate_dicom(payload)
        if instance in seen:
            raise HTTPException(422, "Duplicate DICOM SOP Instance UID in manifest")
        seen.add(instance)
        payloads.append(payload)
        receipt.append({"sha256": digest, "sop_instance_uid": instance})
    return receipt, payloads


async def orthanc_client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False) as client:
        yield client


def orthanc_config():
    url = os.getenv("ORTHANC_URL", "").rstrip("/")
    password = os.getenv("ORTHANC_ADMIN_PASSWORD") or os.getenv("ORTHANC_PASSWORD")
    username = os.getenv("ORTHANC_USERNAME", "admin")
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or not username or not password
        ):
            raise ValueError("Invalid Orthanc configuration")
    except ValueError as exc:
        raise HTTPException(503, "Orthanc STOW-RS endpoint or credentials are not configured") from exc
    return url + "/dicom-web/studies", httpx.BasicAuth(username, password)


def stow_result(response, receipt):
    if response.status_code not in {200, 201, 202, 204}:
        raise HTTPException(502, "Orthanc did not accept the DICOM upload")
    if response.status_code == 202 or response.headers.get("content-type", "").startswith("application/dicom+json"):
        try:
            data = response.json()
            if isinstance(data, list):
                (data,) = data
            failed = data.get("00081198", {}).get("Value", [])
            stored = {
                item["00081155"]["Value"][0]
                for item in data.get("00081199", {}).get("Value", [])
            }
            if failed or stored != {artifact["sop_instance_uid"] for artifact in receipt}:
                raise ValueError("Incomplete STOW-RS result")
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
            raise HTTPException(502, "Orthanc did not confirm every DICOM instance") from exc


@router.post("/mira/ingest")
async def ingest(manifest: Manifest, client: Annotated[httpx.AsyncClient, Depends(orthanc_client)]):
    if manifest.controlled_access_approved is not True:
        raise HTTPException(403, "Controlled-access dataset approval is required")
    if not (manifest.license or manifest.dua_attestation):
        raise HTTPException(422, "A license or DUA attestation is required")
    receipt, payloads = await run_in_threadpool(verify_artifacts, manifest.artifacts)
    url, auth = orthanc_config()
    boundary = uuid4().hex
    prefix = f"--{boundary}\r\nContent-Type: application/dicom\r\n\r\n".encode("ascii")
    body = b"\r\n".join([*(prefix + payload for payload in payloads), f"--{boundary}--\r\n".encode("ascii")])
    try:
        response = await client.post(url, content=body, auth=auth, follow_redirects=False, headers={
            "Content-Type": f'multipart/related; type="application/dicom"; boundary={boundary}',
            "Accept": "application/dicom+json",
        })
    except httpx.RequestError as exc:
        LOG.warning("MIRA could not reach configured Orthanc STOW-RS endpoint")
        raise HTTPException(502, "Orthanc STOW-RS is unavailable") from exc
    stow_result(response, receipt)
    return {"dataset_id": manifest.dataset_id, "artifacts": receipt, "orthanc_status": response.status_code}
