"""Provider-first clinical coordination. Only explicit order approvals can activate drafts."""
import os
import re
import time

from hilum.agents.runner import DETERMINISTIC_FALLBACK, MAX_AUTONOMOUS_A2A_HOPS, count_autonomous_hops
from hilum.llm import ChaosOfflineError, EgressDeniedError, LLMProviderError, LLMRequest, LLMTimeoutError, Message
from hilum.llm.evidence import citation_lists, sanitize_agent_prose
from hilum.llm.jcs import sha256_jcs

from .ask import protocol_key
from .relay import AUDIENCE, SENDER, draft_for
from .settings import INSTITUTION, ORDERSETS, ProviderError, forbidden

ORDERSET = "adrenal_incidentaloma"
OPTIONS = {
    "option_a": "Not sure which protocol -- check with Radiology",
    "option_b": "Stage non-contrast adrenal MRI directly",
    "option_c": "Stage 12-month non-contrast CT",
    "order_key_b": "adrenal_mri_chemical_shift",
    "order_key_c": "adrenal_ct_12m_noncontrast",  # gitleaks:allow public orderset identifier
    "recommended": "option_a",
}
DEFAULT_CALLBACK_WINDOW = "1:00-3:00 PM CT"
MODES = {
    "aware_no_call": "Convey awareness, the planned visit this afternoon, and no need for a live call "
                     "unless radiology wishes to discuss disease extent.",
    "available_now": "Tell radiology that the clinician is available now on the verified direct phone line.",
    "callback_window": "Request a call at the verified direct number between {window}.",
}
CASE_C_REFS = {
    "ImagingStudy/syn-img-c001", "AllergyIntolerance/syn-allergy-c-contrast", "Observation/syn-obs-c-egfr",
    "Procedure/syn-proc-c-prior-mri", "Condition/syn-cond-c-claustrophobia",
    "Observation/syn-obs-c-family-hx", "Observation/syn-obs-c-genetics",
}
PRESETS = INSTITUTION["incidental_followup_presets"]
MILESTONE = re.compile(r"milestone:(\+3h|\+6h)\|outcome:(aware_no_call|available_now|callback_window)(?: -- .*|$)")
SNOOZE_MILESTONE = re.compile(r"milestone:\+5m_snooze(?:\|outcome:\w+)?(?: -- .*|$)")
PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?(?:\(?\d{3}\)?[-.\s]?)?\d{3}[-.\s]\d{4}(?!\d)")


def _digits(value):
    return re.sub(r"\D", "", value or "")


def _callback_window(info):
    window = (info.get("callback_window") or "").strip()
    return window or DEFAULT_CALLBACK_WINDOW


def has_referrer_response(backlog):
    for m in backlog:
        sender, kind, body = m.get("sender", {}), m.get("type"), m.get("body", {})
        role = sender.get("role")
        if sender.get("actor_type") == "human" and role in {"ordering_provider", "covering_provider"}:
            if kind == "answer" or (kind == "status" and body.get("code") == "acknowledged"):
                return True
        if sender == SENDER and kind == "proposal" and body.get("proposal_type") == "referrer_response":
            return True
    return False


def incidental(thread):
    return (thread.get("patient_ref"), thread.get("accession"), thread.get("scenario_id")) == (
        "Patient/syn-patient-casec", "SYN-ACC-C001", "followup.incidental")


async def human_request(turn, text, *, parent=None):
    if not turn.identity or turn.identity["role"] not in {"ordering_provider", "covering_provider"}:
        raise forbidden()
    action = dict(action="post", type="question", visibility=AUDIENCE,
                  body=dict(text=text, context_items=[dict(label="to:ordering_provider", fhir_refs=[])]))
    if parent:
        action["in_reply_to"] = parent["message_id"]
    receipt = await turn.relay.human_action(turn.id, action)
    message = next((m for m in await turn.messages() if m["message_id"] == receipt["message_id"]), None)
    if not message or not all(message["sender"][k] == turn.identity[k] for k in SENDER):
        raise forbidden()
    return message


async def chart_context(turn, referrer):
    patient = await turn.chart.open()
    claims = [c for c in await turn.chart.claims(include_absence=False) if c["status"] == "verified"]
    required = {"ImagingStudy/syn-img-d002"} if referrer else CASE_C_REFS
    selected = [c for c in claims if c["fhir_refs"][0] in required or
                c["template"] == "ordering_provider_callback" or referrer and c["template"] == "condition_recorded"]
    contacts = [c["fields"] for c in selected if c["template"] == "ordering_provider_callback"]
    refs = list(dict.fromkeys([turn.chart.patient, *(r for c in selected for r in c["fhir_refs"])]))
    if not required.issubset(refs) or len(contacts) != 1:
        raise ProviderError(409, "EVIDENCE_UNAVAILABLE", "Missing chart evidence or ambiguous ordering clinician")
    name = next(iter(patient.get("name", [])), {})
    person = " ".join([*name.get("given", []), name.get("family", "")]).strip()
    mrn = next((i["value"] for i in patient.get("identifier", []) if
                any(c.get("code") == "MR" for c in i.get("type", {}).get("coding", []))), "")
    info = {**contacts[0], "patient_name": person, "patient_mrn": mrn}
    facts = "\n".join([person, *(c["text"] for c in selected)])
    return facts, refs, info


