"""Registration and synthetic end-to-end checks for the integration owner."""
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from urllib.parse import parse_qs, urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx

from integrations.wintehr.services import LOOKUP_UNAVAILABLE, SERVICES

GATEWAY = "http://host.docker.internal:8170"
PATIENT = "syn-patient-casea"
CASE_A_EGFR = re.compile(r"^(?i:eGFR|estimated glomerular filtration rate): 54(?:\.0+)? mL/min/1\.73m2(?:\s|$)")


class VerificationError(ValueError):
    """A staging observation did not match the integration contract."""


def _require(condition, message):
    if not condition:
        raise VerificationError(message)


def registry_id(service):
    return str(uuid5(NAMESPACE_URL, f"{GATEWAY}/cds-services/{service['id']}"))


def _literal(text):
    return "'" + text.replace("'", "''") + "'"


# SQL literals come from local service definitions, never CLI input.
PARENT_IDS = tuple(registry_id(s) for s in SERVICES)
_PARENTS = ", ".join(map(_literal, PARENT_IDS))
_HOOK_IDS = ", ".join(_literal(s["id"]) for s in SERVICES)
RESET_SQL = f"""UPDATE external_services.services SET auto_disabled=FALSE, auto_disabled_at=NULL,
       consecutive_failures=0, status='active'
WHERE id IN ({_PARENTS}) AND service_type = 'cds_hooks' RETURNING id;"""
VERIFY_SQL = f"""SELECT s.id::text, s.base_url, h.hook_type, h.hook_service_id,
       s.auto_disabled, s.auto_disabled_at, s.consecutive_failures, s.status
FROM external_services.services s LEFT JOIN external_services.cds_hooks h ON s.id=h.service_id
WHERE s.service_type='cds_hooks' AND (
    s.id IN ({_PARENTS}) OR s.name ILIKE '%hilum%' OR s.base_url LIKE '%:8170%'
    OR EXISTS (SELECT 1 FROM external_services.cds_hooks candidate
               WHERE candidate.service_id=s.id AND candidate.hook_service_id IN ({_HOOK_IDS})))
ORDER BY h.hook_service_id;"""


def registration_sql():
    statements = []
    for service in SERVICES:
        uid, name, hook, title, description, prefetch = map(_literal, (
            registry_id(service), service["id"], service["hook"], service["title"],
            service["description"], json.dumps(service["prefetch"])))
        statements.append(f"""INSERT INTO external_services.services
    (id,name,service_type,base_url,discovery_endpoint,fhir_resource_type,fhir_resource_id,status)
VALUES ({uid},{name},'cds_hooks','{GATEWAY}','{GATEWAY}/cds-services','PlanDefinition',{name},'active')
ON CONFLICT (id) DO UPDATE SET name=excluded.name, base_url=excluded.base_url,
    discovery_endpoint=excluded.discovery_endpoint, fhir_resource_type=excluded.fhir_resource_type,
    fhir_resource_id=excluded.fhir_resource_id;
INSERT INTO external_services.cds_hooks
    (service_id,hook_type,hook_service_id,title,description,prefetch_template)
VALUES ({uid},{hook},{name},{title},{description},{prefetch}::jsonb)
ON CONFLICT (service_id,hook_service_id) DO UPDATE SET hook_type=excluded.hook_type,
    title=excluded.title,description=excluded.description,prefetch_template=excluded.prefetch_template;""")
    return "\n".join(statements)


def check_reset(rows):
    _require(len(rows) == 2 and {str(uid) for (uid,) in rows} == set(PARENT_IDS),
             "Reset did not return exactly the two canonical CDS parent IDs")


def check_registration(rows):
    expected = {(registry_id(s), GATEWAY, s["hook"], s["id"], False, None, 0, "active") for s in SERVICES}
    _require(len(rows) == 2 and set(rows) == expected,
             "Expected two distinct, correctly routed services with all four reset columns restored")
    return [{"registry_id": uid, "base_url": base, "hook": hook, "service_id": sid, "auto_disabled": disabled,
             "auto_disabled_at": stamp, "consecutive_failures": failures, "status": status, "source": "registry_readback"}
            for uid, base, hook, sid, disabled, stamp, failures, status in rows]


