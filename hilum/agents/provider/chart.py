"""Patient-scoped FHIR reads and deterministic record match projections."""
import asyncio
import re
from datetime import UTC, date, datetime
from urllib.parse import urljoin, urlsplit

import httpx

from hilum.llm.evidence import FHIR_REF, require, verify_resource
from hilum.llm.jcs import sha256_jcs
from .settings import COPY, OUTSIDE_REFS, RX, SEED, outside_resources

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


def _concept_text(concept):
    if not isinstance(concept, dict):
        return ""
    if concept.get("text"):
        return str(concept["text"]).strip()
    for coding in concept.get("coding", []):
        if isinstance(coding, dict) and coding.get("display"):
            return str(coding["display"]).strip()
    return ""


def _invalidated(resource):
    if not isinstance(resource, dict) or resource.get("status") == "entered-in-error":
        return True
    ver = resource.get("verificationStatus")
    if isinstance(ver, dict):
        codes = {str(c.get("code", "")).strip().lower() for c in ver.get("coding", []) if isinstance(c, dict)}
        if isinstance(ver.get("text"), str):
            codes.add(ver["text"].strip().lower())
        return bool(codes & {"entered-in-error", "refuted"})
    if isinstance(ver, str):
        return ver.strip().lower() in {"entered-in-error", "refuted"}
    return False


def _iso_date(raw):
    value = str(raw or "")[:10]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _quoted(text):
    limit = COPY["quoted_field_max_chars"]
    if len(text) <= limit:
        return text
    prefix = text[:limit]
    return (prefix if text[limit].isspace() else re.sub(r"\s+\S*$", "", prefix)).rstrip()


def _notes(resource):
    return " ".join(n["text"].strip() for n in resource.get("note", []) if n.get("text"))


def study_accessions(study):
    return [i["value"] for i in study.get("identifier", []) if i.get("value") and (
        i.get("system", "").endswith(":accession")
        or any(c.get("code") == "ACSN" for c in i.get("type", {}).get("coding", []))
    )]


_DEMO_SUBJECTS = {
    accession: study["subject"]["reference"]
    for study in SEED.values() if study["resourceType"] == "ImagingStudy"
    for accession in study_accessions(study)
}


def patient_first_name(patient, accession):
    """Prefer the current chart, with a subject-matched synthetic study fallback."""
    def first(resource):
        names = resource.get("name") or []
        given = names[0].get("given") if names else None
        return given[0].strip() if given and isinstance(given[0], str) else ""

    name = first(patient)
    subject = _DEMO_SUBJECTS.get(accession)
    if not name and subject == "Patient/" + patient.get("id", ""):
        name = first(SEED[subject])
    return name


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "host.docker.internal"})


def _resolve_next_fhir_url(base_url: str, reply_url: str, page: dict, next_link: str, kind: str) -> str:
    candidate = urljoin(reply_url, next_link)
    parsed, base = urlsplit(candidate), urlsplit(base_url)
    in_fhir_path = parsed.path == base.path.rstrip("/") or parsed.path.startswith(base.path)
    if (parsed.scheme, parsed.netloc) == (base.scheme, base.netloc) and in_fhir_path and not parsed.fragment:
        return candidate
    self_links = [link.get("url") for link in page.get("link", []) if link.get("relation") == "self" and isinstance(link.get("url"), str)]
    if (
        not parsed.fragment
        and base.hostname in _LOOPBACK_HOSTS
        and parsed.hostname in _LOOPBACK_HOSTS
        and "_getpages" in parsed.query
        and self_links
    ):
        self_parsed = urlsplit(self_links[0])
        suffix_kind = "/" + kind
        self_root = self_parsed.path[:-len(suffix_kind)] if self_parsed.path.endswith(suffix_kind) else self_parsed.path.rstrip("/")
        if (
            (self_parsed.scheme, self_parsed.netloc) == (parsed.scheme, parsed.netloc)
            and self_root
            and (parsed.path == self_root or parsed.path.startswith(self_root + "/"))
        ):
            rel_suffix = parsed.path[len(self_root):]
            return f"{base_url.rstrip('/')}{rel_suffix}?{parsed.query}"
    raise ValueError("Untrusted FHIR page")


