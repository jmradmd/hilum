"""Bounded native runtime and the separate, verifier-controlled signing gate."""
import asyncio
import json
import time
from collections import Counter, OrderedDict
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from jsonschema import Draft202012Validator
from referencing import Registry

from hilum.llm import (AgentTurnContext, ChaosOfflineError, ImagePart, LLMRequest, Message, ToolSpec,
                       UnsignedTurnDraft)
from hilum.llm.client import check_chaos
from hilum.llm.evidence import (STRUCTURED_DETAIL_KEYS, citation_lists, require, sanitize_agent_prose,
                                validator, verify_evidence)
from hilum.llm.jcs import canonicalize
from hilum.llm.signatures import private_handle, sign_envelope
from hilum.llm.spend import LiveBudgetExceeded
from .traces import AgentTraceRecorder, derive_trace_idempotency_key

def _offline_badge():
    # The generated TS export is a JSON object literal, shared with the clinical apps.
    path = Path(__file__).resolve().parents[2] / "apps/shared/clinical-strings.ts"
    literal = path.read_text(encoding="utf-8").split("export const CLINICAL_STRINGS = ", 1)[1]
    strings, _ = json.JSONDecoder().raw_decode(literal)
    return strings["chaos_offline_badge"]


DETERMINISTIC_FALLBACK = _offline_badge()
MAX_AUTONOMOUS_A2A_HOPS = 6


def count_autonomous_hops(messages: list[dict], trigger_id: str | None) -> int:
    """Count agent envelopes including the trigger; a prospective agent reply adds one.

    An incomplete or cyclic ancestry is not a human/system reset.
    """
    by_id = {message["message_id"]: message for message in messages}
    seen = set()
    while trigger_id is not None:
        require(trigger_id in by_id, "missing reply ancestor")
        require(trigger_id not in seen, "cyclic reply ancestry")
        message = by_id[trigger_id]
        actor = message["sender"]["actor_type"]
        if actor in {"human", "system"}:
            break
        require(actor == "agent", "invalid sender in reply ancestry")
        seen.add(trigger_id)
        trigger_id = message.get("in_reply_to")
    return len(seen)


class ToolRegistry:
    """Register handlers accepting one JSON arguments dict. Mark peer delegates explicitly."""
    def __init__(self):
        self._tools = {}

    def register(self, spec: ToolSpec, handler, *, peer=False):
        require(spec.name not in self._tools and spec.name != "grounding_gate", "reserved/duplicate tool")
        Draft202012Validator.check_schema(spec.parameters)
        self._tools[spec.name] = spec, handler, peer

    @property
    def specs(self):
        return [spec for spec, _, _ in self._tools.values()]

    def is_peer(self, name):
        return name in self._tools and self._tools[name][2]

    async def call(self, call, peer_permitted=True):
        entry = self._tools.get(call.name)
        if entry is None or (entry[2] and not peer_permitted):
            return {"error": "TOOL_NOT_PERMITTED"}
        spec, handler, _ = entry
        if not Draft202012Validator(spec.parameters, registry=Registry()).is_valid(call.arguments):
            return {"error": "INVALID_TOOL_ARGUMENTS"}
        return await handler(call.arguments)


def _draft(ctx, reason=None):
    return UnsignedTurnDraft("answer", {"answered_by": "agent_proposed", "text": DETERMINISTIC_FALLBACK},
                             {"scope": "clinical_only"}, [], [], [], None, [], ctx.trigger_id,
                             "", "", "native", bool(reason), reason)


def _degrade(draft, reason):
    draft.fallback = True
    draft.fallback_reason = reason
    draft.body = {"answered_by": "agent_proposed", "text": DETERMINISTIC_FALLBACK}
    return draft


