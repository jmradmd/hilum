"""Read-only, patient-bound evidence for a single coordination turn."""

import json
import os
from functools import cache

import httpx

from hilum.llm.evidence import FHIR_REF, require, verify_resource
from hilum.llm.jcs import sha256_jcs
from .arsenal import ROOT


@cache
def seed_resources():
    return {
        entry["request"]["url"]: entry["resource"]
        for path in sorted((ROOT / "data/seed").glob("case-*-fhir.json"))
        for entry in json.loads(path.read_bytes())["entry"]
    }


class Chart:
    def __init__(self, http, patient, *, allow_seed):
        require(FHIR_REF.fullmatch(patient) and patient.startswith("Patient/"), "Invalid patient reference")
        self.http = http
        self.base = os.getenv("WINTEHR_FHIR_BASE", "http://host.docker.internal:8888/fhir").rstrip("/")
        self.patient = patient
        self.allow_seed = allow_seed
        self.offline = False
        self.observed = {}
        self.team_roles = set()

    async def read(self, ref):
        require(FHIR_REF.fullmatch(ref) and not ({".", ".."} & set(ref.split("/"))), "Invalid FHIR reference")
        if not self.offline:
            try:
                response = await self.http.get(f"{self.base}/{ref}")
                response.raise_for_status()
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.HTTPStatusError) as exc:
                unavailable = not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code in {502, 503, 504}
                if not unavailable or not self.allow_seed or self.observed:
                    raise
                # Never mix live and seed evidence or downgrade the gate's second read.
                self.offline = True
            else:
                resource = response.json()
        if self.offline:
            resource = seed_resources().get(ref)
        require(isinstance(resource, dict) and "resourceType" in resource and "id" in resource,
                "Missing FHIR resource")
        verify_resource(ref, resource)
        owner = (resource.get("subject") or resource.get("patient") or {}).get("reference")
        require(ref == self.patient or owner == self.patient or ref in self.team_roles, "FHIR patient mismatch")
        digest = sha256_jcs(resource)
        require(self.observed.setdefault(ref, digest) == digest, "Chart changed during verification")
        if resource["resourceType"] == "CareTeam" and resource["status"] == "active":
            self.team_roles.update(
                member["member"]["reference"] for member in resource.get("participant", [])
                if member.get("member", {}).get("reference", "").startswith("PractitionerRole/")
            )
        return resource

    async def verify(self, ref):
        require(ref in self.observed, "Citation outside this turn's verified chart")
        return await self.read(ref)

    async def related_people(self):
        if self.offline:
            return [ref for ref, row in seed_resources().items() if row["resourceType"] == "RelatedPerson"
                    and row["patient"]["reference"] == self.patient]
        response = await self.http.get(f"{self.base}/RelatedPerson", params={"patient": self.patient})
        response.raise_for_status()
        bundle = response.json()
        require(bundle.get("resourceType") == "Bundle" and bundle.get("type") == "searchset"
                and not any(link.get("relation") == "next" for link in bundle.get("link", [])),
                "Incomplete proxy lookup")
        refs = []
        for entry in bundle.get("entry", []):
            row = entry["resource"]
            require(row["resourceType"] == "RelatedPerson" and row["patient"]["reference"] == self.patient,
                    "Unrelated proxy candidate")
            refs.append("RelatedPerson/" + row["id"])
        return refs
