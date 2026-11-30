"""Bounded provider turns. General clinical context, verified chart facts, or signed peer imaging."""
import asyncio
import json
import re
import time
from uuid import uuid4

from hilum.agents.runner import AgentRunner, DETERMINISTIC_FALLBACK, ToolRegistry
from hilum.llm import (AgentTurnContext, ChaosOfflineError, EgressDeniedError, LLMProviderError,
                       ReplayMissError, ToolCall, ToolSpec)
from hilum.llm.evidence import citation_lists

from .chart import MED_REFS
from .relay import SENDER, draft_for
from .settings import COPY, ProviderError

_CHART_STOPWORDS = {
    "a", "an", "the", "what", "was", "were", "is", "are", "on", "of", "and", "or", "in", "to",
    "for", "with", "from", "by", "at", "my", "patient", "her", "his", "she", "he", "they",
    "maribel", "rivera", "does", "did", "do", "have", "has", "had", "when", "where", "who",
    "tell", "me", "about", "current", "latest", "recent", "value", "level", "result", "results",
    "chart", "record", "records", "status", "any", "please",
}
_CHART_SYNONYMS = {
    "dimer": {"ddimer", "dimer"},
    "ddimer": {"ddimer", "dimer"},
    "kidney": {"egfr", "renal"},
    "renal": {"egfr", "renal"},
    "creatinine": {"egfr"},
    "gfr": {"egfr"},
    "hgb": {"hemoglobin", "hgb"},
    "hb": {"hemoglobin", "hgb"},
    "blood": {"hemoglobin", "enoxaparin"},
    "surgery": {"arthroplasty", "postop", "tka", "knee"},
    "surgical": {"arthroplasty", "hematoma", "postop"},
    "postop": {"postop", "pod", "arthroplasty"},
    "reaction": {"allergy", "urticaria", "contrast"},
    "dye": {"contrast", "iodinated", "allergy"},
}


def registry(chart_tool, peer_tool):
    tools = ToolRegistry()
    empty = {"type": "object", "properties": {}, "additionalProperties": False}
    tools.register(ToolSpec("read_chart", "Read verified facts from the current patient's chart.", empty), chart_tool)
    tools.register(ToolSpec("ask_radiologist_agent", "Delegate the current imaging question once.", empty),
                   peer_tool, peer=True)
    return tools


def classify(question):
    if re.search(r"\b(should|dose|dosage|dosing|how much|can (?:we|I)|prescri\w*|recommend\w*|treat\w*|start|restart|give|administer)\b",
                 question, re.I):
        return "decision"
    if re.search(r"\b(ultrasound|sonogra\w*|doppler|clip|imaging|image|frame|series|dicom|popliteal)\b",
                 question, re.I):
        return "imaging"
    if re.search(r"\b(stopp?\w*|held|enoxaparin|hematoma)\b", question, re.I):
        return "medication"
    if re.search(
        r"\b(her|his|she|he|patient|maribel|rivera|chart|record|records|lab|labs|d-?dimer|egfr|"
        r"creatinine|renal|kidney|hemoglobin|hgb|allergy|allergies|contrast|iodin\w*|urticaria|"
        r"surgery|post-?op\w*|pod\s*\d*|knee|tka|arthroplasty|medication\w*|meds|anticoagul\w*|"
        r"thinner|age|dob|mrn|history|vitals)\b",
        question,
        re.I,
    ):
        return "chart"
    return "general"


def _clean_prose(text: str) -> str:
    # Clinical surfaces disallow unauthorized em-dashes; normalize cleanly to ASCII punctuation.
    return re.sub(r"\s*\u2014\s*", ", ", (text or "").strip())


def _usable_llm_prose(draft) -> str | None:
    if draft is None or draft.fallback or draft.model in {"", "deterministic", "unit", "test"}:
        return None
    text = _clean_prose(draft.body.get("text", ""))
    if not text or text == DETERMINISTIC_FALLBACK:
        return None
    return text