async def publish_plans(http, fhir):
    prefix = "http://wintehr.local/fhir/StructureDefinition/"
    receipts = []
    for service in SERVICES:
        sid = service["id"]
        extensions = (("service-origin", "external"), ("external-service-id", registry_id(service)),
                      ("hook-service-id", sid), ("hook-type", service["hook"]),
                      ("prefetch-template", json.dumps(service["prefetch"])))
        plan = {"resourceType": "PlanDefinition", "id": sid, "url": f"{GATEWAY}/{sid}",
                "status": "active", "title": service["title"], "description": service["description"],
                "type": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/plan-definition-type",
                                     "code": "eca-rule"}]},
                "action": [{"trigger": [{"type": "named-event", "name": service["hook"]}]}],
                "extension": [{"url": prefix + key, "valueString": value} for key, value in extensions]}
        url = f"{fhir.rstrip('/')}/PlanDefinition/{sid}"
        result = await http.put(url, json=plan)
        _require(result.status_code in (200, 201), f"{sid} PlanDefinition PUT: HTTP {result.status_code}")
        result = await http.get(url)
        _require(result.status_code == 200, f"{sid} PlanDefinition GET: HTTP {result.status_code}")
        try:
            stored = result.json()
        except ValueError as exc:
            raise VerificationError(f"{sid} PlanDefinition GET: invalid JSON") from exc
        _require(isinstance(stored, dict) and all(stored.get(k) == plan[k] for k in ("resourceType", "id", "status")),
                 f"{sid} PlanDefinition identity or status mismatch")
        actions = stored.get("action")
        _require(isinstance(actions, list) and len(actions) == 1 and isinstance(actions[0], dict),
                 f"{sid} PlanDefinition action mismatch")
        triggers = actions[0].get("trigger")
        _require(isinstance(triggers, list) and len(triggers) == 1 and isinstance(triggers[0], dict)
                 and triggers[0].get("type") == "named-event" and triggers[0].get("name") == service["hook"],
                 f"{sid} PlanDefinition trigger mismatch")
        observed = stored.get("extension")
        _require(isinstance(observed, list), f"{sid} PlanDefinition missing extensions")
        for key, value in extensions:
            values = [e.get("valueString") for e in observed if isinstance(e, dict) and e.get("url") == prefix + key]
            _require(values == [value], f"{sid} PlanDefinition {key} mismatch")
        receipts.append({"service_id": sid, "registry_id": registry_id(service), "hook": service["hook"],
                         "resource": f"PlanDefinition/{sid}", "source": "hapi_plan_readback"})
    return receipts


def synthetic_order():
    return {"resourceType": "ServiceRequest", "id": "syn-hilum-w2-probe",
            "identifier": [{"system": "urn:hilum:synthetic:verification", "value": str(uuid4())}],
            "status": "draft", "intent": "proposal", "subject": {"reference": f"Patient/{PATIENT}"},
            "code": {"coding": [{"system": "http://loinc.org", "code": "79077-4",
                                 "display": "CTA Pulmonary Arteries"}]}}


def _url(value):
    if not isinstance(value, str):
        return False
    parts = urlsplit(value)
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def check_cards(data):
    _require(isinstance(data, dict) and isinstance(data.get("cards"), list), "Missing cards array")
    maximum = 0
    for card in data["cards"]:
        _require(isinstance(card, dict), "Invalid Card object")
        try:
            UUID(str(card.get("uuid")))
        except ValueError as exc:
            raise VerificationError("Invalid card UUID") from exc
        summary = card.get("summary")
        _require(isinstance(summary, str) and summary.strip() and len(summary) <= 140,
                 "Card.summary must be 1-140 characters")
        maximum = max(maximum, len(summary))
        _require(card.get("indicator") in ("info", "warning", "critical"), "Invalid indicator")
        source = card.get("source")
        _require(isinstance(source, dict) and source.get("label") == "Hilum Clinical Relay"
                 and _url(source.get("url")), "Invalid card source")
        _require(isinstance(card.get("detail"), str) and card["detail"].strip(), "Missing card detail")
        links = card.get("links")
        _require(isinstance(links, list) and links and all(
            isinstance(link, dict) and link.get("type") == "absolute" and link.get("label")
            and _url(link.get("url")) for link in links), "Invalid card links")
    return {"card_count": len(data["cards"]), "max_summary_chars": maximum}


