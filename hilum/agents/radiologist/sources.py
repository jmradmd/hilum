"""Read-only, patient-scoped FHIR and DICOMweb metadata."""

import asyncio
import json
import os
import re
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from uuid import NAMESPACE_OID, uuid5

import httpx
import yaml

from hilum.llm.evidence import FHIR_REF, verify_resource

ROOT = Path(__file__).resolve().parents[3]
GUIDELINES = ("acr-actionable-findings-2014", "acr-incidental-adrenal-2017", "fleischner-2017")
UID = re.compile(r"[0-9]+(?:\.[0-9]+)+")
RECORD_TYPES = (
    "MedicationRequest",
    "Observation",
    "ImagingStudy",
    "Procedure",
    "AllergyIntolerance",
    "Condition",
    "ServiceRequest",
)


def guideline(identifier):
    if identifier not in GUIDELINES:
        raise ValueError("Unknown guideline")
    data = yaml.safe_load((ROOT / "config/guidelines" / (identifier + ".yaml")).read_text())
    if data["id"] != identifier:
        raise ValueError("Guideline identity mismatch")
    return {"guideline_refs": [identifier], "guideline": data}


def ref_of(resource):
    return f"{resource['resourceType']}/{resource['id']}"


def patient_of(resource):
    return (resource.get("subject") or resource.get("patient") or {}).get("reference")


def identifiers(study):
    ids = study["identifier"]
    uid = next((x["value"].removeprefix("urn:oid:") for x in ids if x.get("system") == "urn:dicom:uid"), None)
    accession = next(
        (
            x["value"]
            for x in ids
            if x.get("system", "").endswith(":accession")
            or any(c.get("code") == "ACSN" for c in x.get("type", {}).get("coding", []))
        ),
        None,
    )
    return uid, accession