class AgentRunner:
    max_turns = 3
    max_peer_hops = 1
    per_call_timeout_s = 8.0
    e2e_timeout_s = 14.0

    def __init__(self, router, tools: ToolRegistry, trace_recorder=None, *, chaos_check=None,
                 max_turns: int | None = None, per_call_timeout_s: float | None = None,
                 e2e_timeout_s: float | None = None):
        self.router, self.tools = router, tools
        self.traces = trace_recorder or AgentTraceRecorder()
        self.chaos_check = chaos_check or self.traces.is_chaos_offline
        self.max_turns = max_turns if max_turns is not None else type(self).max_turns
        self.per_call_timeout_s = per_call_timeout_s if per_call_timeout_s is not None else type(self).per_call_timeout_s
        self.e2e_timeout_s = e2e_timeout_s if e2e_timeout_s is not None else type(self).e2e_timeout_s
        self._seen = OrderedDict()
        self._running = set()

    async def run_turn(self, ctx: AgentTurnContext) -> UnsignedTurnDraft:
        key = ctx.thread_id, ctx.trigger_id, ctx.role
        if key in self._running or key in self._seen:
            return _draft(ctx, "DUPLICATE_TRIGGER")
        if not 0 <= ctx.peer_hops_used <= self.max_peer_hops:
            return _draft(ctx, "PEER_HOP_LIMIT")
        deadline = time.monotonic() + self.e2e_timeout_s
        if ctx.deadline_monotonic is not None:
            deadline = min(deadline, ctx.deadline_monotonic)
        draft = _draft(ctx)
        self._running.add(key)
        try:
            if deadline <= time.monotonic():
                return _degrade(draft, "TIMEOUT")
            async with asyncio.timeout(deadline - time.monotonic()):
                await self._loop(ctx, draft, deadline)
                await check_chaos(self.chaos_check)
                if time.monotonic() >= deadline:
                    raise TimeoutError
        except TimeoutError:
            return _degrade(draft, "TIMEOUT")
        except ChaosOfflineError:
            return _degrade(draft, "LLM_CHAOS_OFFLINE")
        except LiveBudgetExceeded:
            return _degrade(draft, "LIVE_BUDGET_EXCEEDED")
        finally:
            self._running.remove(key)
        if not draft.fallback:
            self._seen[key] = None
            if len(self._seen) > 4096:
                self._seen.popitem(last=False)
        return draft

    async def _loop(self, ctx, draft, deadline):
        messages = [Message("system", ctx.system_prompt), *ctx.extra_messages, Message("user", ctx.user_prompt)]
        hops = ctx.peer_hops_used
        for _ in range(self.max_turns):
            await check_chaos(self.chaos_check)
            req = LLMRequest(list(messages), self.tools.specs, cassette_name=ctx.cassette_name,
                             deadline_monotonic=deadline,
                             timeout_s=min(self.per_call_timeout_s, max(0.01, deadline - time.monotonic())))
            async with asyncio.timeout(req.timeout_s):
                reply = await self.router.complete(req)
            draft.model, draft.provider = reply.model, reply.provider
            draft.llm_latency_ms += max(0, int(reply.latency_ms or 0))
            if reply.from_replay:
                draft.runtime = "replay"
            if not reply.tool_calls:
                if not (reply.text or "").strip() and (
                    reply.raw_finish_reason in {"length", "max_tokens"}
                    or reply.provider not in {"", "deterministic"}
                ):
                    _degrade(draft, "EMPTY_REPLY")
                    return
                draft.body["text"] = reply.text
                return
            messages.append(Message("assistant", reply.text, reply.tool_calls))
            collected_images: list[ImagePart] = []
            for call in reply.tool_calls:
                start = time.monotonic()
                allowed = hops < self.max_peer_hops
                if self.tools.is_peer(call.name) and allowed:
                    hops += 1
                try:
                    result = deepcopy(await self.tools.call(call, allowed))
                except TimeoutError:
                    raise
                except Exception as exc:
                    result = {"error": "TOOL_FAILED", "exception_type": type(exc).__name__}
                images = result.pop("_images", []) if isinstance(result, dict) else []
                if not isinstance(images, list) or not all(isinstance(img, ImagePart) for img in images):
                    result = {"error": "INVALID_TOOL_IMAGES"}
                output = result
                try:
                    refs = citation_lists(result) if isinstance(result, dict) else {}
                except ValueError:
                    refs, output = {}, {"error": "INVALID_TOOL_CITATIONS"}
                try:
                    serialized_output = canonicalize(output).decode()
                except (TypeError, ValueError):
                    refs, output = {}, {"error": "INVALID_TOOL_OUTPUT"}
                    serialized_output = canonicalize(output).decode()
                error = output.get("error") if isinstance(output, dict) else None
                status = "DENIED" if error == "TOOL_NOT_PERMITTED" else "ERROR" if error else "OK"
                receipt = await self.traces.record(thread_id=ctx.thread_id, in_reply_to=ctx.trigger_id,
                    role=ctx.role, runtime=draft.runtime, model=draft.model, tool_name=call.name,
                    result=output, cited_refs=[r for group in refs.values() for r in group],
                    duration_ms=round((time.monotonic() - start) * 1000), status=status)
                draft.trace_hashes.append(receipt.tool_result_sha256)
                draft.trace_ids.append(receipt.trace_id)
                if not error:
                    collected_images.extend(images)
                    draft.cited_fhir_refs.extend(refs.get("fhir_refs", []))
                    draft.cited_imaging_refs.extend(refs.get("imaging_refs", []))
                    draft.cited_guideline_refs.extend(refs.get("guideline_refs", []))
                    if self.tools.is_peer(call.name) and isinstance(result, dict):
                        draft.peer_answer_envelope = result.get("peer_answer_envelope")
                messages.append(Message("tool", serialized_output, tool_call_id=call.id, name=call.name))
            if collected_images:
                labels = [{key: img.descriptor[key] for key in ("candidate_id", "frame1", "slice_index")
                           if key in img.descriptor} for img in collected_images]
                caption = "Candidate tiles in image order: " + canonicalize(labels).decode()
                messages.append(Message("user", caption, images=collected_images))
        _degrade(draft, "TURN_LIMIT")


