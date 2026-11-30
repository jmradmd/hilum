"""Patient-scoped FHIR reads and deterministic record match projections."""
import asyncio
import re
from datetime import UTC, date, datetime
from urllib.parse import urljoin, urlsplit

import httpx

from hilum.llm.evidence import FHIR_REF, require, verify_resource
from hilum.llm.jcs import sha256_jcs
from .settings import COPY, RX, SEED

MED = "MedicationRequest/syn-medreq-enoxaparin"
TKA = "Procedure/syn-proc-tka"
ORDER = "ServiceRequest/syn-sr-duplex"
ALLERGY = "AllergyIntolerance/syn-allergy-contrast"
OBS = {k: "Observation/syn-obs-" + k for k in ("hgb-pre", "hgb-post", "egfr", "ddimer")}
LAB_CODES = {"hgb-pre": "718-7", "hgb-post": "718-7", "egfr": "98979-8", "ddimer": "48066-5"}
MED_REFS = [MED, TKA, OBS["hgb-pre"], OBS["hgb-post"]]
ACTIVE = {"MedicationRequest": "active,on-hold", "MedicationStatement": "active,intended",
          "MedicationAdministration": "in-progress"}


def coded(concept, system, code):
    return any(c.get("system") == system and c.get("code") == code for c in concept.get("coding", []))


def med_status(resource):
    codes = [c.get("code") for c in resource.get("medicationCodeableConcept", {}).get("coding", [])
             if c.get("system") == RX["system"]]
    mappings = RX["scd_sbd_to_ingredient_map"] | RX["related_concept_to_ingredient_map"]
    members = {m["rxcui"] for m in RX["members"]}
    if any(mappings.get(code, code) in members for code in codes):
        return "active_found"
    if not codes or any(code not in RX["non_members"] or "require" in RX["non_members"][code] for code in codes):
        return "indeterminate"
    return "absent"