async def verify(http: httpx.AsyncClient, fhir: str, cds: str, *, expected_thread_id: str | UUID | None = None):
    """Collect per-step observations without recording chart text, codes or bearer tokens."""
    fhir, cds = fhir.rstrip("/"), cds.rstrip("/")
    order = synthetic_order()
    report = {"timestamp": datetime.now(timezone.utc).isoformat(), "contract_version": "1.1.0",
              "upstream_dispatch": "not_verified", "checks": []}

    async def probe(label, method, url, status, validate=None, *, source="hapi", payload=None, hook=None):
        record = {"check": label, "source": source, "ok": False}
        if hook:
            record.update(upstream_dispatch=report["upstream_dispatch"], prefetch="not_supplied_cache_permitted")
        report["checks"].append(record)
        start = perf_counter()
        try:
            result = await http.request(method, url, json=payload)
            elapsed = (perf_counter() - start) * 1000
            record.update(http_status=result.status_code, latency_ms=round(elapsed, 2))
            _require(result.status_code in status, f"Unexpected HTTP {result.status_code}")
            if hook:
                invocation(result, record, hook)
                _require(elapsed < 2000, "CDS hook exceeded latency budget")
            elif validate:
                validate(result, record)
            record["ok"] = True
        except VerificationError as exc:
            record["error"] = str(exc)
        except (httpx.HTTPError, ValueError) as exc:
            record["error"] = type(exc).__name__

    def metadata(response, record):
        data = response.json()
        _require(isinstance(data, dict) and data.get("resourceType") == "CapabilityStatement",
                 "Missing CapabilityStatement")
        record["fhir_version"] = data.get("fhirVersion")
        _require(record["fhir_version"] == "4.0.1", "Expected a FHIR R4 4.0.1 CapabilityStatement")

    def readback(response, record):
        data = response.json()
        _require(isinstance(data, dict) and all(data.get(k) == v for k, v in order.items()),
                 "ServiceRequest content or run identifier mismatch")
        record["resource"] = f"ServiceRequest/{order['id']}"

    def discovery(response, record):
        body = response.json()
        services = body.get("services") if isinstance(body, dict) else None
        _require(isinstance(services, list), "Invalid discovery")
        for expected in SERVICES:
            matches = [s for s in services if isinstance(s, dict) and s.get("id") == expected["id"]]
            _require(len(matches) == 1 and matches[0].get("hook") == expected["hook"]
                     and matches[0].get("prefetch") == expected["prefetch"], "Missing or misrouted service")
        record["services"] = [s["id"] for s in SERVICES]

    def invocation(response, record, hook):
        body = response.json()
        record.update(check_cards(body))
        cards = body["cards"]
        _require(cards, "No cards returned for the seeded case A chart")
        record["lookup_available"] = not any(
            c["indicator"] == "warning" and c["summary"] == LOOKUP_UNAVAILABLE for c in cards)
        if hook == "order-sign":
            record["contrast_allergy"] = any(
                c["indicator"] == "warning" and c["detail"].lower().startswith("allergy record: iodinated contrast")
                for c in cards)
            record["quantitative_egfr"] = any(c["indicator"] == "info" and CASE_A_EGFR.match(c["detail"]) for c in cards)
        if expected_thread_id is not None:
            record["expected_thread_card"] = any(
                link["label"] == "Review case" and
                parse_qs(urlsplit(link["url"]).query, keep_blank_values=True).get("thread_id") == [str(expected_thread_id)]
                for c in cards if c["indicator"] == "critical" for link in c["links"])
        _require(record["lookup_available"], LOOKUP_UNAVAILABLE)
        if expected_thread_id is not None:
            _require(record["expected_thread_card"], "Expected Cat 1 review link not found")
        if hook == "order-sign":
            _require(record["contrast_allergy"] and record["quantitative_egfr"],
                     "Case A CTA order requires both contrast-allergy and quantitative eGFR cards")

    await probe("HAPI capability", "GET", f"{fhir}/metadata", (200,), metadata)
    path = f"{fhir}/ServiceRequest/{order['id']}"
    await probe("Synthetic draft write", "PUT", path, (200, 201), payload=order)
    await probe("Synthetic draft readback", "GET", path, (200,), readback)
    await probe("CDS discovery", "GET", f"{cds}/cds-services", (200,), discovery, source="direct_gateway")
    for s in SERVICES:
        context = {"patientId": PATIENT, "userId": "Practitioner/syn-prac-rostova"}
        if s["hook"] == "order-sign":
            context["draftOrders"] = {"resourceType": "Bundle", "type": "collection", "entry": [{"resource": order}]}
        await probe(s["id"], "POST", f"{cds}/cds-services/{s['id']}", (200,), source="direct_gateway", hook=s["hook"],
                    payload={"hook": s["hook"], "hookInstance": str(uuid4()), "fhirServer": fhir, "context": context})
    report["ok"] = all(check["ok"] for check in report["checks"])
    return report


def write_evidence(report, path: Path):
    if path.suffix == ".json":
        text = json.dumps(report, indent=2)
    elif path.suffix == ".md":
        lines = ["# WintEHR verification", "", f"UTC: {report['timestamp']}", "",
                 f"Direct checks: {'PASS' if report['ok'] else 'FAIL'}. "
                 f"Upstream EHR dispatch: **{report['upstream_dispatch'].replace('_', ' ').upper()}** for both hooks.",
                 "", "| Check | Source | Result | HTTP | ms | Cards | Longest summary | Error |",
                 "|---|---|---|---|---:|---:|---:|---|"]
        for check in report["checks"]:
            cells = (check["check"], check["source"].replace("_", " "), "PASS" if check["ok"] else "FAIL",
                     check.get("http_status", ""), check.get("latency_ms", ""), check.get("card_count", ""),
                     check.get("max_summary_chars", ""), check.get("error", ""))
            lines.append("| " + " | ".join(map(str, cells)) + " |")
        lines += ["", "Direct gateway POSTs: no prefetch supplied; cache permitted. Times measure request to response.",
                  "", "| Hook | Receipt lookup | Nominated Cat 1 link | Contrast allergy | Quantitative eGFR |",
                  "|---|---|---|---|---|"]
        for check in report["checks"]:
            if "upstream_dispatch" in check:
                lookup = {True: "no outage reported", False: LOOKUP_UNAVAILABLE}.get(
                    check.get("lookup_available"), "not checked")
                cells = (check["check"], lookup, check.get("expected_thread_card", ""), check.get("contrast_allergy", ""),
                         check.get("quantitative_egfr", ""))
                lines.append("| " + " | ".join(map(str, cells)) + " |")
        text = "\n".join(lines)
    else:
        raise ValueError("Evidence filename must end in .json or .md")
    path.write_text(text + "\n", encoding="utf-8")
