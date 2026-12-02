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
from .wado_render import ordered_instances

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
    "DiagnosticReport",
    "DocumentReference",
    "Encounter",
    "RelatedPerson",
    "CareTeam",
    "PractitionerRole",
)
OUTSIDE_REFS = {"DiagnosticReport/syn-dr-d-outside-onc", "DocumentReference/syn-doc-d-outside-onc"}
# Temporal dimensions of the four synthetic duplex clips; never used for live QIDO.
SEED_DUPLEX_FRAMES = {1: 96, 2: 100, 3: 100, 4: 104}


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
        outside_path = ROOT / "data/seed/variants/d-outside-report.fhir.json"
        self._variant_3a = (
            {ref_of(r): r for e in json.loads(outside_path.read_bytes())["entry"] if (r := e["resource"])}
            if outside_path.exists()
            else {}
        )

    def patient_first_name(self, patient, accession):
        def given(record):
            names = record.get("name") or []
            values = names[0].get("given") if names else None
            return values[0].strip() if values and isinstance(values[0], str) else ""

        if first := given(patient):
            return first
        ref = ref_of(patient)
        if self.seed_allowed and accession and any(
            r["resourceType"] == "ImagingStudy" and identifiers(r)[1] == accession and patient_of(r) == ref
            for r in self.seed.values()
        ):
            return given(self.seed.get(ref, {})) or "the patient"
        return "the patient"

    async def _get(self, url, *, strict=False, **kwargs):
        try:
            response = await self.http.get(url, **kwargs)
        except httpx.TransportError:
            if self.seed_allowed and not strict:
                return None
            raise
        if response.status_code in (502, 503, 504) and self.seed_allowed and not strict:
            return None
        response.raise_for_status()
        data = response.json()
        if strict and data is None:
            raise ValueError("Evidence source returned null")
        return data

    def variant_records(self, scenario_variant):
        if scenario_variant != "3A" or not self.seed_allowed:
            return {}
        return dict(self._variant_3a)

    async def resource(self, ref, *, scenario_variant=None, strict=False):
        if not FHIR_REF.fullmatch(ref):
            raise ValueError("Invalid resource reference")
        base_ref = ref.partition("/_history/")[0]
        if base_ref in OUTSIDE_REFS:
            variant = self.variant_records(scenario_variant)
            if base_ref not in variant:
                raise ValueError("Outside report is not in the active chart")
            verify_resource(ref, variant[base_ref])
            return variant[base_ref]
        result = await self._get(f"{self.fhir}/{ref}", strict=strict) if self.fhir else None
        if result is None:
            result = self.seed.get(ref) if self.seed_allowed else None
        verify_resource(ref, result)
        return result

    async def search(self, kind, *, strict=False, **params):
        result = await self._get(f"{self.fhir}/{kind}", params=params, strict=strict) if self.fhir else None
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
                result = await self._get(current, strict=strict)
        return [
            r
            for r in records
            if r.get("resourceType") == kind
            and r.get("status") != "entered-in-error"
            and (not params.get("patient") or patient_of(r) == params["patient"])
        ]

    async def study(
        self, *, study_instance_uid=None, accession=None, patient_ref=None, series_instance_uid=None, strict=False
    ):
        if not (study_instance_uid or accession or patient_ref or series_instance_uid):
            raise ValueError("Study context required")
        params = {"patient": patient_ref} if patient_ref else {}
        if study_instance_uid or accession:
            params["identifier"] = accession or f"urn:dicom:uid|urn:oid:{study_instance_uid}"
        if series_instance_uid:
            params["series"] = series_instance_uid
        studies = await self.search("ImagingStudy", strict=strict, **params)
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

    async def chart(self, patient, *, scenario_variant=None, strict=False):
        if not re.fullmatch(r"Patient/[A-Za-z0-9.-]{1,64}", patient):
            raise ValueError("Invalid patient reference")
        rows = await asyncio.gather(*(self.search(kind, patient=patient, _count="200", strict=strict) for kind in RECORD_TYPES
                                      if kind != "PractitionerRole"))
        records = {
            ref_of(r): r
            for group in rows
            for r in group
            if ref_of(r) not in OUTSIDE_REFS
            and not (
                r.get("resourceType") == "ServiceRequest"
                and (
                    (r.get("status") == "draft" and r.get("intent") == "proposal")
                    or any(
                        i.get("system") == "urn:hilum:provider:service-request"
                        for i in r.get("identifier", [])
                    )
                )
            )
        }
        # PractitionerRole is not in the patient compartment. Follow only this
        # patient's CareTeam references, never search the global role directory.
        roles = sorted({ref for team in records.values() if team["resourceType"] == "CareTeam"
                        for p in team.get("participant", [])
                        if (ref := p.get("member", {}).get("reference", "")).startswith("PractitionerRole/")})
        records.update(zip(roles, await asyncio.gather(*(self.resource(ref, strict=strict) for ref in roles)), strict=True))
        records.update((ref, r) for ref, r in self.variant_records(scenario_variant).items()
                       if patient_of(r) == patient)
        return list(records.values())

    async def verified_chart(self, study, scenario_variant=None):
        patient = patient_of(study)
        records = {ref_of(r): r for r in await self.chart(patient, scenario_variant=scenario_variant, strict=True)}
        if records.get(ref_of(study)) != study:
            raise ValueError("Chart does not match the selected study")
        for ref, observed in zip(records, await asyncio.gather(*(
            self.resource(ref, scenario_variant=scenario_variant, strict=True) for ref in records
        )), strict=True):
            if observed != records[ref]:
                raise ValueError("Chart changed after lookup")
        return records


    @staticmethod
    def chart_fields(records):
        # Do not place attachment data, narrative HTML, or full DICOM catalogs in prompts.
        fields = ("description", "conclusion", "code", "medicationCodeableConcept", "valueQuantity",
                  "valueString", "valueCodeableConcept", "note", "status", "effectiveDateTime",
                  "performedDateTime", "performedPeriod", "started", "reaction", "telecom",
                  "period", "reasonCode", "clinicalStatus", "type", "requester", "participant")
        return {ref: {k: r[k] for k in fields if k in r} for ref, r in records.items()}

    async def qido(self, path, *, strict=False, **params):
        password = os.getenv("ORTHANC_PASSWORD") or os.getenv("ORTHANC_ADMIN_PASSWORD")
        auth = (os.getenv("ORTHANC_USERNAME", "admin"), password) if password else None
        try:
            return await self._get(
                self.orthanc + "/dicom-web/" + path,
                headers={"Accept": "application/dicom+json"},
                auth=auth,
                params=params,
                strict=strict,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403) and self.seed_allowed and not strict:
                return None
            raise

    async def series(self, study, *, strict=False):
        uid, _ = identifiers(study)
        if not uid or len(uid) > 64 or not UID.fullmatch(uid):
            raise ValueError("Invalid study UID")
        root = f"studies/{uid}/series"
        rows = await self.qido(root, strict=strict, includefield="0008103E") if self.orthanc else None
        if rows is None:
            seed = self.seed.get(ref_of(study)) if self.seed_allowed else None
            if not seed or identifiers(seed) != identifiers(study) or patient_of(seed) != patient_of(study):
                raise ValueError("No synthetic metadata for this study")
            return [
                dict(
                    uid=s["uid"],
                    number=s["number"],
                    description=s["description"],
                    modality=s["modality"]["code"],
                    instance_count=s["numberOfInstances"],
                    instances=[
                        {"sop_instance_uid": f"2.25.{uuid5(NAMESPACE_OID, s['uid'] + '/' + str(i)).int}",
                         "frames": SEED_DUPLEX_FRAMES[s["number"]] if strict and seed["id"] == "syn-img-a001" else 1}
                        for i in range(1, (s["numberOfInstances"] if strict else 1) + 1)
                    ],
                    source="synthetic_seed",
                )
                for s in seed["series"]
            ]
        study_modalities = {m["code"] for m in study.get("modality", []) if m.get("code")}
        study_modality = next(iter(study_modalities)) if len(study_modalities) == 1 else None
        validated = []
        for row in rows:
            series_uid = tag(row, "0020000E")
            if not isinstance(series_uid, str) or len(series_uid) > 64 or not UID.fullmatch(series_uid):
                raise ValueError("Invalid series UID")
            if tag(row, "0020000D", uid) != uid:
                raise ValueError("Series belongs to another study")
            modality = tag(
                row,
                "00080060",
                next(
                    (
                        s["modality"]["code"]
                        for s in study.get("series", [])
                        if s["uid"] == series_uid and s.get("modality", {}).get("code")
                    ),
                    study_modality,
                ),
            )
            validated.append((row, series_uid, modality))

        sem = asyncio.Semaphore(8)

        async def fetch_series(row, series_uid, modality):
            async with sem:
                instances = await self.qido(
                    f"{root}/{series_uid}/instances",
                    strict=strict,
                    includefield=["00280008", "00200032", "00200037", "00200013"],
                )
            if instances is None:
                raise ValueError("Incomplete live instance metadata")
            # QIDO response order is not necessarily acquisition order.
            instances = ordered_instances(instances, modality)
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
            return dict(
                uid=series_uid,
                number=int(tag(row, "00200011")),
                description=tag(row, "0008103E", ""),
                modality=modality,
                instance_count=len(clips),
                instances=clips,
                source="dicomweb",
            )

        return list(await asyncio.gather(*(fetch_series(r, suid, mod) for r, suid, mod in validated)))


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