class Sources:
    def __init__(self, http, *, fhir, orthanc, seed_allowed):
        self.http = http
        self.fhir = fhir.rstrip("/")
        self.orthanc = orthanc.rstrip("/")
        self.seed_allowed = seed_allowed
        self.seed = {}
        for path in sorted((ROOT / "data/seed").glob("case-*-fhir.json")):
            for entry in json.loads(path.read_bytes())["entry"]:
                resource = entry["resource"]
                self.seed[ref_of(resource)] = resource

    async def _get(self, url, **kwargs):
        try:
            response = await self.http.get(url, **kwargs)
        except httpx.TransportError:
            if self.seed_allowed:
                return None
            raise
        if response.status_code in (502, 503, 504) and self.seed_allowed:
            return None
        response.raise_for_status()
        return response.json()

    async def resource(self, ref):
        if not FHIR_REF.fullmatch(ref):
            raise ValueError("Invalid resource reference")
        result = await self._get(f"{self.fhir}/{ref}") if self.fhir else None
        if result is None:
            result = self.seed.get(ref) if self.seed_allowed else None
        verify_resource(ref, result)
        return result

    async def search(self, kind, **params):
        result = await self._get(f"{self.fhir}/{kind}", params=params) if self.fhir else None
        if result is None:
            records = (
                [r for r in self.seed.values() if r["resourceType"] == kind] if self.seed_allowed else []
            )
        else:
            records = []
            seen = set()
            base = urlsplit(self.fhir)
            current = f"{self.fhir}/{kind}"
            while True:
                if not isinstance(result, dict) or result.get("resourceType") != "Bundle":
                    raise ValueError("Expected a FHIR search bundle")
                records.extend(e["resource"] for e in result.get("entry", []))
                link = next(
                    (item["url"] for item in result.get("link", []) if item["relation"] == "next"), None
                )
                if not link:
                    break
                candidate = urljoin(current, link)
                page = urlsplit(candidate)
                same_origin = (
                    (page.scheme, page.netloc) == (base.scheme, base.netloc)
                    and (page.path + "/").startswith(base.path.rstrip("/") + "/")
                    and not page.fragment
                )
                if same_origin:
                    current = candidate
                else:
                    loopback = {"localhost", "127.0.0.1", "host.docker.internal"}
                    self_link = next(
                        (item["url"] for item in result.get("link", []) if item.get("relation") == "self" and isinstance(item.get("url"), str)),
                        None,
                    )
                    self_p = urlsplit(self_link) if self_link else None
                    suffix_kind = "/" + kind
                    self_root = (
                        self_p.path[: -len(suffix_kind)]
                        if self_p and self_p.path.endswith(suffix_kind)
                        else (self_p.path.rstrip("/") if self_p else "")
                    )
                    if (
                        self_p
                        and not page.fragment
                        and base.hostname in loopback
                        and page.hostname in loopback
                        and "_getpages" in page.query
                        and (self_p.scheme, self_p.netloc) == (page.scheme, page.netloc)
                        and self_root
                        and (page.path == self_root or page.path.startswith(self_root + "/"))
                    ):
                        current = f"{self.fhir.rstrip('/')}{page.path[len(self_root):]}?{page.query}"
                    else:
                        raise ValueError("Invalid FHIR pagination link")
                if current in seen:
                    raise ValueError("Invalid FHIR pagination link")
                seen.add(current)
                result = await self._get(current)
        return [
            r
            for r in records
            if r.get("resourceType") == kind
            and r.get("status") != "entered-in-error"
            and (not params.get("patient") or patient_of(r) == params["patient"])
        ]

    async def study(
        self, *, study_instance_uid=None, accession=None, patient_ref=None, series_instance_uid=None
    ):
        if not (study_instance_uid or accession or patient_ref or series_instance_uid):
            raise ValueError("Study context required")
        params = {"patient": patient_ref} if patient_ref else {}
        if study_instance_uid or accession:
            params["identifier"] = accession or f"urn:dicom:uid|urn:oid:{study_instance_uid}"
        if series_instance_uid:
            params["series"] = series_instance_uid
        studies = await self.search("ImagingStudy", **params)
        matches = []
        for study in studies:
            uid, acc = identifiers(study)
            if (
                uid
                and acc
                and (not study_instance_uid or study_instance_uid == uid)
                and (not accession or accession == acc)
                and (not series_instance_uid or any(
                    s.get("uid") == series_instance_uid for s in study.get("series", [])
                ))
            ):
                matches.append(study)
        if len(matches) != 1:
            raise ValueError("A unique matching study is required")
        return matches[0]

    async def chart(self, patient):
        if not re.fullmatch(r"Patient/[A-Za-z0-9.-]{1,64}", patient):
            raise ValueError("Invalid patient reference")
        rows = await asyncio.gather(*(self.search(kind, patient=patient, _count="200") for kind in RECORD_TYPES))
        return [r for group in rows for r in group]

    async def qido(self, path, **params):
        password = os.getenv("ORTHANC_PASSWORD") or os.getenv("ORTHANC_ADMIN_PASSWORD")
        auth = (os.getenv("ORTHANC_USERNAME", "admin"), password) if password else None
        try:
            return await self._get(
                self.orthanc + "/dicom-web/" + path,
                headers={"Accept": "application/dicom+json"},
                auth=auth,
                params=params,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403) and self.seed_allowed:
                return None
            raise

    async def series(self, study):
        uid, _ = identifiers(study)
        if not uid or len(uid) > 64 or not UID.fullmatch(uid):
            raise ValueError("Invalid study UID")
        root = f"studies/{uid}/series"
        rows = await self.qido(root, includefield="0008103E") if self.orthanc else None
        if rows is None:
            seed = self.seed.get(ref_of(study)) if self.seed_allowed else None
            if not seed or identifiers(seed) != identifiers(study) or patient_of(seed) != patient_of(study):
                raise ValueError("No synthetic metadata for this study")
            return [
                dict(
                    uid=s["uid"],
                    number=s["number"],
                    description=s["description"],
                    instance_count=s["numberOfInstances"],
                    instances=[
                        {"sop_instance_uid": f"2.25.{uuid5(NAMESPACE_OID, s['uid'] + '/1').int}", "frames": 1}
                    ],
                    source="synthetic_seed",
                )
                for s in seed["series"]
            ]
        result = []
        for row in rows:
            series_uid = tag(row, "0020000E")
            if not isinstance(series_uid, str) or len(series_uid) > 64 or not UID.fullmatch(series_uid):
                raise ValueError("Invalid series UID")
            if tag(row, "0020000D", uid) != uid:
                raise ValueError("Series belongs to another study")
            instances = await self.qido(f"{root}/{series_uid}/instances", includefield="00280008")
            if instances is None:
                raise ValueError("Incomplete live instance metadata")
            # QIDO response order is not necessarily acquisition order.
            if all(tag(item, "00200013") is not None for item in instances):
                instances = sorted(
                    instances, key=lambda item: (int(tag(item, "00200013")), str(tag(item, "00080018")))
                )
            clips = []
            for item in instances:
                sop = tag(item, "00080018")
                if (
                    tag(item, "0020000D", uid) != uid
                    or tag(item, "0020000E", series_uid) != series_uid
                    or not isinstance(sop, str)
                    or len(sop) > 64
                    or not UID.fullmatch(sop)
                ):
                    raise ValueError("Invalid instance metadata")
                clips.append({"sop_instance_uid": sop, "frames": int(tag(item, "00280008", 1))})
            result.append(
                dict(
                    uid=series_uid,
                    number=int(tag(row, "00200011")),
                    description=tag(row, "0008103E", ""),
                    instances=clips,
                    source="dicomweb",
                )
            )
        return result