@dataclass
class GroundingGateResult:
    unlocked: bool
    signed_envelope: dict | None
    trace_ids: list[str]
    fallback_text: str | None = None


class ClinicalGroundingGate:
    def __init__(self, private_jwk, kid, *, fhir_verifier=None, imaging_verifier=None,
                 peer_answer_verifier=None, trace_recorder=None, chaos_check=None):
        self._key = private_handle(private_jwk, kid)
        self.kid = kid
        self.readers = fhir_verifier, imaging_verifier, peer_answer_verifier
        self.traces = trace_recorder or AgentTraceRecorder()
        self._chaos_check = chaos_check

    @property
    def chaos_check(self):
        return self._chaos_check if self._chaos_check is not None else self.traces.is_chaos_offline

    @chaos_check.setter
    def chaos_check(self, value):
        self._chaos_check = value

    async def verify_and_sign(self, draft, *, thread_id, sender, authn, sequence, nonce,
                              in_reply_to=None, created_at=None) -> GroundingGateResult:
        # Snapshot mutable caller input before yielding to any asynchronous reader.
        draft, sender, authn = deepcopy((draft, sender, authn))
        meta = dict(thread_id=thread_id, in_reply_to=draft.trigger_id, role=sender["role"],
                    kid=self.kid, runtime=draft.runtime, model=draft.model, tool_name="grounding_gate")
        refs = []
        deterministic_staging = (
            draft.model == "deterministic" and draft.message_type in {"order_draft", "approval_request"}
        )
        try:
            if not deterministic_staging:
                await check_chaos(self.chaos_check)
            require(not draft.fallback, "degraded draft")
            require(sender["actor_type"] == "agent" and draft.visibility == {"scope": "clinical_only"},
                    "invalid clinical agent audience")
            require(in_reply_to in (None, draft.trigger_id), "trigger mismatch")
            require(draft.message_type in {"answer", "question", "proposal", "order_draft", "approval_request"}
                    or (draft.message_type == "status" and draft.body.get("code") in {"reminder", "agent_degraded"}),
                    "clinical agent cannot sign this action")
            if draft.message_type == "answer":
                require(draft.body.get("answered_by") == "agent_proposed", "invalid agent answer")
            async with asyncio.timeout(8.0):
                refs = await verify_evidence(draft, thread_id, self.traces, *self.readers)
            cited = set(draft.cited_fhir_refs).union(citation_lists(draft.body)["fhir_refs"])
            for field in ("text", "summary", "note", "reason"):
                if isinstance(draft.body.get(field), str):
                    draft.body[field] = sanitize_agent_prose(draft.body[field], cited)
            for item in draft.body.get("context_items", []):
                if isinstance(item.get("text"), str):
                    item["text"] = sanitize_agent_prose(item["text"], cited)
            details = draft.body.get("details")
            if isinstance(details, dict):
                for key, val in list(details.items()):
                    if isinstance(val, str) and key not in STRUCTURED_DETAIL_KEYS:
                        details[key] = sanitize_agent_prose(val, cited)
            elif isinstance(details, str):
                draft.body["details"] = sanitize_agent_prose(details, cited)
            barriers = draft.body.get("barriers")
            if isinstance(barriers, list):
                draft.body["barriers"] = [
                    sanitize_agent_prose(v, cited) if isinstance(v, str) else v for v in barriers
                ]
            unsigned = dict(contract_version="1.1.0", thread_id=thread_id, message_id=str(uuid4()),
                            sender=sender, authn=authn, type=draft.message_type, body=draft.body,
                            visibility=draft.visibility, sequence=sequence, nonce=nonce, in_reply_to=draft.trigger_id,
                            created_at=created_at or datetime.now(UTC).isoformat().replace("+00:00", "Z"))
            decision = {"status": "UNLOCKED", "cited_refs": refs}
            if not deterministic_staging:
                await check_chaos(self.chaos_check)
            async with self.traces.signing_transaction(thread_id, draft.trigger_id, sender["role"]) as tx:
                all_rows = [r for r in await tx.list_for_thread(thread_id)
                            if r.in_reply_to == draft.trigger_id and r.role == sender["role"]]
                require(all(r.message_id is None for r in all_rows), "previously bound trigger")
                non_refused = [r for r in all_rows if r.status != "REFUSED"]
                if draft.trace_ids:
                    require(len(set(draft.trace_ids)) == len(draft.trace_ids), "duplicate receipt")
                    wanted = set(draft.trace_ids)
                    pinned = [r for r in non_refused if r.trace_id in wanted]
                    require(len(pinned) == len(wanted), "executor receipt mismatch")
                    if len(draft.trace_hashes) > len(pinned):
                        # Callers such as provider/ask.py may record a post-runner trace directly onto trace_hashes.
                        cutoff = max(r.created_at for r in pinned)
                        extra = [r for r in non_refused if r.trace_id not in wanted and r.created_at >= cutoff]
                        rows = [*pinned, *extra]
                    else:
                        rows = pinned
                else:
                    rows = non_refused
                require(
                    Counter(r.tool_result_sha256 for r in rows) == Counter(draft.trace_hashes),
                    "executor receipt mismatch",
                )
                gate = await tx.record(
                    **meta,
                    result=decision,
                    status="UNLOCKED",
                    cited_refs=refs,
                    duration_ms=max(0, int(getattr(draft, "llm_latency_ms", 0) or 0)),
                )
                # Match the relay audit's ordering even across worker clock skew.
                bound = sorted([*rows, gate], key=lambda r: (r.created_at, r.trace_id))
                hashes = [r.tool_result_sha256 for r in bound]
                unsigned["idempotency_key"] = derive_trace_idempotency_key(hashes, draft.trigger_id)
                validator("unsigned_envelope").validate(unsigned)
                ids = [r.trace_id for r in bound]
                await tx.attach_message_id(ids, unsigned["message_id"], self.kid)
                if not deterministic_staging:
                    await check_chaos(self.chaos_check)
                signed = sign_envelope(unsigned, self._key, self.kid)
            return GroundingGateResult(True, signed, ids)
        except Exception as exc:
            reason = "LLM_CHAOS_OFFLINE" if isinstance(exc, ChaosOfflineError) else type(exc).__name__
            refused = await self.traces.record(**meta, result={"reason": reason}, status="REFUSED", cited_refs=refs)
            text = DETERMINISTIC_FALLBACK if draft.fallback or isinstance(exc, (TimeoutError, ChaosOfflineError)) else "not found"
            return GroundingGateResult(False, None, [refused.trace_id], text)