class Chart:
    def __init__(self, http, base, patient, allow_seed, proposals):
        require(re.fullmatch(r"Patient/[A-Za-z0-9.-]{1,64}", patient), "Invalid patient reference")
        self.http, self.base, self.patient = http, base.rstrip("/") + "/", patient
        self.allow_seed, self.proposals = allow_seed, proposals
        self.offline = False
        self.observed = {}

    async def open(self):
        try:
            return await self.read(self.patient)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            if not self.allow_seed or self.patient not in SEED:
                raise
            self.offline = True
            return await self.read(self.patient)

    async def read(self, ref, *, authoritative=False):
        require(FHIR_REF.fullmatch(ref), "Invalid FHIR reference")
        if not authoritative and ref in self.proposals:
            resource = self.proposals[ref]
        elif not authoritative and self.offline:
            resource = SEED.get(ref)
        else:
            response = await self.http.get(self.base + ref)
            response.raise_for_status()
            resource = response.json()
        verify_resource(ref, resource)
        owner = resource.get("subject", resource.get("patient", {})).get("reference")
        require(ref == self.patient or owner == self.patient, "FHIR patient mismatch")
        digest = sha256_jcs(resource)
        require(self.observed.setdefault(ref, digest) == digest, "Chart changed during verification")
        return resource

    async def search(self, kind, statuses):
        url = self.base + kind
        params = {"patient": self.patient.split("/")[1], "status": statuses}
        seen, identities, rows = set(), set(), []
        total = None
        while url:
            require(url not in seen, "FHIR pagination cycle")
            seen.add(url)
            reply = await self.http.get(url, params=params)
            reply.raise_for_status()
            page = reply.json()
            require(page["resourceType"] == "Bundle" and page["type"] == "searchset", "Invalid FHIR search")
            if "total" in page:
                require(type(page["total"]) is int and page["total"] >= 0, "Invalid FHIR count")
                require(total is None or page["total"] == total, "FHIR result count changed")
                total = page["total"]
            for entry in page.get("entry", []):
                r = entry["resource"]
                require(r["resourceType"] == kind and r["subject"]["reference"] == self.patient
                        and r["status"] in statuses.split(","), "Unexpected medication search result")
                verify_resource(f"{kind}/{r['id']}", r)
                require(r["id"] not in identities, "Duplicate medication search result")
                identities.add(r["id"])
                rows.append(r)
            links = [link["url"] for link in page.get("link", []) if link["relation"] == "next"]
            require(len(links) <= 1, "Ambiguous FHIR pagination")
            require(not links or isinstance(links[0], str) and links[0], "Empty next page")
            url = urljoin(str(reply.url), links[0]) if links else None
            if url:
                parsed, base = urlsplit(url), urlsplit(self.base)
                in_fhir_path = parsed.path == base.path.rstrip("/") or parsed.path.startswith(base.path)
                require((parsed.scheme, parsed.netloc) == (base.scheme, base.netloc)
                        and in_fhir_path and not parsed.fragment, "Untrusted FHIR page")
            params = None
        require(total is None or len(rows) == total, "Incomplete FHIR search")
        return rows

    async def absence(self):
        status, refs = "absent", []
        for kind, statuses in ACTIVE.items():
            try:
                for resource in await self.search(kind, statuses):
                    refs.append(f"{kind}/{resource['id']}")
                    result = med_status(resource)
                    if result == "active_found" or status == "absent":
                        status = result
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
                if status != "active_found":
                    status = "indeterminate"
        return status, refs

    async def claims(self, *, include_absence=True):
        claims = []

        def add(key, template, refs, fields, **slots):
            text = COPY["record_match_templates"][template].format(**slots)
            claims.append(dict(claim_id=key, template=template, label="Record match", status="verified",
                               text=text, fhir_refs=refs, fields=fields))

        if self.patient == "Patient/syn-patient-casea":
            refs = [MED, TKA, ORDER, ALLERGY, *OBS.values()]
            async def available(ref):
                try:
                    return await self.read(ref)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 404:
                        raise
                    return None
            chart = dict(zip(refs, await asyncio.gather(*(available(ref) for ref in refs)), strict=True))
            for key, ref in OBS.items():
                obs = chart[ref]
                if not obs or obs["status"] not in {"final", "amended", "corrected"}:
                    continue
                if not coded(obs["code"], "http://loinc.org", LAB_CODES[key]):
                    continue
                q = obs["valueQuantity"]
                require(type(q["value"]) in (float, int) and bool(q["unit"]), "Invalid observation quantity")
                slots = dict(display=obs["code"]["text"], value=q["value"], unit=q["unit"],
                             date=obs["effectiveDateTime"][:10], status=obs["status"])
                template = "observation_quantity"
                for interval in obs.get("referenceRange", []):
                    high = interval.get("high", {})
                    if high.get("unit") == q["unit"] and q["value"] > high["value"]:
                        template += ".above_range_high"
                        slots.update(high=high["value"], high_unit=high["unit"])
                        break
                add("a-" + key, template, [ref], slots, **slots)

            proc, order, med, allergy = (chart[r] for r in (TKA, ORDER, MED, ALLERGY))
            if (proc and order and proc["status"] == "completed"
                    and coded(proc["code"], "http://snomed.info/sct", "609588000")):
                verify_resource(TKA, {"resource": proc, "checks": {"laterality": "right"}})
                performed = date.fromisoformat(proc["performedDateTime"][:10])
                days = (date.fromisoformat(order["authoredOn"][:10]) - performed).days
                add(f"a-postop-day{days}", "procedure_performed", [TKA, ORDER], {"days": days},
                    display=proc["code"]["text"], status=proc["status"], date=performed.isoformat(), days=days)
            cap = COPY["quoted_field_max_chars"]
            if med:
                slots = dict(display=med["medicationCodeableConcept"]["text"], status=med["status"])
                add("a-medication", "medication_order_status", [MED], slots, **slots, date=med["authoredOn"][:10])
                if med["status"] == "stopped" and med.get("statusReason", {}).get("text"):
                    reason = med["statusReason"]["text"][:cap]
                    end = med["dosageInstruction"][0]["timing"]["repeat"]["boundsPeriod"]["end"][:10]
                    fields = {"status": med["status"], "statusReason": reason, "date": end}
                    if proc and proc["status"] == "completed":
                        days = (date.fromisoformat(end) - date.fromisoformat(proc["performedDateTime"][:10])).days
                        fields["postoperative_day"] = days
                        fields["postoperative_day_display"] = f"POD {days}"
                    add("a-stop-reason", "quoted_field.status_reason", [MED], fields,
                        **slots, date=end, status_reason=reason)
            if allergy and allergy.get("verificationStatus", {}).get("coding", [{}])[0].get("code") == "confirmed":
                manifestation = allergy["reaction"][0]["manifestation"][0]
                status = allergy["clinicalStatus"]["coding"][0]["code"]
                add("a-contrast-allergy", "allergy_recorded", [ALLERGY],
                    {"clinical_status": status, "manifestation": manifestation, "substance": allergy["code"],
                     "severity": allergy["reaction"][0]["severity"]},
                    display=allergy["code"]["text"], clinical_status=status, reaction=manifestation["text"],
                    date=allergy["recordedDate"][:10] if allergy.get("recordedDate") else "date unavailable")
            if order and order.get("reasonCode"):
                reason = order["reasonCode"][0]["text"][:cap]
                add("a-order-reason", "quoted_field.order_reason", [ORDER], {"reason": reason},
                    display=order["code"]["text"], reason=reason, date=order["authoredOn"][:10])

        if include_absence:
            status, refs = await self.absence()
            if status == "absent":
                patient_id = self.patient.split("/")[1]
                queries = [q.format(patient=patient_id) for q in RX["searched_queries"]]
                add("a-no-anticoagulant", "absence_search.anticoagulant", [self.patient, *refs], {"queries": queries},
                    checked_at=datetime.now(UTC).isoformat())
            else:
                claims.append(dict(claim_id="a-no-anticoagulant", template="absence_search.anticoagulant",
                                   status=status, fhir_refs=refs))
        return claims
