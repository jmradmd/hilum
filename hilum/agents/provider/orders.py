"""Version-bound draft creation and recoverable HAPI conditional creation."""
import re
from urllib.parse import urlencode, urlsplit

import httpx

from hilum.llm.evidence import require, verify_resource
from hilum.llm.jcs import sha256_jcs
from .chart import ALLERGY, coded, patient_first_name
from .settings import COPY, ER, ORDERSETS, SCENARIOS, SENDER, ProviderError, forbidden

REF = re.compile(r"ServiceRequest/([A-Za-z0-9.-]{1,64})/_history/([A-Za-z0-9.-]{1,64})")
SYSTEM = "urn:hilum:provider:service-request"


def signing_details(order):
    key = order["order_key"]
    return dict(target_id=key, recommended_order_key=key, order_key_a=key, option_a="Sign Order",
                recommended="option_a", gate_type="order_draft", fhir_draft_ref=order["fhir_draft_ref"],
                subject_hash=sha256_jcs(order))


async def publish_cta_review(turn, cta, backlog, anchor):
    if await turn.service.traces.is_chaos_offline():
        return
    details = signing_details(cta)
    for msg in backlog:
        body = msg["body"]
        if (msg["sender"] == SENDER and body.get("proposal_type") == "provider_sign_recommended_order"
                and isinstance(body.get("details"), dict) and body["details"].get("subject_hash") == details["subject_hash"]):
            return
    first = patient_first_name(await turn.chart.open(), turn.thread["accession"])
    caution = cta["cautions"][0].split(". ", 1)[-1]
    summary = f"{first}: CTA PE draft prepared for ED review. {caution}"
    refs = [turn.chart.patient, ALLERGY, cta["fhir_draft_ref"]]
    body = dict(proposal_type="provider_sign_recommended_order", summary=summary,
                details=dict(details, patient_first_name=first, prompt_kind="provider_sign_recommended_order"),
                context_items=[dict(label="to:ordering_provider", fhir_refs=refs)])
    await turn.publish("proposal", body, refs=refs, tool="prepare_cta_review",
                       result={"draft": cta, "patient_first_name": first}, trigger=anchor)


def changed():
    return ProviderError(409, "SUBJECT_CHANGED", "The approved order version has changed")


def version_ref(resource):
    ref = f"ServiceRequest/{resource['id']}/_history/{resource['meta']['versionId']}"
    require(REF.fullmatch(ref), "Invalid HAPI order identity")
    verify_resource(ref, resource)
    return ref


def fhir_body(body, patient, based_on=None):
    resource = dict(resourceType="ServiceRequest", status="active" if based_on else "draft",
                    intent="order" if based_on else "proposal", priority=body["priority"],
                    code={"text": body["display"], "coding": [{"system": body["system"], "code": body["code"]}]},
                    subject={"reference": patient})
    if body["cautions"]:
        resource["note"] = [{"text": caution} for caution in body["cautions"]]
    if based_on:
        resource["basedOn"] = [{"reference": based_on}]
    return resource


def _based_on_matches(actual, expected):
    if not isinstance(actual, list) or len(actual) != len(expected):
        return False
    for got, want in zip(actual, expected, strict=True):
        if got == want:
            continue
        if isinstance(got, dict) and isinstance(want, dict) and set(got) == set(want) == {"reference"}:
            if got["reference"] == want["reference"].partition("/_history/")[0]:
                continue
        return False
    return True


def check_resource(actual, expected):
    for key, value in expected.items():
        if key == "basedOn":
            require(_based_on_matches(actual.get(key), value), "HAPI order content mismatch")
        else:
            require(actual.get(key) == value, "HAPI order content mismatch")


