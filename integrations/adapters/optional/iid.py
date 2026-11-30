"""IHE RAD-106 launches against the same-origin OpenPACS viewer."""

import re
from urllib.parse import quote, unquote, urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

router = APIRouter()
PARAMS = {"requestType", "studyUID", "accessionNumber", "patientID", "viewerType", "format"}
QUERY_PART = re.compile(r"(?:[A-Za-z0-9._~!$'()*+,:;@/?=-]|%[0-9a-fA-F]{2})+")
UID = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))+")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~-]{0,63}")
PATIENT = re.compile(
    r"(?P<id>[A-Za-z0-9][A-Za-z0-9._~-]{0,63})"
    r"(?:\^\^\^(?P<issuer>[A-Za-z0-9._~-]{0,64})(?:&[0-9.]{1,64}&ISO)?)?"
)


def parameters(raw):
    params = {}
    try:
        for pair in raw.decode("ascii").split("&"):
            key, separator, value = pair.partition("=")
            if not separator or not QUERY_PART.fullmatch(key) or not QUERY_PART.fullmatch(value):
                raise ValueError("Malformed RFC 3986 query component")
            key, value = unquote(key, errors="strict"), unquote(value, errors="strict")
            if key not in PARAMS or key in params:
                raise ValueError("Unknown or duplicate IID parameter")
            params[key] = value
    except ValueError as exc:
        raise HTTPException(400, "Malformed IID query parameters") from exc
    return params


@router.get("/iid/launch")
async def launch(request: Request):
    params = parameters(request.scope["query_string"])
    kind = params.get("requestType")
    viewer_type = params.get("viewerType")
    if (viewer_type and viewer_type not in {"IHE_FULL", "IHE_BIR"}) or params.get("format") not in {None, "json"}:
        raise HTTPException(400, "Invalid IID viewerType or format")
    study_uid, accession, patient = (params.get(k) for k in ("studyUID", "accessionNumber", "patientID"))
    if kind == "STUDY" and not patient and bool(study_uid) != bool(accession):
        if study_uid:
            if any(len(uid) > 64 or not UID.fullmatch(uid) for uid in study_uid.split(",")):
                raise HTTPException(400, "Invalid DICOM Study Instance UID")
            viewer = {"StudyInstanceUIDs": study_uid}
        else:
            if any(not IDENTIFIER.fullmatch(value) for value in accession.split(",")):
                raise HTTPException(400, "Invalid accession number")
            viewer = {"accessionNumber": accession}
    elif kind == "PATIENT" and patient and not (study_uid or accession):
        match = PATIENT.fullmatch(patient)
        if not match or patient.endswith("^^^"):
            raise HTTPException(400, "Invalid IHE patient identifier")
        viewer = {"patientId": patient}
    else:
        raise HTTPException(400, "Specify a STUDY UID or accession, or a PATIENT identifier")
    if viewer_type:
        viewer["viewerType"] = viewer_type
    url = "/openpacs?" + urlencode(viewer, quote_via=quote)
    if params.get("format") == "json":
        return {"url": url}
    return RedirectResponse(url, status_code=303)
