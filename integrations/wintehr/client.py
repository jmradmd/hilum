"""Registration and synthetic end-to-end checks for the integration owner."""
import json
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx

from integrations.wintehr.services import SERVICES

GATEWAY = "http://host.docker.internal:8170"
PATIENT = "syn-patient-casea"
RESET_SQL = ("UPDATE external_services.services SET auto_disabled=FALSE, auto_disabled_at=NULL, "
             "consecutive_failures=0, status='active' WHERE name ILIKE '%hilum%' OR base_url LIKE '%:8170%';")
VERIFY_SQL = """SELECT s.id::text, s.base_url, h.hook_type, h.hook_service_id,
       s.auto_disabled, s.auto_disabled_at, s.consecutive_failures, s.status
FROM external_services.services s LEFT JOIN external_services.cds_hooks h ON s.id=h.service_id
WHERE s.service_type='cds_hooks' AND (s.name ILIKE '%hilum%' OR s.base_url LIKE '%:8170%')
ORDER BY h.hook_service_id;"""


class VerificationError(ValueError):
    """A staging observation did not match the integration contract."""


def _require(condition, message):
    if not condition:
        raise VerificationError(message)


def registry_id(service):
    return str(uuid5(NAMESPACE_URL, f"{GATEWAY}/cds-services/{service['id']}"))


def registration_sql():
    # All literals below come from the frozen local service definitions, never CLI input.
    def literal(text):
        return "'" + text.replace("'", "''") + "'"

    statements = []
    for service in SERVICES:
        uid, name, hook, title, description, prefetch = map(literal, (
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


def check_registration(rows):
    expected = {(registry_id(s), GATEWAY, s["hook"], s["id"], False, None, 0, "active") for s in SERVICES}
    _require(len(rows) == 2 and set(rows) == expected,
             "Expected two distinct, correctly routed services with all four reset columns restored")
    return [{"registry_id": uid, "base_url": base, "hook": hook, "service_id": sid, "auto_disabled": disabled,
             "auto_disabled_at": stamp, "consecutive_failures": failures, "status": status}
            for uid, base, hook, sid, disabled, stamp, failures, status in rows]


async def publish_plans(http, fhir):
    prefix = "http://wintehr.local/fhir/StructureDefinition/"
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
        result = await http.put(f"{fhir.rstrip('/')}/PlanDefinition/{sid}", json=plan)
        _require(result.status_code in (200, 201), f"{sid} PlanDefinition PUT: HTTP {result.status_code}")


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


async def verify(http: httpx.AsyncClient, fhir: str, cds: str):
    """Collect per-step observations without recording chart text, codes or bearer tokens."""
    fhir, cds = fhir.rstrip("/"), cds.rstrip("/")
    order = synthetic_order()
    report = {"timestamp": datetime.now(timezone.utc).isoformat(), "contract_version": "1.1.0", "checks": []}

    async def probe(label, method, url, status, validate, *, payload=None, timed=False):
        record = {"check": label, "ok": False}
        report["checks"].append(record)
        start = perf_counter()
        try:
            result = await http.request(method, url, json=payload)
            elapsed = (perf_counter() - start) * 1000
            record.update(http_status=result.status_code, latency_ms=round(elapsed, 2))
            _require(result.status_code in status, f"Unexpected HTTP {result.status_code}")
            _require(not timed or elapsed < 2000, "CDS hook exceeded latency budget")
            record.update(validate(result))
            record["ok"] = True
        except VerificationError as exc:
            record["error"] = str(exc)
        except (httpx.HTTPError, ValueError) as exc:
            record["error"] = type(exc).__name__

    def metadata(response):
        data = response.json()
        _require(isinstance(data, dict) and data.get("resourceType") == "CapabilityStatement",
                 "Missing CapabilityStatement")
        return {"fhir_version": data.get("fhirVersion")}

    def readback(response):
        data = response.json()
        _require(isinstance(data, dict) and all(data.get(k) == v for k, v in order.items()),
                 "ServiceRequest content or run identifier mismatch")
        return {"resource": f"ServiceRequest/{order['id']}"}

    def discovery(response):
        body = response.json()
        services = body.get("services") if isinstance(body, dict) else None
        _require(isinstance(services, list), "Invalid discovery")
        for expected in SERVICES:
            matches = [s for s in services if isinstance(s, dict) and s.get("id") == expected["id"]]
            _require(len(matches) == 1 and matches[0].get("hook") == expected["hook"]
                     and matches[0].get("prefetch") == expected["prefetch"], "Missing or misrouted service")
        return {"services": [s["id"] for s in SERVICES]}

    def invocation(response, hook):
        body = response.json()
        counts = check_cards(body)
        _require(counts["card_count"] > 0, "No cards returned for the seeded case A chart")
        if hook == "order-sign":
            _require(any("iodinated contrast" in card["detail"].lower() for card in body["cards"]),
                     "Case A CTA order did not surface the documented contrast allergy")
        return counts

    await probe("HAPI capability", "GET", f"{fhir}/metadata", (200,), metadata)
    path = f"{fhir}/ServiceRequest/{order['id']}"
    await probe("Synthetic draft write", "PUT", path, (200, 201), lambda response: {}, payload=order)
    await probe("Synthetic draft readback", "GET", path, (200,), readback)
    await probe("CDS discovery", "GET", f"{cds}/cds-services", (200,), discovery)
    for s in SERVICES:
        context = {"patientId": PATIENT, "userId": "Practitioner/syn-prac-rostova"}
        if s["hook"] == "order-sign":
            context["draftOrders"] = {"resourceType": "Bundle", "type": "collection", "entry": [{"resource": order}]}
        await probe(s["id"], "POST", f"{cds}/cds-services/{s['id']}", (200,),
                    lambda response, hook=s["hook"]: invocation(response, hook), timed=True,
                    payload={"hook": s["hook"], "hookInstance": str(uuid4()), "fhirServer": fhir, "context": context})
    report["ok"] = all(check["ok"] for check in report["checks"])
    return report


def write_evidence(report, path: Path):
    if path.suffix == ".json":
        text = json.dumps(report, indent=2)
    elif path.suffix == ".md":
        lines = ["# WintEHR verification", "", f"UTC: {report['timestamp']}", "",
                 "| Check | Result | HTTP | ms | Cards | Longest summary | Error |",
                 "|---|---|---|---:|---:|---:|---|"]
        for check in report["checks"]:
            cells = (check["check"], "PASS" if check["ok"] else "FAIL", check.get("http_status", ""),
                     check.get("latency_ms", ""), check.get("card_count", ""),
                     check.get("max_summary_chars", ""), check.get("error", ""))
            lines.append("| " + " | ".join(map(str, cells)) + " |")
        text = "\n".join(lines)
    else:
        raise ValueError("Evidence filename must end in .json or .md")
    path.write_text(text + "\n", encoding="utf-8")
