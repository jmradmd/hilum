"""Read-only, patient-bound evidence for a single coordination turn."""

import json
import logging
import os
import re
from functools import cache

import httpx

from hilum.llm.evidence import FHIR_REF, require, verify_resource
from hilum.llm.jcs import sha256_jcs
from .arsenal import ROOT

LOG = logging.getLogger(__name__)
ANONYMOUS = "the patient"
# A chart name becomes prompt input, so only a short plain name is accepted.
PLAIN_NAME = re.compile(r"[^\W\d_]+(?:[ '-][^\W\d_]+)*")


@cache
def seed_resources():
    return {
        entry["request"]["url"]: entry["resource"]
        for path in sorted((ROOT / "data/seed").glob("case-*-fhir.json"))
        for entry in json.loads(path.read_bytes())["entry"]
    }


def given_name(patient):
    names = patient.get("name")
    first = names[0] if isinstance(names, list) and names and isinstance(names[0], dict) else {}
    given = first.get("given")
    name = given[0].strip() if isinstance(given, list) and given and isinstance(given[0], str) else ""
    return name if len(name) <= 40 and PLAIN_NAME.fullmatch(name) else ""


def seed_first_name(patient, accession):
    """Synthetic fallback, only when a seed study binds this accession to the same patient."""
    seed = seed_resources()
    bound = any(
        row["resourceType"] == "ImagingStudy" and row.get("subject", {}).get("reference") == patient
        and any(i.get("value") == accession for i in row.get("identifier", []))
        for row in seed.values()
    )
    return given_name(seed.get(patient, {})) if bound and accession else ""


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

    async def patient_first_name(self, accession):
        """How to address the patient. Read apart from this turn's cited evidence, so it adds no citation."""
        card = Chart(self.http, self.patient, allow_seed=self.allow_seed)
        try:
            name = given_name(await card.read(self.patient))
        except (httpx.HTTPError, ValueError) as exc:
            # Addressing only: the clinical facts are still read and verified, fail closed, by the turn itself.
            LOG.warning("Patient name unavailable (%s)", type(exc).__name__)
            name = ""
        if not name and self.allow_seed:
            name = seed_first_name(self.patient, accession)
        return name or ANONYMOUS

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