async def compose(turn, action, instruction, facts):
    if await turn.service.traces.is_chaos_offline():
        raise ProviderError(503, "LLM_CHAOS_OFFLINE", DETERMINISTIC_FALLBACK)
    prompt = ("Write the ordering clinician's coordination message in 1 to 3 concise sentences. "
              "Use only the supplied chart facts and selected workflow action. Do not diagnose, prescribe, "
              "claim that an order was signed unless explicitly approved, or imply contact with the patient. "
              "Never infer absence of anticoagulation. No FHIR type/word phrases, raw IDs, markdown or em dashes. "
              + instruction)
    router = turn.service.router
    provider = getattr(router, "provider", None)
    default_model = {"openai": "gpt-6.2-sol", "anthropic": "claude-sonnet-4-6"}.get(provider)
    env_model = (os.getenv("LIVE_LLM_MODEL") or "").strip()
    if env_model and (
        provider is None
        or (provider == "openai" and not env_model.startswith("claude-"))
        or (provider == "anthropic" and env_model.startswith("claude-"))
        or provider not in {"openai", "anthropic"}
    ):
        model = env_model
    else:
        model = default_model
    effort = (os.getenv("LLM_REASONING_EFFORT") or "").strip() or "low"
    tier = (os.getenv("LLM_SERVICE_TIER") or "").strip() or "priority"
    started = time.monotonic()
    try:
        reply = await router.complete(LLMRequest([Message("system", prompt), Message("user", facts)],
            model=model, reasoning_effort=effort, service_tier=tier, temperature=0.6,
            cassette_name="provider.followup." + action))
    except ChaosOfflineError as exc:
        raise ProviderError(503, "LLM_CHAOS_OFFLINE", DETERMINISTIC_FALLBACK) from exc
    except (LLMProviderError, LLMTimeoutError, EgressDeniedError) as exc:
        raise ProviderError(503, "LLM_UNAVAILABLE", "Could not generate the clinical message") from exc
    elapsed_ms = max(int(getattr(reply, "latency_ms", 0) or 0), round((time.monotonic() - started) * 1000))
    text = sanitize_agent_prose((reply.text or "").strip())
    if (not text or reply.tool_calls or (reply.text or "").strip() == DETERMINISTIC_FALLBACK or
            router.mode != "replay" and (reply.from_replay or reply.model in {"", "deterministic"})):
        raise ProviderError(503, "LLM_UNAVAILABLE", "Model returned no publishable message")
    return text, reply, elapsed_ms


async def halt(turn, message, hops):
    note = "Automatic replies stopped at the conversation limit. Clinician review required."
    mid = message["message_id"]
    if os.getenv("APP_PROFILE", "demo") == "demo":
        response = await turn.service.http.post(turn.service.relay_url + "/v1/demo/near-misses",
            headers={"Authorization": "Bearer " + await turn.service.service_token()},
            json=dict(thread_id=turn.id, kind="runaway_loop_halted", actor_role=SENDER["role"], summary=note, hops=hops))
        response.raise_for_status()
    # A safety status is not another clinical reply on the exhausted chain.
    return await turn.publish("status", dict(code="agent_degraded", target_message_id=mid, note=note),
                              tool="autonomous_hop_limit", result={"trigger": mid, "hops": hops}, trigger=mid)


