"""CDS Hooks 2.0 read-only decision support and SMART launch routes."""
import asyncio
import html
import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlencode
from uuid import uuid4

import psycopg
from fastapi import APIRouter, HTTPException
from psycopg.rows import dict_row

from integrations.wintehr.services import LOOKUP_UNAVAILABLE, SERVICES
from integrations.wintehr.smart import PATIENT_ID, router as smart_router

router = APIRouter()
router.include_router(smart_router)
LOG = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
COPY = json.JSONDecoder().raw_decode((ROOT / "apps/shared/clinical-strings.ts").read_text()
                                    .split("export const CLINICAL_STRINGS = ", 1)[1])[0]["record_match_templates"]
RX = json.loads((ROOT / "hilum/protocol/v1/rxnorm-anticoagulants.json").read_text())
ANTICOAG_CODES = ({m["rxcui"] for m in RX["members"]} | RX["scd_sbd_to_ingredient_map"].keys()
                  | RX["related_concept_to_ingredient_map"].keys())
ANTICOAG_NAMES = {m["name"] for m in RX["members"]}
CONTRAST_LOINC = frozenset({"79077-4", "24556-3", "24557-1", "36950-4"})
NONCONTRAST_LOINC = frozenset({"30668-8", "36953-8", "58740-2"})
THREAD_SQL = """
    SELECT t.thread_id, t.accession, g.category, m.envelope_json #>> '{body,summary}' AS summary,
           m.envelope_json #>> '{body,study_instance_uid}' AS study_uid
    FROM threads t
    LEFT JOIN open_gates g ON g.thread_id=t.thread_id AND g.status='OPEN'
         AND g.category IN (1,2) AND g.gate_type IN ('finding_ack','safety_net_ack','symptom_ack')
    LEFT JOIN thread_messages m ON m.thread_id=t.thread_id AND m.message_id::text=g.target_id
         AND m.type='finding' AND m.visibility_roles IS NULL
    WHERE t.patient_ref IN (%s,%s) AND t.state <> 'CLOSED'
    ORDER BY g.category NULLS LAST, t.updated_at DESC, g.created_at LIMIT 32
"""


def _obj(value):
    return value if isinstance(value, dict) else {}


def _items(value):
    return value if isinstance(value, list) else []


def _str(value):
    return value.strip() if isinstance(value, str) else ""


def _resources(value):
    value = _obj(value)
    if value.get("resourceType") == "Bundle":
        return [_obj(_obj(e).get("resource")) for e in _items(value.get("entry"))]
    return [value] if isinstance(value.get("resourceType"), str) else []


def _seed():
    charts = {}
    for path in sorted((ROOT / "data/seed").glob("case-*-fhir.json")):
        resources = _resources(json.loads(path.read_text()))
        patient, = (r["id"] for r in resources if r.get("resourceType") == "Patient")
        charts[patient] = resources
    return charts


CHARTS = _seed()


def _matches(subject, patient):
    reference = _obj(subject).get("reference")
    relative = f"Patient/{patient}"
    base = os.getenv("WINTEHR_FHIR_BASE", "http://localhost:8888/fhir").rstrip("/")
    return reference == relative or (base.startswith(("https://", "http://")) and reference == f"{base}/{relative}")


def _chart(prefetch, patient, key, kind):
    resources = [r for name, value in prefetch.items() if name != "draftOrders"
                 for r in _resources(value) if r.get("resourceType") == kind]
    if not resources and key not in prefetch:
        resources = [r for r in CHARTS.get(patient, ()) if r["resourceType"] == kind]
    field = "patient" if kind == "AllergyIntolerance" else "subject"
    return [r for r in resources if _matches(r.get(field), patient)]