def tag(row, key, default=None):
    return next(iter(row.get(key, {}).get("Value", [])), default)


def laterality(text):
    words = set(re.findall(r"[a-z]+", text.lower()))
    return {
        side
        for side, labels in (("left", {"l", "lt", "left"}), ("right", {"r", "rt", "right"}))
        if words & labels
    }


def matching_series(series, summary):
    sides = laterality(summary)
    if sides:
        series = [s for s in series if not (laterality(s["description"]) - sides)]
    number = re.search(r"\bseries\s+(\d+)\b", summary, re.I)
    if number:
        series = [s for s in series if s["number"] == int(number[1])]
    return series


def choose_image(series, summary, key_image=None):
    series = matching_series(series, summary)
    if key_image:
        for row in series:
            if key_image.get("series_instance_uid", row["uid"]) != row["uid"]:
                continue
            for instance in row["instances"]:
                if (
                    instance["sop_instance_uid"] == key_image["sop_instance_uid"]
                    and 1 <= key_image.get("frame", 1) <= instance["frames"]
                ):
                    return row, {**key_image, "series_instance_uid": row["uid"]}
        raise ValueError("Signed key image missing from metadata")
    if len(series) > 1:
        words = set(re.findall(r"[a-z]{3,}", summary.lower()))
        ranked = [
            (len(words.intersection(re.findall(r"[a-z]{3,}", row["description"].lower()))), row)
            for row in series
        ]
        best = max(score for score, _ in ranked)
        series = [row for score, row in ranked if best and score == best]
    if len(series) != 1 or len(series[0]["instances"]) != 1 or series[0].get("instance_count", 1) != 1:
        raise ValueError("A specific key image is required")
    row = series[0]
    return row, {
        "series_instance_uid": row["uid"],
        "sop_instance_uid": row["instances"][0]["sop_instance_uid"],
    }


def representative_image(rows, summary):
    """Choose a navigation reference, not a claim that a lesion is visible on that slice."""
    def clinical_terms(text):
        text = re.sub(r"\b(?:without contrast|(?:non|pre)[- ]?contrast)\b", "noncontrast", text.lower())
        text = re.sub(r"\bhepatic\b", "liver", text)
        return set(re.findall(r"[a-z][a-z0-9]*", text)) - {"the", "of", "a", "with", "and", "on", "series", "mr", "ct", "mri"}

    # A delayed follow-up appointment is not a request for the delayed contrast phase.
    text = re.sub(r"\bdelayed\s+follow[- ]?up\b", "followup", summary.lower())
    words = clinical_terms(text)

    def rank(row):
        labels = clinical_terms(row["description"])
        return (
            bool(labels & {"scout", "localizer", "topogram"}),
            -len(words & labels & {"arterial", "portal", "delayed", "noncontrast"}),
            "delayed" in labels and "delayed" not in words,
            -len(words & labels),
            not bool(labels & {"arterial", "ctpa", "cta", "angio", "angiogram", "angiography"}),
            not bool(labels & {"contrast", "enhanced", "portal"}),
            row["number"],
            row["uid"],
        )

    candidates = [
        row for row in matching_series(rows, summary)
        if row["instances"] and len(row["instances"]) == row.get("instance_count", len(row["instances"]))
    ]
    if not candidates:
        return None
    row = min(candidates, key=rank)
    instances = row["instances"]
    return row, {
        "series_instance_uid": row["uid"],
        "sop_instance_uid": instances[len(instances) // 2]["sop_instance_uid"],
    }


def finding_image(study, rows, summary, key_image):
    try:
        return choose_image(rows, summary, key_image)
    except ValueError:
        if key_image is not None:
            raise
        if any(m.get("code") in {"CT", "MR"} for m in study.get("modality", [])):
            return representative_image(rows, summary)
        return None