async def coordinate(turn, action, *, message=None, topic="adrenal", key=None, mode=None, elapsed=None,
                     policy_preset=PRESETS["default_preset"], active_ref=None):
    referrer = action == "referrer_response"
    if referrer:
        if turn.thread["accession"] != "SYN-ACC-D002" or turn.chart.scenario_variant != "3B":
            raise ProviderError(409, "VARIANT_MISMATCH", "Referrer response requires the Case D 3B thread")
    elif not incidental(turn.thread):
        raise ProviderError(409, "SCENARIO_MISMATCH", "Not the incidental follow-up thread")
    if turn.thread["state"] == "CLOSED":
        raise ProviderError(409, "THREAD_CLOSED", "The communication thread is closed")
    if not message:
        # A manual control is a human root on the wire, not an orphan UUID that a peer's hop guard must reject.
        label = {"consult_radiology": f"Request radiology protocol consultation: {topic}",
                 "incidental_provider": "Review incidental follow-up", "referrer_response": f"Referrer response: {mode}"}
        message = await human_request(turn, label[action])
    trigger = message["message_id"]
    async with turn.service.store.locked(turn.id, "coordinate:" + trigger):
        backlog = await turn.messages()
        if message not in backlog or message["thread_id"] != turn.id:
            raise forbidden()
        for m in backlog:
            if m["sender"] == SENDER and (m.get("in_reply_to") == trigger or
                    m["type"] == "status" and m["body"].get("target_message_id") == trigger):
                return m
        hops = count_autonomous_hops(backlog, trigger)
        if hops >= MAX_AUTONOMOUS_A2A_HOPS:
            return await halt(turn, message, hops)

        facts, refs, info = await chart_context(turn, referrer)
        details = dict(prompt_kind=action, **info)
        recipient, kind = "ordering_provider", "proposal"
        context = []
        if action == "incidental_provider":
            details.update(OPTIONS, policy_preset=policy_preset)
            instruction = ("Summarize the incidental finding and the follow-up decision for the ordering provider "
                           "without requiring them to open the report. Explain the relevant protocol tradeoffs.")
        elif action == "consult_radiology":
            recipient, kind = "radiologist", "question"
            context.append({"label": "topic:" + topic, "fhir_refs": []})
            instruction = (f"Ask radiology to recommend the optimal {topic.replace('_', ' ')} follow-up protocol. "
                           "Include the recorded contrast reaction, renal function, claustrophobia, prior MRI "
                           "tolerance, family history and genetic testing status. Do not invent a finding.")
        elif action == "provider_sign_recommended_order":
            choice = next((o for o in ORDERSETS[ORDERSET]["protocol_choices"] if o["order_key"] == key), None)
            if not choice:
                raise ProviderError(422, "UNKNOWN_ORDER_KEY", "Unrecognized protocol recommendation")
            if message["sender"]["actor_type"] == "agent":
                await turn.discover()
                await turn.peer_key(message)
                for ref in citation_lists(message["body"])["fhir_refs"]:
                    await turn.chart.read(ref)
                    if ref not in refs:
                        refs.append(ref)
                facts += "\nRadiologist recommendation: " + (message["body"].get("summary") or message["body"]["text"])
            facts += "\nSelected protocol: " + choice["display"]
            instruction = "Summarize the selected protocol, relevant cautions and need for the clinician's signature."
            details.update(recommended_order_key=key, option_a="Sign Order", recommended="option_a", order_key_a=key)
        elif action == "request_scheduling":
            recipient = "care_navigator"
            order = await turn.chart.read(active_ref, authoritative=True)
            refs.append(active_ref)
            facts += "\nApproved active order: " + order["code"]["text"] + "\nInstitutional preset: " + policy_preset
            instruction = ("Ask the navigator to prepare scheduling and prior-authorization readiness for staff "
                           "review under the provided policy preset. Do not claim a booking or insurer approval.")
            details.update(recommended_order_key=key, policy_preset=policy_preset, fhir_version_ref=active_ref)
            context.append({"label": "policy:" + policy_preset, "fhir_refs": []})
        elif referrer:
            recipient = "radiologist"
            window = _callback_window(info)
            instruction = MODES[mode].format(window=window) if mode == "callback_window" else MODES[mode]
            facts += "\nSelected referrer outcome: " + mode
            if elapsed:
                facts += "\nElapsed milestone: " + elapsed
            details.update(mode=mode, outcome=mode)
            if mode == "callback_window":
                details["callback_window"] = window
            context.append({"label": "variant:3B", "fhir_refs": []})
        else:
            raise ValueError("Unknown provider coordination action")

        text, reply, elapsed_ms = await compose(turn, action, instruction, facts)
        verified_digits = _digits(info["callback_phone"])
        if any(_digits(p) != verified_digits for p in PHONE_RE.findall(text)):
            raise ProviderError(503, "CONTACT_UNVERIFIED", "Response did not use the verified callback number")
        if mode in {"available_now", "callback_window"} and info["callback_phone"] not in text:
            suffix = (
                f" Verified direct callback: {info['callback_phone']} ({details['callback_window']})."
                if mode == "callback_window" and details["callback_window"] not in text
                else f" Verified direct callback: {info['callback_phone']}."
            )
            text = text.rstrip() + suffix
        if action == "provider_sign_recommended_order":
            async with turn.service.store.locked(turn.id, "orders"):
                if await turn.service.traces.is_chaos_offline():
                    raise ProviderError(503, "LLM_CHAOS_OFFLINE", DETERMINISTIC_FALLBACK)
                result = await turn.service.orders.stage(
                    turn, ORDERSET, only=[key], evidence_refs=refs, reserve_trigger=trigger)
            order, = result["order_drafts"]
            refs.append(order["fhir_draft_ref"])
            details.update(target_id=key, subject_hash=sha256_jcs(order), gate_type="order_draft",
                           fhir_draft_ref=order["fhir_draft_ref"])
        body = {"text": text} if kind == "question" else dict(proposal_type=action, summary=text, details=details)
        body["context_items"] = [{"label": "to:" + recipient, "fhir_refs": refs}, *context]
        draft = draft_for(kind, body, trigger)
        draft.model, draft.provider = reply.model, reply.provider
        draft.runtime = "replay" if getattr(reply, "from_replay", False) or turn.service.router.mode == "replay" else "native"
        draft.llm_latency_ms = max(0, int(getattr(reply, "latency_ms", 0) or elapsed_ms or 0))
        prior = await turn.service.traces.list_for_thread(turn.id)
        draft.trace_hashes = [r.tool_result_sha256 for r in prior if r.in_reply_to == trigger
                              and r.role == SENDER["role"] and r.message_id is None and r.status != "REFUSED"]
        await turn.record(draft, action, {"verified_chart": facts, "selected_action": details}, refs,
                          duration_ms=elapsed_ms)
        return await turn.sign(draft)