def _card(summary, indicator, detail, thread=None, study=None):
    clinic = os.getenv("CLINICIAN_URL", "http://localhost:3100").rstrip("/")
    viewer = os.getenv("OPENPACS_VIEWER_URL", "http://localhost:3000").rstrip("/")
    url = clinic + ("/?" + urlencode({"thread_id": thread}) if thread else "/")
    image = viewer + ("/openpacs?" + urlencode({"StudyInstanceUIDs": study}) if study else "/")
    summary = " ".join(summary.split())
    return {"uuid": str(uuid4()), "summary": summary if len(summary) <= 140 else summary[:137].rstrip() + "...",
            "indicator": indicator, "detail": detail, "source": {"label": "Hilum Clinical Relay", "url": clinic},
            "links": [{"type": "absolute", "label": "Review case", "url": url},
                      {"type": "absolute", "label": "Open imaging", "url": image}]}


async def _threads(patient):
    dsn = os.getenv("HILUM_DB_URL")
    if not dsn:
        return [], False
    try:
        async with asyncio.timeout(1.0):
            async with await psycopg.AsyncConnection.connect(
                dsn, autocommit=True, row_factory=dict_row, options="-c statement_timeout=650"
            ) as conn:
                cursor = await conn.execute(THREAD_SQL, (patient, f"Patient/{patient}"))
                return await cursor.fetchall(), True
    except (TimeoutError, psycopg.Error, OSError) as exc:
        LOG.warning("CDS thread lookup unavailable: %s", type(exc).__name__)
        return [], False


def _concept(obj, system=None):
    concept = _obj(obj)
    coding = [_obj(c) for c in _items(concept.get("coding"))]
    return (_str(concept.get("text")) or next((_str(c.get("display")) for c in coding if c.get("display")), ""),
            {_str(c.get("code")) for c in coding if system is None or c.get("system") == system})


def _anticoag(text, codes):
    if codes:
        return bool(ANTICOAG_CODES.intersection(codes))
    return any(re.search(r"\b" + re.escape(name) + r"\b", text.lower()) for name in ANTICOAG_NAMES)


def _drafts(context, prefetch, patient):
    return [r for r in _resources(context.get("draftOrders", prefetch.get("draftOrders")))
            if r.get("resourceType") in ("ServiceRequest", "MedicationRequest")
            and _matches(r.get("subject"), patient) and r.get("status", "draft") == "draft"]


def _record(key, indicator="warning", **slots):
    summary = COPY[key].format(**slots)
    # Card.detail is Markdown, whereas FHIR display values are plain text.
    detail = re.sub(r"([\\`*_[\]()|#!])", r"\\\1", html.escape(" ".join(summary.split())))
    return _card(summary, indicator, detail)


