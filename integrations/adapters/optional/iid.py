"""IHE RAD-106 launches with a same-origin handoff to the configured viewer."""

import os
import re
from urllib.parse import quote, unquote, urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

router = APIRouter()
VIEWER_KEYS = {"studyUID": "StudyInstanceUIDs", "accessionNumber": "accessionNumber",
               "patientID": "patientId", "viewerType": "viewerType"}
PARAMS = {"requestType", "format", *VIEWER_KEYS}
VIEWER_PARAMS = set(VIEWER_KEYS.values())
QUERY_PART = re.compile(r"(?:[A-Za-z0-9._~!$'()*+,:;@/?=-]|%[0-9a-fA-F]{2})+")
UID = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))+")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~-]{0,63}")
PATIENT = re.compile(
    r"(?P<id>[A-Za-z0-9][A-Za-z0-9._~-]{0,63})"
    r"(?:\^\^\^(?P<issuer>[A-Za-z0-9._~-]{0,64})(?:&[0-9.]{1,64}&ISO)?)?"
)


def parameters(raw, allowed):
    params = {}
    try:
        for pair in raw.decode("ascii").split("&"):
            key, separator, value = pair.partition("=")
            if not separator or not QUERY_PART.fullmatch(key) or not QUERY_PART.fullmatch(value):
                raise ValueError("Malformed RFC 3986 query component")
            key, value = unquote(key, errors="strict"), unquote(value, errors="strict")
            if key not in allowed or key in params:
                raise ValueError("Unknown or duplicate IID parameter")
            params[key] = value
    except ValueError as exc:
        raise HTTPException(400, "Malformed IID query parameters") from exc
    return params


def viewer_path(params):
    viewer_type = params.get("viewerType")
    if viewer_type not in {None, "IHE_FULL", "IHE_BIR"}:
        raise HTTPException(400, "Invalid IID viewerType")
    selectors = params.keys() - {"viewerType"}
    if selectors == {"StudyInstanceUIDs"}:
        if any(len(uid) > 64 or not UID.fullmatch(uid) for uid in params["StudyInstanceUIDs"].split(",")):
            raise HTTPException(400, "Invalid DICOM Study Instance UID")
    elif selectors == {"accessionNumber"}:
        if any(not IDENTIFIER.fullmatch(value) for value in params["accessionNumber"].split(",")):
            raise HTTPException(400, "Invalid accession number")
    elif selectors == {"patientId"}:
        patient = params["patientId"]
        if not PATIENT.fullmatch(patient) or patient.endswith("^^^"):
            raise HTTPException(400, "Invalid IHE patient identifier")
    else:
        raise HTTPException(400, "Specify exactly one viewer selector")
    return "/openpacs?" + urlencode(params, quote_via=quote)


@router.get("/iid/launch")
async def launch(request: Request):
    params = parameters(request.scope["query_string"], PARAMS)
    kind, fmt = params.get("requestType"), params.get("format")
    if fmt not in {None, "json"}:
        raise HTTPException(400, "Invalid IID format")
    if kind != ("PATIENT" if "patientID" in params else "STUDY"):
        raise HTTPException(400, "Specify a STUDY UID or accession, or a PATIENT identifier")
    url = viewer_path({key: params[iid_key] for iid_key, key in VIEWER_KEYS.items() if iid_key in params})
    if fmt == "json":
        return {"url": url}
    return RedirectResponse(url, status_code=303)


@router.get("/openpacs")
async def openpacs(request: Request):
    path = viewer_path(parameters(request.scope["query_string"], VIEWER_PARAMS))
    try:
        viewer = httpx.URL(os.getenv("OPENPACS_VIEWER_URL", "http://localhost:3000"))
    except httpx.InvalidURL as exc:
        raise HTTPException(503, "Invalid OpenPACS viewer origin") from exc
    if (viewer.scheme not in {"http", "https"} or not viewer.host or viewer.userinfo
            or viewer.raw_path != b"/" or viewer.fragment):
        raise HTTPException(503, "Invalid OpenPACS viewer origin")
    try:
        gateway = httpx.URL(str(request.url))
    except httpx.InvalidURL as exc:
        raise HTTPException(400, "Invalid gateway URL") from exc
    if (viewer.scheme, viewer.netloc) == (gateway.scheme, gateway.netloc):
        raise HTTPException(503, "OpenPACS viewer points to the gateway")
    return RedirectResponse(str(viewer.join(path)), status_code=303)