class Orders:
    def __init__(self, store):
        self.store = store
        self.activations = {}
        self.proposals = {}

    async def create(self, chart, resource, identity):
        identifier = sha256_jcs(identity)
        resource = {**resource, "identifier": [{"system": SYSTEM, "value": identifier}]}
        try:
            response = await chart.http.post(chart.base + "ServiceRequest", json=resource, headers={
                "If-None-Exist": urlencode({"identifier": SYSTEM + "|" + identifier}),
                "Prefer": "return=representation"})
        except (httpx.ConnectError, httpx.ConnectTimeout):
            if not (chart.allow_seed and resource["status"] == "draft"):
                raise
            observed = dict(resource, id="syn-" + identifier[:48], meta={"versionId": "1"})
            self.proposals[version_ref(observed)] = observed
        else:
            response.raise_for_status()
            if response.content:
                observed = response.json()
            else:
                location = response.headers.get("Location") or response.headers.get("Content-Location", "")
                path = urlsplit(location).path
                match = re.search(r"(?:^|/)(ServiceRequest/[^/]+/_history/[^/]+)$", path)
                require(match and REF.fullmatch(match[1]), "Missing versioned HAPI response")
                observed = await chart.read(match[1], authoritative=True)
        check_resource(observed, resource)
        return version_ref(observed)

    async def stage(self, turn, name, only=None, *, evidence_refs=(), reserve_trigger=None):
        thread, chart = turn.thread, turn.chart
        if SCENARIOS.get(thread["accession"]) != (thread["scenario_id"], name):
            raise ProviderError(409, "ORDERSET_MISMATCH", "Orderset does not match this scenario")
        spec = ORDERSETS[name]
        selected = spec["orders"]
        if only is not None:
            choices = {o["order_key"]: o for o in [*selected, *spec.get("protocol_choices", [])]}
            if not only or any(key not in choices for key in only):
                raise ProviderError(422, "UNKNOWN_ORDER_KEY", "Select an order from this orderset")
            selected = [choices[key] for key in dict.fromkeys(only)]
        for ref in evidence_refs:
            await chart.read(ref)
        claims = {row["claim_id"]: row for row in await chart.claims() if row["status"] == "verified"}
        if "a-contrast-allergy" in claims:
            allergy = claims["a-contrast-allergy"]["fields"]
            if not (allergy["clinical_status"] == "active" and allergy["severity"] == "moderate"
                    and coded(allergy["substance"], "http://snomed.info/sct", "426722004")
                    and coded(allergy["manifestation"], "http://snomed.info/sct", "293637006")):
                del claims["a-contrast-allergy"]
        backlog = await turn.messages()
        bound_triggers = {
            m.get("in_reply_to") for m in backlog
            if m["sender"]["role"] == "ordering_provider" and m["sender"]["actor_type"] == "agent"
        } | {
            r.in_reply_to for r in await turn.service.traces.list_for_thread(turn.id)
            if r.role == "ordering_provider" and r.message_id is not None
        }
        if reserve_trigger:
            bound_triggers.add(reserve_trigger)
        anchor = next(
            (m["message_id"] for m in reversed(backlog)
             if m["sender"]["actor_type"] in {"human", "system"} and m["message_id"] not in bound_triggers),
            None,
        ) or next((m["message_id"] for m in reversed(backlog) if m["message_id"] not in bound_triggers), None)
        drafts = []
        for order in selected:
            key = order["order_key"]
            required = order.get("prerequisite_claims", [])
            if any(k not in claims for k in required):
                raise ProviderError(409, "PREREQUISITE_UNVERIFIED", "Order prerequisites could not be verified")
            body = {k: order[k] for k in ("order_key", "resource_type", "display", "status", "intent")}
            # The consult has no standard terminology code in the approved orderset.
            body.update(system=order.get("system", "urn:hilum:orderset:" + name), code=order.get("code", key),
                        priority=order.get("priority", "routine"), cautions=order.get("cautions", []),
                        prerequisite_claims=required)
            resource = fhir_body(body, chart.patient)
            if "interval" in order:
                resource["occurrenceTiming"] = {"code": {"text": order["interval"]}}
            ref = await self.create(chart, resource, [turn.id, key, resource])
            body["fhir_draft_ref"] = ref
            check_resource(await chart.read(ref), resource)
            latest = next((m for m in reversed(backlog) if m["type"] == "order_draft"
                           and m["body"]["order_key"] == key), None)
            if not latest or latest["body"] != body:
                if "a-no-anticoagulant" in required and (await chart.absence())[0] != "absent":
                    raise ProviderError(409, "PREREQUISITE_UNVERIFIED", "Medication search changed")
                evidence = list(dict.fromkeys([*evidence_refs, *(r for k in required for r in claims[k]["fhir_refs"])]))
                published = await turn.publish("order_draft", body, refs=evidence, tool="stage_order",
                                               result={"fhir_draft_ref": ref, "prerequisites": [claims[k] for k in required]},
                                               trigger=anchor)
                anchor = published["message_id"]
            drafts.append(body)
        approval = None
        if only is None and "instruction" in spec:
            item = spec["instruction"]["item_id"]
            slots = dict(nearest_er_name=ER["name"], nearest_er_address=ER["address"])
            summary = COPY["items"][item]["instruction"].format(**slots)
            instruction = dict(item_id=item, rendered_text=summary, slots=slots, locale="en", discloses_result=False)
            approval = dict(target_id=item, gate_type="patient_instruction", summary=summary,
                            subject_hash=sha256_jcs(instruction))
            if not any(m["type"] == "approval_request" and m["body"] == approval for m in backlog):
                published = await turn.publish("approval_request", approval, tool="render_instruction",
                                               result=instruction, trigger=anchor)
                anchor = published["message_id"]
        cta = next((d for d in drafts if d["order_key"] == "cta_pe"), None)
        if cta and any(m["type"] == "safety_net" and m["sender"]["actor_type"] == "system" for m in backlog):
            await publish_cta_review(turn, cta, backlog, anchor)
        return dict(thread_id=turn.id, orderset=name, order_drafts=drafts, instruction_approval_request=approval)

    async def activate(self, turn, approval_id, target, digest, *, before_receipt=None):
        async with self.store.locked(turn.id, "orders") as conn:
            backlog = await turn.messages()
            approval = next((m for m in backlog if m["message_id"] == approval_id), None)
            if approval is None or approval["type"] != "approval":
                raise forbidden()
            if target is None:
                target = approval["body"]["target_id"]
            latest = next((m for m in reversed(backlog) if m["type"] == "order_draft"
                           and m["body"]["order_key"] == target), None)
            if not latest or sha256_jcs(latest["body"]) != digest:
                raise changed()
            turn.verify_provider_message(latest)
            body = latest["body"]
            if not (
                approval["thread_id"] == turn.id
                and approval["sender"]["actor_type"] == "human"
                and approval["sender"]["role"] in {"ordering_provider", "covering_provider"}
                and approval["body"].items() >= dict(target_id=target, decision="approved",
                    subject_hash=digest, gate_type="order_draft").items()
                and backlog.index(approval) > backlog.index(latest)
            ):
                raise forbidden()
            await turn.verify_approval(approval, backlog)
            key = (turn.id, target, digest)
            if conn:
                cursor = await conn.execute("""SELECT hapi_order_version_ref FROM provider_order_activations
                    WHERE thread_id=%s AND target_id=%s AND subject_hash=%s LIMIT 1""", key)
                row = await cursor.fetchone()
                ref = row[0] if row else None
            else:
                ref = self.activations.get(key)
            if not ref:
                await turn.chart.open()
                original = body["fhir_draft_ref"]
                require(REF.fullmatch(original), "Unversioned draft")
                expected = fhir_body(body, turn.chart.patient)
                logical = original.partition("/_history/")[0]
                current = await turn.chart.read(logical, authoritative=True)
                if version_ref(current) != original or current.get("status") != "draft":
                    raise changed()
                check_resource(current, expected)
                draft = current
                active = fhir_body(body, turn.chart.patient, original)
                if "occurrenceTiming" in draft:
                    active["occurrenceTiming"] = draft["occurrenceTiming"]
                ref = await self.create(turn.chart, active, list(key))
                readback = await turn.chart.read(ref.split("/_history/")[0], authoritative=True)
                require(version_ref(readback) == ref, "Active order version changed on readback")
                check_resource(readback, active)
            if conn:
                await conn.execute("""INSERT INTO provider_order_activations VALUES (%s,%s,%s,%s,%s)
                    ON CONFLICT DO NOTHING""", (turn.id, approval_id, target, digest, ref))
                # Commit the activation row before any scheduling LLM turn so relay wait_for_order_activation
                # never stalls against its 5s ceiling.
                await conn.commit()
            else:
                self.activations[key] = self.activations[turn.id, approval_id, digest] = ref
            if before_receipt:
                await before_receipt(approval, body, ref)
            return {"fhir_version_ref": ref}