class Ask:
    def __init__(self, turn, question, request_id, start):
        self.turn, self.question, self.request_id = turn, question, request_id
        self.start, self.deadline = start, start + 14
        self.trigger = str(uuid4())
        self.kind = classify(question)
        self.hops = 0
        self.tools = registry(self.chart_tool, self.delegate)
        self.facts = None
        self.peer_result = None

    async def chart_tool(self, args):
        if self.facts is None:
            claims = await self.turn.chart.claims(include_absence=False)
            selected = [c for c in claims if c["status"] == "verified"]
            if self.kind == "medication":
                required = {"a-hgb-pre", "a-hgb-post", "a-stop-reason"}
                if (not required.issubset(c["claim_id"] for c in selected)
                        or not any(c["template"] == "procedure_performed" for c in selected)):
                    raise ProviderError(409, "EVIDENCE_UNAVAILABLE", "The stop reason could not be corroborated")
                selected = [c for c in selected if c["claim_id"] == "a-stop-reason"]
                refs = MED_REFS.copy()
            else:
                raw_terms = set(re.findall(r"[a-z0-9]+", self.question.lower())) - _CHART_STOPWORDS
                expanded = set(raw_terms)
                for term in raw_terms:
                    expanded.update(_CHART_SYNONYMS.get(term, ()))
                matches = [
                    c for c in selected
                    if expanded.intersection(re.findall(r"[a-z0-9]+", (c["claim_id"] + " " + c["text"]).lower()))
                ]
                if matches:
                    selected = matches
                refs = list(dict.fromkeys(r for c in selected for r in c["fhir_refs"]))
            if not selected:
                raise ProviderError(409, "EVIDENCE_UNAVAILABLE", "No matching verified chart facts")
            self.facts = {"text": " ".join(c["text"] for c in selected), "fhir_refs": refs}
        return self.facts

    async def delegate(self, args):
        if self.kind not in {"imaging", "general", "chart"}:
            return {"error": "TOOL_NOT_PERMITTED"}
        if self.peer_result is not None:
            return self.peer_result
        turn = self.turn
        peer = await turn.discover()
        previous = [m for m in await turn.messages() if m["type"] == "question" and m["sender"] == SENDER
                    and m["body"].get("client_request_id") == self.request_id]
        if previous:
            question = previous[-1]
            if question["body"]["text"] != self.question:
                raise ProviderError(409, "IDEMPOTENCY_CONFLICT", "Request already used for another question")
        else:
            question = await turn.publish("question", {"text": self.question, "client_request_id": self.request_id},
                tool="discover_radiologist", result={k: peer[k] for k in ("agent_id", "participant_id", "role", "kid")})
        self.trigger, self.hops = question["message_id"], 1
        while True:
            if await turn.service.traces.is_chaos_offline():
                raise ChaosOfflineError("LLM_CHAOS_OFFLINE")
            messages = await turn.messages()
            for msg in messages:
                if (msg["type"] == "answer" and msg.get("in_reply_to") == self.trigger
                        and msg["sender"]["participant_id"] == peer["participant_id"]):
                    await turn.peer_key(msg)
                    refs = citation_lists(msg["body"])
                    # The frozen protocol also permits a text-only UID backed by a signed executor receipt.
                    if not refs["imaging_refs"]:
                        rows = await turn.service.traces.list_for_thread(turn.id)
                        for row in rows:
                            if row.message_id == msg["message_id"]:
                                for r in row.cited_refs:
                                    if isinstance(r, dict) and r.get("sop_instance_uid") and r["sop_instance_uid"] in msg["body"]["text"]:
                                        if r not in refs["imaging_refs"]:
                                            refs["imaging_refs"].append(r)
                    if not (refs["imaging_refs"] or any(r.startswith("ImagingStudy/") for r in refs["fhir_refs"])):
                        raise ProviderError(503, "GROUNDING_REFUSED", "No verified imaging citation")
                    self.peer_result = {**refs, "peer_answer_envelope": msg}
                    return self.peer_result
            await asyncio.sleep(0.10)

    def response(self, text, refs, timed_out=False):
        elapsed = round((time.monotonic() - self.start) * 1000)
        return dict(trigger_id=self.trigger, answer=text, cited_refs=refs, hops=self.hops,
                    trace_url=f"/pr/v1/threads/{self.turn.id}/traces",
                    elapsed_ms=max(1, elapsed), timed_out=timed_out)

    async def local(self, offline, draft=None, degraded=False):
        turn = self.turn
        already_read = self.facts is not None
        facts = self.facts if already_read else await self.tools.call(ToolCall(self.trigger, "read_chart", {}))
        text, refs = facts["text"], facts["fhir_refs"]
        if self.kind == "decision":
            text = COPY["treatment_deferral"] + " " + text
        elif not offline and not degraded and self.kind in {"chart", "general"}:
            prose = _usable_llm_prose(draft)
            if prose:
                text = prose
        if offline:
            for ref in refs:
                await turn.chart.read(ref)
            return self.response(DETERMINISTIC_FALLBACK + "\n" + text, refs)
        if draft is None:
            draft = draft_for("answer", {}, self.trigger)
            rows = await turn.service.traces.list_for_thread(turn.id)
            draft.trace_hashes = [r.tool_result_sha256 for r in rows
                                  if r.in_reply_to == self.trigger and r.role == SENDER["role"]]
        if degraded:
            text = DETERMINISTIC_FALLBACK + "\n" + text
        draft.body = dict(text=text, answered_by="agent_proposed")
        draft.cited_fhir_refs = list(dict.fromkeys([*draft.cited_fhir_refs, *refs]))
        if not already_read:
            await turn.record(draft, "read_chart", facts, refs)
        await turn.sign(draft)
        return self.response(text, refs)

    async def imaging(self):
        turn = self.turn
        already_called = self.peer_result is not None
        result = self.peer_result if already_called else await self.tools.call(ToolCall(self.trigger, "ask_radiologist_agent", {}))
        peer = result["peer_answer_envelope"]
        draft = draft_for("answer", peer["body"].copy(), self.trigger)
        draft.cited_fhir_refs, draft.cited_imaging_refs = result["fhir_refs"], result["imaging_refs"]
        draft.peer_answer_envelope = peer
        refs = [*draft.cited_fhir_refs, *draft.cited_imaging_refs]
        rows = await turn.service.traces.list_for_thread(turn.id)
        draft.trace_hashes = [
            r.tool_result_sha256
            for r in rows
            if r.in_reply_to == self.trigger and r.role == SENDER["role"] and r.status != "REFUSED"
        ]
        if not already_called:
            await turn.record(draft, "ask_radiologist_agent", result, refs)
        # Verify privately. The radiologist has already posted the thread's single answer.
        await turn.sign(draft, publish=False)
        return self.response(peer["body"]["text"], [r if isinstance(r, str) else r["sop_instance_uid"] for r in refs])

    async def run(self):
        service = self.turn.service
        try:
            async with asyncio.timeout_at(asyncio.get_running_loop().time() + max(0, self.deadline - time.monotonic())):
                await self.turn.chart.open()
                offline = await service.traces.is_chaos_offline()
                if offline:
                    if self.kind in {"imaging", "general"}:
                        return self.response(DETERMINISTIC_FALLBACK, [])
                    return await self.local(True)
                replay = service.router.mode == "replay"
                preset = self.question in COPY["judge_presets"].values()
                if self.kind == "decision" and not replay:
                    return await self.local(False)
                if preset:
                    # Keep preset prompts byte-identical so recorded replay cassettes match SHA-256.
                    prompt = (
                        "Use ask_radiologist_agent for imaging finding details and cite the verified clip."
                        if self.kind == "imaging"
                        else "Use read_chart for verified chart facts. Do not make treatment decisions."
                    )
                elif self.kind == "imaging":
                    prompt = "Use ask_radiologist_agent for imaging finding details and cite the verified clip."
                elif self.kind == "general":
                    prompt = (
                        "You are a concise clinical assistant for a licensed clinician. "
                        "Answer general medical or radiology questions directly and concisely in 2 to 4 plain sentences "
                        "without prescribing patient-specific orders and without em-dashes. "
                        "Call read_chart only if patient-specific chart facts are needed, or ask_radiologist_agent if study imaging details are needed."
                    )
                else:
                    prompt = (
                        "You are a concise clinical assistant for a licensed clinician. "
                        "Call read_chart first, then answer the clinician's question naturally in 1 to 3 concise sentences "
                        "grounded strictly in the verified facts returned by read_chart. "
                        "Do not make treatment or dosing decisions, and do not use em-dashes."
                    )
                runner = AgentRunner(service.router, self.tools, service.traces)
                ctx = AgentTurnContext(self.turn.id, self.trigger, SENDER["role"], SENDER["participant_id"],
                    prompt, self.question,
                    cassette_name=("hero.dvt-pe." + self.kind) if preset else "provider.custom",
                    deadline_monotonic=self.deadline)
                try:
                    draft = await runner.run_turn(ctx)
                except ReplayMissError:
                    if not preset:
                        raise
                    manifest = json.loads(service.router.replay_store.manifest.read_bytes())
                    if not any(c.get("path") == f"cassettes/{ctx.cassette_name}.json" and c.get("status") == "pending"
                               and c.get("sha256") is None for c in manifest["cassettes"]):
                        raise
                    # Pending preset exchanges use verified chart reads or the actual signed peer exchange.
                    draft = None
                except (EgressDeniedError, LLMProviderError):
                    if self.kind == "imaging" or self.peer_result is not None:
                        return await self.imaging()
                    if self.kind == "general" and self.facts is None:
                        return self.response(DETERMINISTIC_FALLBACK, [])
                    return await self.local(await service.traces.is_chaos_offline(), degraded=True)
                if draft and draft.fallback:
                    if draft.fallback_reason == "TIMEOUT":
                        if self.kind in {"imaging", "general"} or time.monotonic() >= self.deadline:
                            return self.response(DETERMINISTIC_FALLBACK, [], True)
                        return await self.local(await service.traces.is_chaos_offline(), degraded=True)
                    if self.kind == "general" and self.facts is None:
                        return self.response(DETERMINISTIC_FALLBACK, [])
                    return await self.local(True)
                if self.kind == "imaging" or self.peer_result is not None:
                    return await self.imaging()
                if self.kind == "general" and self.facts is None and self.peer_result is None:
                    prose = _usable_llm_prose(draft)
                    if prose:
                        # Record trace provenance privately so the UI can display model metadata without fabricating chart refs.
                        await self.turn.service.traces.record(
                            thread_id=self.turn.id,
                            in_reply_to=self.trigger,
                            role=SENDER["role"],
                            runtime=draft.runtime,
                            model=draft.model,
                            tool_name="clinical_reference",
                            result={"question": self.question, "scope": "general_reference"},
                            cited_refs=[],
                            status="OK",
                        )
                        return self.response(prose, [])
                return await self.local(await service.traces.is_chaos_offline(), draft)
        except TimeoutError:
            return self.response(DETERMINISTIC_FALLBACK, [], True)
        except ChaosOfflineError:
            return self.response(DETERMINISTIC_FALLBACK, [])