class Chart:
    def __init__(self, http, base, patient, allow_seed, proposals, scenario_variant=None):
        require(re.fullmatch(r"Patient/[A-Za-z0-9.-]{1,64}", patient), "Invalid patient reference")
        self.http, self.base, self.patient = http, base.rstrip("/") + "/", patient
        self.allow_seed, self.proposals = allow_seed, proposals
        self.offline = False
        self.observed = {}
        self.scenario_variant = scenario_variant
        self.team_refs = set()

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
        if ref.partition("/_history/")[0] in OUTSIDE_REFS:
            require(self.patient == "Patient/syn-patient-cased" and self.scenario_variant == "3A"
                    and not authoritative, "Outside report not active for this chart")
            resource = outside_resources().get(ref)
        elif not authoritative and ref in self.proposals:
            resource = self.proposals[ref]
        elif not authoritative and self.offline:
            resource = SEED.get(ref)
        else:
            response = await self.http.get(self.base + ref)
            response.raise_for_status()
            resource = response.json()
        verify_resource(ref, resource)
        owner = resource.get("subject", resource.get("patient", {})).get("reference")
        require(ref == self.patient or owner == self.patient or ref in self.team_refs, "FHIR patient mismatch")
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
            url = _resolve_next_fhir_url(self.base, str(reply.url), page, links[0], kind) if links else None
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

        def add(key, template, refs, **fields):
            text = COPY["record_match_templates"][template].format(**fields)
            claims.append(dict(claim_id=key, template=template, label="Record match", status="verified",
                               text=text, fhir_refs=refs, fields=fields))

        core_refs = ()
        if self.patient == "Patient/syn-patient-casea":
            core_refs = (MED, TKA, ORDER, ALLERGY, *OBS.values())
            async def available(ref):
                try:
                    return await self.read(ref)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 404:
                        raise
                    return None
            chart = dict(zip(core_refs, await asyncio.gather(*(available(ref) for ref in core_refs)), strict=True))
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
                add("a-" + key, template, [ref], **slots)

            proc, order, med, allergy = (chart[r] for r in (TKA, ORDER, MED, ALLERGY))
            if (proc and order and proc["status"] == "completed"
                    and coded(proc["code"], "http://snomed.info/sct", "609588000")):
                verify_resource(TKA, {"resource": proc, "checks": {"laterality": "right"}})
                performed = date.fromisoformat(proc["performedDateTime"][:10])
                days = (date.fromisoformat(order["authoredOn"][:10]) - performed).days
                add(f"a-postop-day{days}", "procedure_performed", [TKA, ORDER],
                    display=proc["code"]["text"], status=proc["status"], date=performed.isoformat(), days=days)
            if med:
                slots = dict(display=med["medicationCodeableConcept"]["text"], status=med["status"])
                add("a-medication", "medication_order_status", [MED], **slots, date=med["authoredOn"][:10])
                if med["status"] == "stopped" and med.get("statusReason", {}).get("text"):
                    reason = _quoted(med["statusReason"]["text"])
                    end = med["dosageInstruction"][0]["timing"]["repeat"]["boundsPeriod"]["end"][:10]
                    fields = dict(slots, date=end, statusReason=reason, status_reason=reason)
                    if proc and proc["status"] == "completed":
                        days = (date.fromisoformat(end) - date.fromisoformat(proc["performedDateTime"][:10])).days
                        fields["postoperative_day"] = days
                        fields["postoperative_day_display"] = f"POD {days}"
                    add("a-stop-reason", "quoted_field.status_reason", [MED], **fields)
            if allergy and allergy.get("verificationStatus", {}).get("coding", [{}])[0].get("code") == "confirmed":
                manifestation = allergy["reaction"][0]["manifestation"][0]
                status = allergy["clinicalStatus"]["coding"][0]["code"]
                add("a-contrast-allergy", "allergy_recorded", [ALLERGY],
                    manifestation=manifestation, substance=allergy["code"], severity=allergy["reaction"][0]["severity"],
                    display=allergy["code"]["text"], clinical_status=status, reaction=manifestation["text"],
                    date=allergy["recordedDate"][:10] if allergy.get("recordedDate") else "date unavailable")
            if order and order.get("reasonCode"):
                reason = _quoted(order["reasonCode"][0]["text"])
                add("a-order-reason", "quoted_field.order_reason", [ORDER],
                    display=order["code"]["text"], reason=reason, date=order["authoredOn"][:10])
        # Core Case A resources have stricter code/laterality checks; never re-project them generically.
        await self._multi_patient_claims(claims, add, exclude_refs=core_refs)

        if include_absence:
            status, refs = await self.absence()
            if status == "absent":
                patient_id = self.patient.split("/")[1]
                queries = [q.format(patient=patient_id) for q in RX["searched_queries"]]
                add("a-no-anticoagulant", "absence_search.anticoagulant", [self.patient, *refs], queries=queries,
                    checked_at=datetime.now(UTC).isoformat())
            else:
                claims.append(dict(claim_id="a-no-anticoagulant", template="absence_search.anticoagulant",
                                   status=status, fhir_refs=refs))
        return claims

    async def patient_resources(self, kind, *, skip_proposals=False, exclude_refs=()):
        pid = self.patient.split("/")[1]
        rows = []
        if not self.offline:
            try:
                url = self.base + kind
                params = {"patient": pid, "_count": "200"}
                seen = set()
                while url:
                    require(url not in seen, "FHIR pagination cycle")
                    seen.add(url)
                    reply = await self.http.get(url, params=params)
                    reply.raise_for_status()
                    page = reply.json()
                    require(page.get("resourceType") == "Bundle" and page.get("type") == "searchset",
                            "Invalid FHIR search")
                    for entry in page.get("entry", []):
                        r = entry.get("resource")
                        if isinstance(r, dict):
                            rows.append(r)
                    links = [link["url"] for link in page.get("link", []) if link.get("relation") == "next"]
                    require(len(links) <= 1, "Ambiguous FHIR pagination")
                    require(not links or isinstance(links[0], str) and links[0], "Empty next page")
                    url = _resolve_next_fhir_url(self.base, str(reply.url), page, links[0], kind) if links else None
                    params = None
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if not self.allow_seed or self.patient not in SEED:
                    raise
                self.offline = True
        if self.offline:
            rows = [
                r for ref, r in SEED.items()
                if "/_history/" not in ref and isinstance(r, dict) and r.get("resourceType") == kind
            ]
        if self.scenario_variant == "3A" and self.patient == "Patient/syn-patient-cased" and kind in {
            "DiagnosticReport", "DocumentReference"
        }:
            rows.extend(r for r in outside_resources().values() if r["resourceType"] == kind)
        seen_ids = set()
        refs_to_read = []
        tracked = {ref.partition("/_history/")[0] for ref in self.proposals} if kind == "ServiceRequest" else set()
        for r in rows:
            rid = r.get("id")
            owner = (r.get("subject") or r.get("patient") or {}).get("reference")
            if (r.get("resourceType") != kind or not isinstance(rid, str) or not rid
                    or rid in seen_ids or owner != self.patient or _invalidated(r)):
                continue
            if skip_proposals and (r.get("intent") == "proposal" or r.get("status") == "draft"):
                continue
            ref = f"{kind}/{rid}"
            if ref in OUTSIDE_REFS and self.scenario_variant != "3A":
                continue
            if ref in exclude_refs or (kind == "ServiceRequest" and not rid.startswith("syn-") and ref not in tracked):
                continue
            seen_ids.add(rid)
            refs_to_read.append(ref)

        async def _read_optional(ref):
            try:
                return await self.read(ref)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                return None

        loaded = await asyncio.gather(*(_read_optional(ref) for ref in refs_to_read))
        return [item for item in loaded if item is not None]

    async def _multi_patient_claims(self, claims, add, *, exclude_refs=()):
        kinds = ("Condition", "Procedure", "MedicationRequest", "AllergyIntolerance", "Observation", "ServiceRequest",
                 "ImagingStudy")
        if self.patient != "Patient/syn-patient-casea":
            kinds += ("DiagnosticReport", "DocumentReference", "CareTeam")
        grouped = dict(
            zip(
                kinds,
                await asyncio.gather(
                    *(self.patient_resources(k, skip_proposals=k in {"ServiceRequest", "MedicationRequest"},
                                             exclude_refs=exclude_refs) for k in kinds)
                ),
                strict=True,
            )
        )

        for kind, statuses, field in (("DiagnosticReport", {"final", "amended", "corrected"}, "conclusion"),
                                      ("DocumentReference", {"current"}, "description")):
            for item in grouped.get(kind, []):
                if (item.get("status") in statuses and item.get("docStatus") != "entered-in-error"
                        and item.get(field)):
                    ref = f"{kind}/{item['id']}"
                    title = _concept_text(item.get("code") or item.get("type"))
                    when = str(item.get("effectiveDateTime") or item.get("issued") or item.get("date") or "")[:10]
                    claims.append(dict(claim_id=item["id"], template="outside_report" if ref in OUTSIDE_REFS
                                       else "report_recorded", label="Record match", status="verified",
                                       text=": ".join(filter(None, [title, item[field]])), fhir_refs=[ref],
                                       fields=dict(display=title, date=when, status=item["status"], value=item[field])))
        for team in grouped.get("CareTeam", []):
            if team.get("status") != "active":
                continue
            for member in team.get("participant", []):
                ref = member.get("member", {}).get("reference", "")
                if (not ref.startswith("PractitionerRole/") or
                        not any(_concept_text(r).lower() == "ordering provider" for r in member.get("role", []))):
                    continue
                self.team_refs.add(ref)
                role = await self.read(ref)
                phones = [p["value"] for p in role.get("telecom", [])
                          if p.get("system") == "phone" and p.get("use") != "old" and p.get("value")]
                if role.get("active") is not True or not phones:
                    continue
                refs = [ref, f"CareTeam/{team['id']}"]
                fields = {"callback_phone": phones[0]}
                window = next(
                    (
                        ext["valueString"].strip()
                        for p in role.get("telecom", [])
                        if p.get("system") == "phone" and p.get("use") != "old"
                        for ext in p.get("extension", [])
                        if isinstance(ext, dict)
                        and ext.get("url") == "urn:openpacs:synthetic:callback-window"
                        and isinstance(ext.get("valueString"), str)
                        and ext["valueString"].strip()
                    ),
                    None,
                )
                if not window and isinstance(role.get("availabilityExceptions"), str):
                    window = role["availabilityExceptions"].strip() or None
                if window:
                    fields["callback_window"] = window
                clinician = role.get("practitioner", {}).get("reference", "")
                if clinician.startswith("Practitioner/"):
                    self.team_refs.add(clinician)
                    practitioner = await self.read(clinician)
                    name = next(iter(practitioner.get("name", [])), {})
                    fields["ordering_md"] = " ".join(filter(None, [*name.get("given", []), name.get("family"),
                                                                   *name.get("suffix", [])]))
                    refs.append(clinician)
                window_note = f", window {window}" if window else ""
                claims.append(dict(claim_id=role["id"], template="ordering_provider_callback", label="Record match",
                                   status="verified", text=f"Ordering clinician: {fields.get('ordering_md', '')}, "
                                   f"callback {phones[0]}{window_note}.", fhir_refs=refs, fields=fields))

        active_orders = [
            sr for sr in grouped["ServiceRequest"]
            if sr.get("intent") != "proposal" and sr.get("status") != "draft"
        ]
        ref_date, date_ref = None, None
        for rows, field in ((grouped["ImagingStudy"], "started"), (active_orders, "authoredOn"),
                            (grouped["Observation"], "effectiveDateTime")):
            for row in rows:
                dt = _iso_date(row.get(field) or row.get("issued"))
                if dt and (ref_date is None or dt > ref_date):
                    ref_date, date_ref = dt, f"{row['resourceType']}/{row['id']}"
            if ref_date:
                break

        for obs in grouped["Observation"]:
            if obs.get("status") not in {"final", "amended", "corrected"}:
                continue
            ref = f"Observation/{obs['id']}"
            display = _concept_text(obs.get("code"))
            if not display:
                continue
            obs_date = str(obs.get("effectiveDateTime") or obs.get("issued") or "")[:10] or "recorded"
            q = obs.get("valueQuantity")
            if isinstance(q, dict) and type(q.get("value")) in (float, int) and bool(q.get("unit")):
                slots = dict(display=display, value=q["value"], unit=q["unit"], date=obs_date, status=obs["status"])
                template = "observation_quantity"
                for interval in obs.get("referenceRange", []):
                    high = interval.get("high") or {}
                    if (high.get("unit") == q["unit"] and type(high.get("value")) in (float, int)
                            and q["value"] > high["value"]):
                        template += ".above_range_high"
                        slots.update(high=high["value"], high_unit=high["unit"])
                        break
                add(f"obs-{obs['id']}", template, [ref], **slots)
                continue
            comps = obs.get("component") or []
            sys_q = next((c.get("valueQuantity") for c in comps if coded(c.get("code", {}), "http://loinc.org", "8480-6")), None)
            dia_q = next((c.get("valueQuantity") for c in comps if coded(c.get("code", {}), "http://loinc.org", "8462-4")), None)
            if (isinstance(sys_q, dict) and isinstance(dia_q, dict)
                    and type(sys_q.get("value")) in (float, int) and type(dia_q.get("value")) in (float, int)):
                unit = sys_q.get("unit") or dia_q.get("unit") or "mmHg"
                slots = dict(display=display, value=f"{sys_q['value']}/{dia_q['value']}",
                             unit=unit, date=obs_date, status=obs["status"])
                add(f"obs-{obs['id']}", "observation_quantity", [ref], **slots)
                continue
            text_val = obs.get("valueString") or _concept_text(obs.get("valueCodeableConcept"))
            if text_val:
                value = _quoted(str(text_val))
                claims.append(dict(
                    claim_id=f"obs-{obs['id']}",
                    template="observation_recorded",
                    label="Record match",
                    status="verified",
                    text=f"{display}: {value} on {obs_date} (status {obs['status']}).",
                    fhir_refs=[ref],
                    fields=dict(display=display, value=value, date=obs_date, status=obs["status"]),
                ))

        for proc in grouped["Procedure"]:
            if proc.get("status") != "completed":
                continue
            ref = f"Procedure/{proc['id']}"
            display = _concept_text(proc.get("code"))
            if not display:
                continue
            perf_raw = str(
                proc.get("performedDateTime")
                or (proc.get("performedPeriod") or {}).get("end")
                or (proc.get("performedPeriod") or {}).get("start")
                or ""
            )[:10]
            perf_dt = _iso_date(perf_raw)
            days = (ref_date - perf_dt).days if perf_dt and ref_date else None
            if days is not None and 0 <= days <= 90:
                slots = dict(display=display, status=proc["status"], date=perf_dt.isoformat(), days=days)
                add(f"proc-{proc['id']}", "procedure_performed", [ref, date_ref], **slots)
            else:
                claims.append(dict(
                    claim_id=f"proc-{proc['id']}",
                    template="procedure_recorded",
                    label="Record match",
                    status="verified",
                    text=(f"{display} performed {perf_raw or 'previously'} (status {proc['status']}). "
                          + _quoted(_notes(proc))).rstrip(),
                    fhir_refs=[ref],
                    fields=dict(display=display, status=proc["status"], date=perf_raw or "recorded"),
                ))

        for med in grouped["MedicationRequest"]:
            if med.get("intent") == "proposal" or med.get("status") == "draft":
                continue
            ref = f"MedicationRequest/{med['id']}"
            display = _concept_text(med.get("medicationCodeableConcept"))
            if not display:
                continue
            authored = str(med.get("authoredOn") or "")[:10] or "recorded"
            status = med.get("status", "unknown")
            slots = dict(display=display, status=status, date=authored)
            add(f"med-{med['id']}", "medication_order_status", [ref], **slots)
            reason_text = _concept_text(med.get("statusReason"))
            if status in {"stopped", "on-hold"} and reason_text:
                reason = _quoted(reason_text)
                end = _iso_date(
                    (((med.get("dosageInstruction") or [{}])[0].get("timing") or {}).get("repeat") or {})
                    .get("boundsPeriod", {})
                    .get("end")
                )
                when = end.isoformat() if end else authored
                if end is None and status == "on-hold":
                    dates = re.findall(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", reason_text + " " + _notes(med))
                    when = next((dt for dt in dates if _iso_date(dt)), "current encounter")
                add(f"med-reason-{med['id']}", "quoted_field.status_reason", [ref],
                    display=display, status=status, date=when, status_reason=reason, statusReason=reason)

        for allergy in grouped["AllergyIntolerance"]:
            ver_codes = [
                c.get("code") for c in (allergy.get("verificationStatus") or {}).get("coding", [])
                if isinstance(c, dict)
            ]
            if ver_codes and "confirmed" not in ver_codes:
                continue
            ref = f"AllergyIntolerance/{allergy['id']}"
            display = _concept_text(allergy.get("code"))
            if not display:
                continue
            clin_status = (
                next((c.get("code") for c in (allergy.get("clinicalStatus") or {}).get("coding", []) if c.get("code")), None)
                or (allergy.get("clinicalStatus") or {}).get("text")
                or "active"
            )
            reactions = [
                _concept_text(m)
                for r in allergy.get("reaction", [])
                for m in r.get("manifestation", [])
                if _concept_text(m)
            ]
            reaction_text = ", ".join(reactions) or "documented reaction"
            severity = ((allergy.get("reaction") or [{}])[0]).get("severity", "")
            rec_date = str(allergy.get("recordedDate") or allergy.get("onsetDateTime") or "")[:10] or "date unavailable"
            slots = dict(display=display, clinical_status=clin_status, reaction=reaction_text, date=rec_date)
            add(f"allergy-{allergy['id']}", "allergy_recorded", [ref], **slots,
                substance=allergy.get("code", {}), severity=severity)

        seen_orders = set()
        for sr in active_orders:
            ref = f"ServiceRequest/{sr['id']}"
            display = _concept_text(sr.get("code"))
            if not display:
                continue
            sr_date = str(sr.get("authoredOn") or "")[:10] or "recorded"
            reason = _quoted(_concept_text((sr.get("reasonCode") or [{}])[0]))
            order_sig = (display, sr_date, reason)
            if order_sig in seen_orders:
                continue
            seen_orders.add(order_sig)
            if reason:
                slots = dict(display=display, reason=reason, date=sr_date)
                add(f"order-{sr['id']}", "quoted_field.order_reason", [ref], **slots)
            else:
                claims.append(dict(
                    claim_id=f"order-{sr['id']}",
                    template="service_request",
                    label="Record match",
                    status="verified",
                    text=f"Imaging order: {display} (status {sr.get('status', 'completed')}).",
                    fhir_refs=[ref],
                    fields=dict(display=display, status=sr.get("status", "completed"), date=sr_date),
                ))

        for cond in grouped["Condition"]:
            ref = f"Condition/{cond['id']}"
            display = _concept_text(cond.get("code"))
            if not display:
                continue
            clin_status = (
                next((c.get("code") for c in (cond.get("clinicalStatus") or {}).get("coding", []) if c.get("code")), None)
                or (cond.get("clinicalStatus") or {}).get("text")
                or "not recorded"
            )
            onset = str(cond.get("onsetDateTime") or cond.get("recordedDate") or "")[:10]
            notes = _quoted(_notes(cond))
            suffix = f", onset {onset}" if onset else ""
            note_part = f" {notes}" if notes else ""
            claims.append(dict(
                claim_id=f"cond-{cond['id']}",
                template="condition_recorded",
                label="Record match",
                status="verified",
                text=f"Condition: {display} (status {clin_status}{suffix}).{note_part}",
                fhir_refs=[ref],
                fields=dict(display=display, clinical_status=clin_status, date=onset),
            ))

        for study in grouped["ImagingStudy"]:
            desc = str(study.get("description") or "Imaging study").strip()
            started = str(study.get("started") or "")[:10]
            notes = _quoted(_notes(study))
            date_part = f" on {started}" if started else ""
            note_part = f" ({notes})" if notes else ""
            claims.append(dict(
                claim_id=f"study-{study['id']}",
                template="imaging_study_recorded",
                label="Record match",
                status="verified",
                text=f"Study on record: {desc}{date_part}{note_part}.",
                fhir_refs=[f"ImagingStudy/{study['id']}"],
                fields=dict(display=desc, date=started, accessions=study_accessions(study)),
            ))