def _order_cards(orders, prefetch, patient):
    contrast = anticoag = False
    for r in orders:
        concept = r.get("medicationCodeableConcept", r.get("code"))
        text, codes = _concept(concept, "http://loinc.org")
        text = text.lower()
        if codes & CONTRAST_LOINC:
            contrast = True
        elif not (codes & NONCONTRAST_LOINC):
            uses_contrast = bool(re.search(r"\b(cta|ctpa|contrast)\b", text))
            excludes_contrast = bool(
                re.search(
                    r"\b(?:(?:without|no)\s+(?:(?:iv|intravenous)\s+)?|non[- ]?(?:(?:iv|intravenous)\s+)?)contrast\b",
                    text,
                )
            )
            if re.search(r"\b(with and without|without and with)\b", text):
                excludes_contrast = False
            contrast |= uses_contrast and not excludes_contrast
        anticoag |= (_anticoag(text, _concept(concept, RX["system"])[1]) or "anticoagulation" in text
                     or "79077-4" in codes or "ctpa" in text)
    cards = []
    if contrast:
        for r in _chart(prefetch, patient, "allergies", "AllergyIntolerance"):
            display, codes = _concept(r.get("code"), "http://snomed.info/sct")
            status, clinical = _concept(r.get("clinicalStatus"))
            verification, verified = _concept(r.get("verificationStatus"))
            if ({"inactive", "resolved"} & (clinical | {status.lower()})
                    or {"refuted", "entered-in-error"} & (verified | {verification.lower()})):
                continue
            if "contrast" in display.lower() or "426722004" in codes:
                reaction = ", ".join(_concept(m)[0] for rx in _items(r.get("reaction"))
                                     for m in _items(_obj(rx).get("manifestation")) if _concept(m)[0])
                cards.append(_record("allergy_recorded", display=display or "Iodinated contrast",
                                     clinical_status=status or next(iter(sorted(clinical)), "not recorded"),
                                     reaction=reaction or "not recorded", date=_str(r.get("recordedDate")) or "date unknown"))
        for r in _chart(prefetch, patient, "observations", "Observation"):
            text, codes = _concept(r.get("code"), "http://loinc.org")
            q = _obj(r.get("valueQuantity"))
            if (r.get("status") in ("final", "amended", "corrected")
                    and ("egfr" in text.lower() or "glomerular filtration" in text.lower()
                         or codes.intersection({"98979-8", "33914-3", "62238-1"}))
                    and type(q.get("value")) in (float, int)):
                cards.append(_record("observation_quantity", indicator="info", display=text or "eGFR",
                                     value=f"{_str(q.get('comparator'))}{q['value']}", unit=_str(q.get("unit")),
                                     date=_str(r.get("effectiveDateTime")) or "date not recorded", status=r["status"]))
    if anticoag:
        for r in _chart(prefetch, patient, "medications", "MedicationRequest"):
            text, codes = _concept(r.get("medicationCodeableConcept"), RX["system"])
            if _anticoag(text, codes) and r.get("status") in ("stopped", "on-hold", "active"):
                cards.append(_record("medication_order_status", display=text or "Anticoagulant",
                                     status=r["status"], date=_str(r.get("authoredOn")) or "not recorded"))
    return cards


async def _invoke(body, expected_hook):
    if "hook" in body and body["hook"] != expected_hook:
        raise HTTPException(400, "Hook does not match the requested service")
    order_sign = expected_hook == "order-sign"
    context, prefetch = _obj(body.get("context")), _obj(body.get("prefetch"))
    patient = _str(context.get("patientId")).removeprefix("Patient/")
    if not PATIENT_ID.fullmatch(patient) or patient in (".", ".."):
        return {"cards": []}
    orders = _drafts(context, prefetch, patient) if order_sign else []
    if order_sign and not orders:
        return {"cards": []}
    rows, available = await _threads(patient)
    cards = []
    for row in rows:
        category = row["category"]
        if order_sign and category != 1:
            continue
        if category:
            summary = f"Category {category}: " + (row["summary"] or "Clinician receipt outstanding")
            detail = "A clinician receipt is outstanding. Opening this card does not acknowledge the finding."
        else:
            summary, detail = f"Active case: {row['accession']}", "Review the current case in the clinician workspace."
        cards.append(_card(summary, {1: "critical", 2: "warning"}.get(category, "info"),
                           detail, row["thread_id"], row["study_uid"]))
    if order_sign:
        cards.extend(_order_cards(orders, prefetch, patient))
    elif not rows:
        studies = _chart(prefetch, patient, "studies", "ImagingStudy")
        if studies:
            cards.append(_card("Imaging available for review", "info",
                               f"{len(studies)} imaging studies in the supplied or cached chart."))
    if not available:
        cards.append(_card(LOOKUP_UNAVAILABLE, "warning",
                           "Outstanding clinician receipts could not be checked. Review the current chart."))
    return {"cards": cards}


@router.get("/cds-services")
async def discovery():
    return {"services": SERVICES}


@router.post("/cds-services/hilum-patient-view")
async def patient_view(body: dict):
    return await _invoke(body, "patient-view")


@router.post("/cds-services/hilum-order-sign")
async def order_sign(body: dict):
    return await _invoke(body, "order-sign")