async def activate_order(turn, approval_id, target, digest, policy_preset=None):
    saved_preset = await turn.service.store.policy_preset(turn.id, policy_preset)

    async def schedule(approval, body, ref):
        trigger = approval
        effective = policy_preset or saved_preset or PRESETS["default_preset"]
        for msg in reversed(await turn.messages()):
            if (msg["sender"] == SENDER and msg["type"] == "proposal" and
                    msg["body"]["proposal_type"] == "request_scheduling" and
                    msg["body"]["details"]["fhir_version_ref"] == ref):
                turn.verify_provider_message(msg)
                if not policy_preset or msg["body"]["details"]["policy_preset"] == policy_preset:
                    return
                trigger = await human_request(turn, "Update scheduling policy preset: " + policy_preset, parent=approval)
                break
        await coordinate(turn, "request_scheduling", message=trigger, key=body["order_key"], active_ref=ref,
                         policy_preset=effective)

    return await turn.service.orders.activate(turn, approval_id, target, digest,
        before_receipt=schedule if incidental(turn.thread) and turn.thread["state"] != "CLOSED" else None)


async def react(turn, message):
    sender, body, kind = message["sender"], message["body"], message["type"]
    if sender == SENDER or turn.thread["state"] == "CLOSED":
        return
    if kind == "status" and body["code"] == "reminder" and sender["actor_type"] == "system":
        note = body.get("note", "")
        if SNOOZE_MILESTONE.fullmatch(note):
            backlog = await turn.messages()
            if has_referrer_response(backlog):
                mid = message["message_id"]
                existing = [
                    r for r in await turn.service.traces.list_for_thread(turn.id)
                    if r.in_reply_to == mid and r.role == SENDER["role"] and r.tool_name == "snooze_cancelled"
                ]
                if not existing:
                    await turn.service.traces.record(
                        thread_id=turn.id, in_reply_to=mid, role=SENDER["role"],
                        runtime="native", model="deterministic", tool_name="snooze_cancelled",
                        result={"milestone": "+5m_snooze", "reason": "referrer_responded"},
                        status="OK", cited_refs=[],
                    )
            return None
        match = MILESTONE.fullmatch(note)
        if match and turn.chart.scenario_variant == "3B":
            return await coordinate(turn, "referrer_response", mode=match[2], elapsed=match[1], message=message)
    if not incidental(turn.thread):
        return
    if kind == "status" and body["code"] == "report_signed" and (
        sender["role"] == "radiologist" and sender["actor_type"] == "human" or sender["actor_type"] == "system"
    ):
        return await coordinate(turn, "incidental_provider", message=message)
    if message["visibility"] != AUDIENCE:
        return
    if kind in {"proposal", "answer"} and sender["role"] == "radiologist" and sender["actor_type"] == "agent":
        if key := protocol_key(message):
            return await coordinate(turn, "provider_sign_recommended_order", key=key, message=message)
    if (kind == "answer" and sender["actor_type"] == "human" and sender in turn.thread["participants"]
            and sender["role"] in {"ordering_provider", "covering_provider"}):
        parent = next((m for m in await turn.messages() if m["message_id"] == message.get("in_reply_to")), None)
        if (parent and parent["sender"] == SENDER and parent["type"] == "proposal" and
                parent["body"].get("details", {}).get("prompt_kind") == "incidental_provider"):
            turn.verify_provider_message(parent)
            if body.get("text") == OPTIONS["option_a"]:
                return await coordinate(turn, "consult_radiology", message=message)
            for option in ("b", "c"):
                if body.get("text") == OPTIONS["option_" + option]:
                    return await coordinate(turn, "provider_sign_recommended_order", key=OPTIONS["order_key_" + option],
                                            message=message)
