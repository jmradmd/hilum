"""Independent Wave 0b checks from the frozen architecture, contracts and vectors."""

import base64
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import inspect
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
import httpx
from jsonschema import Draft202012Validator, FormatChecker
import pytest
from referencing import Registry, Resource

from hilum.agents import runner as runner_module
from hilum.agents.runner import AgentRunner, ClinicalGroundingGate, ToolRegistry
from hilum.agents.traces import AgentTraceRecorder
from hilum.llm.client import LLMRouter
from hilum.llm.replay import ReplayStore
from hilum.llm.types import (
    AgentRuntime,
    AgentTurnContext,
    EgressDeniedError,
    LLMRequest,
    LLMResponse,
    Message,
    ReplayMissError,
    ToolCall,
    ToolSpec,
    UnsignedTurnDraft,
)

ROOT = Path(__file__).resolve().parents[3]
PROTOCOL = ROOT / "hilum/protocol/v1"
VECTORS = json.loads((PROTOCOL / "test-vectors.json").read_text())["vectors"]
PEER = next(v for v in VECTORS if v["id"] == "vector-3")
OUTBOUND = next(v for v in VECTORS if v["id"] == "vector-2")
RXNORM = json.loads((PROTOCOL / "rxnorm-anticoagulants.json").read_text())

# CONTRACTS.md §6B. Include conditional settings and generated/Compose names.
SECRET_VARIABLES = set("""
    POSTGRES_PASSWORD ORTHANC_ADMIN_PASSWORD ORTHANC_DB_PASSWORD HILUM_DB_PASSWORD
    OPENAI_API_KEY ANTHROPIC_API_KEY GEMINI_API_KEY GOOGLE_API_KEY SIIM_API_KEY
""".split())
REQUIRED_VARIABLES = SECRET_VARIABLES | set("""
    HILUM_DB_URL RELAY_URL ORTHANC_URL ASR_URL DEMO_MODE APP_PROFILE LLM_BASE_URL
    SIIM_FHIR_BASE SIIM_FHIR_R5_BASE SIIM_DICOMWEB_BASE WINTEHR_FHIR_BASE
    WINTEHR_API_BASE PUBLIC_PATIENT_BASE_URL AGENT_RUNTIME LIVE_LLM_PROVIDER
    LIVE_LLM_MODEL LLM_REASONING_EFFORT LLM_SERVICE_TIER LLM_CHAOS_OFFLINE
    DEMO_SAFE_DIAL OPENPACS_PHI_EGRESS_ALLOW
""".split())


@pytest.fixture(autouse=True)
def disable_ambient_chaos(monkeypatch):
    monkeypatch.delenv("LLM_CHAOS_OFFLINE", raising=False)


def canonical_ascii(value):
    # These fixtures contain ASCII strings, JSON literals and integers only.
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def trace_key(hashes, trigger):
    return f"tr:{sha256(canonical_ascii(hashes)).hexdigest()[:32]}:{trigger[:16]}"


def decode_urlsafe(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def signing_input(header, unsigned):
    payload = base64.urlsafe_b64encode(canonical_ascii(unsigned)).rstrip(b"=")
    return header.encode("ascii") + b"." + payload


def verify_signature(envelope, public_jwk):
    unsigned = dict(envelope)
    signature = unsigned.pop("signature")
    header, payload, sig = signature["jws"].split(".")
    assert payload == ""
    assert signature["alg"] == "EdDSA"
    assert signature["kid"] == public_jwk["kid"]
    assert json.loads(decode_urlsafe(header)) == {"alg": "EdDSA", "kid": public_jwk["kid"]}
    public_key = Ed25519PublicKey.from_public_bytes(decode_urlsafe(public_jwk["x"]))
    public_key.verify(decode_urlsafe(sig), signing_input(header, unsigned))


@pytest.fixture
def wire_schema():
    common = json.loads((PROTOCOL / "common.schema.json").read_text())
    schema = json.loads((PROTOCOL / "thread-message.schema.json").read_text())
    registry = Registry().with_resource(common["$id"], Resource.from_contents(common))
    return Draft202012Validator(schema, registry=registry, format_checker=FormatChecker())


def context():
    envelope = OUTBOUND["unsigned_envelope"]
    return AgentTurnContext(
        thread_id=envelope["thread_id"],
        trigger_id=PEER["trigger_id"],
        role=envelope["sender"]["role"],
        participant_id=envelope["sender"]["participant_id"],
        system_prompt="Use the synthetic chart.",
        user_prompt="What does the chart show?",
    )


def reply(text="", calls=()):
    return LLMResponse(text, list(calls), "synthetic", "synthetic-model", 0, {})


def assert_no_private_signer(values):
    if isinstance(values, dict):
        assert not (values.get("kty") == "OKP" and values.get("crv") == "Ed25519" and "d" in values)
        for name, value in values.items():
            assert name not in {"_key", "private_key", "private_jwk", "signing_key", "signing_handle"}
            assert_no_private_signer(value)
    elif isinstance(values, (tuple, list, set, frozenset)):
        for value in values:
            assert_no_private_signer(value)
    else:
        assert not isinstance(values, (Ed25519PrivateKey, ClinicalGroundingGate))


async def test_runtime_exposes_one_async_unsigned_turn_and_holds_no_signer():
    for cls in (AgentRuntime, AgentRunner):
        methods = {name for name, method in inspect.getmembers(cls, inspect.isroutine)
                   if not name.startswith("_")}
        assert methods == {"run_turn"}
        assert inspect.iscoroutinefunction(cls.run_turn)
    assert inspect.signature(AgentRunner.run_turn) == inspect.signature(AgentRuntime.run_turn)
    runtime: AgentRuntime = AgentRunner(
        Mock(complete=AsyncMock(return_value=reply("Synthetic chart result."))),
        ToolRegistry(),
        AgentTraceRecorder(None),
    )
    class_state = {name: value for name, value in vars(AgentRunner).items()
                   if not name.startswith("__") and not inspect.isroutine(value)}
    assert_no_private_signer(class_state)
    assert_no_private_signer(vars(runtime))
    draft = await runtime.run_turn(context())
    assert isinstance(draft, UnsignedTurnDraft)
    assert not draft.fallback
    assert draft.body == {"answered_by": "agent_proposed", "text": "Synthetic chart result."}
    assert {"signature", "provenance", "draft_provenance"}.isdisjoint(vars(draft))
    assert_no_private_signer(vars(runtime))


def make_gate(traces, **readers):
    key = OUTBOUND["private_jwk"]
    return ClinicalGroundingGate(key, key["kid"], trace_recorder=traces, **readers)


async def submit(gate, draft):
    unsigned = OUTBOUND["unsigned_envelope"]
    fields = ("thread_id", "sender", "authn", "sequence", "nonce", "created_at")
    return await gate.verify_and_sign(draft, **{name: unsigned[name] for name in fields})


def medication(code, **overrides):
    return {
        "resourceType": "MedicationRequest", "id": "syn-order", "status": "active",
        "meta": {"versionId": "2"},
        "medicationCodeableConcept": {"coding": [{"system": RXNORM["system"], "code": code}]},
        **overrides,
    }


def draft_answer(refs=(), images=(), peer=None):
    return UnsignedTurnDraft(
        message_type="answer",
        body={"answered_by": "agent_proposed", "text": "Synthetic chart result."},
        visibility={"scope": "clinical_only"},
        cited_fhir_refs=list(refs),
        cited_imaging_refs=list(images),
        cited_guideline_refs=[],
        peer_answer_envelope=peer,
        trace_hashes=[],
        trigger_id=context().trigger_id,
        model="synthetic-model",
        provider="synthetic",
        runtime="native",
    )


async def assert_refused(result, traces, signer):
    assert result.signed_envelope is None
    assert not result.unlocked
    signer.assert_not_called()
    rows = await traces.list_for_thread(context().thread_id)
    assert [(r.tool_name, r.status, r.message_id) for r in rows] == [
        ("grounding_gate", "REFUSED", None)
    ]


@pytest.mark.parametrize("case", ("missing", "forged-id", "forged-version", "entered-in-error",
                                  "unmapped-product", "excluded-code"))
async def test_gate_physically_refuses_unverified_fhir_evidence(case, monkeypatch):
    ref = "MedicationRequest/syn-order/_history/2"
    mapped = next(iter(RXNORM["scd_sbd_to_ingredient_map"]))
    unmapped = "99999999"
    assert unmapped not in RXNORM["scd_sbd_to_ingredient_map"] | RXNORM["non_members"]
    assert unmapped not in {m["rxcui"] for m in RXNORM["members"]}
    resource = {
        "missing": None,
        "forged-id": medication(mapped, id="syn-other-order"),
        "forged-version": medication(mapped, meta={"versionId": "1"}),
        "entered-in-error": medication(mapped, status="entered-in-error"),
        "unmapped-product": medication(unmapped),
        "excluded-code": medication(next(iter(RXNORM["excluded_erroneous_codes"]))),
    }[case]
    reader = AsyncMock(return_value={"resource": resource, "checks": {"active_anticoagulant": True}}
                       if resource else None)
    # The same request passes with verified evidence. This also detects a deny-all gate.
    control = make_gate(AgentTraceRecorder(None), fhir_verifier=AsyncMock(
        return_value={"resource": medication(mapped), "checks": {"active_anticoagulant": True}}
    ))
    assert (await submit(control, draft_answer([ref]))).unlocked

    traces = AgentTraceRecorder(None)
    signer = Mock(side_effect=AssertionError("unverified evidence reached signer"))
    monkeypatch.setattr(runner_module, "sign_envelope", signer)
    result = await submit(make_gate(traces, fhir_verifier=reader), draft_answer([ref]))
    reader.assert_awaited_once_with(ref)
    await assert_refused(result, traces, signer)


async def test_gate_refuses_anticoagulant_absence_claim_when_cited_product_is_unmapped():
    """CLINICAL_RULES.md §4B requires a fail-closed absence decision."""
    ref = "MedicationRequest/syn-order/_history/2"
    reader = AsyncMock(return_value=medication("99999999"))
    traces = AgentTraceRecorder(None)
    draft = draft_answer([ref])
    draft.body["text"] = "No active anticoagulant found on record."

    result = await submit(make_gate(traces, fhir_verifier=reader), draft)

    reader.assert_awaited_once_with(ref)
    assert not result.unlocked, "Gate unlocked an absence claim with an unmapped RxCUI"
    assert result.signed_envelope is None


@pytest.mark.parametrize("field", ("provenance", "draft_provenance"))
async def test_gate_rejects_validly_signed_peer_agent_with_provenance(field, wire_schema, monkeypatch):
    peer = deepcopy(PEER["signed_envelope"])
    images = peer["body"]["context_items"][0]["imaging_refs"]
    public = PEER["public_jwk"]
    control = make_gate(AgentTraceRecorder(None), peer_answer_verifier=AsyncMock(return_value=public))
    assert (await submit(control, draft_answer(images=images, peer=peer))).unlocked

    # Re-sign after injection so the negative case must reject the forbidden field,
    # rather than merely catching a stale signature.
    peer[field] = {"kind": "agent_draft", "source_message_id": peer["in_reply_to"]}
    signature = peer.pop("signature")
    header = signature["jws"].split(".")[0]
    key = Ed25519PrivateKey.from_private_bytes(decode_urlsafe(PEER["private_jwk"]["d"]))
    sig = base64.urlsafe_b64encode(key.sign(signing_input(header, peer))).decode().rstrip("=")
    peer["signature"] = {**signature, "jws": f"{header}..{sig}"}
    verify_signature(peer, public)
    assert not wire_schema.is_valid(peer)

    traces = AgentTraceRecorder(None)
    signer = Mock(side_effect=AssertionError("invalid peer reached signer"))
    monkeypatch.setattr(runner_module, "sign_envelope", signer)
    result = await submit(make_gate(traces, peer_answer_verifier=AsyncMock(return_value=public)),
                          draft_answer(images=images, peer=peer))
    await assert_refused(result, traces, signer)


async def test_gate_records_unlock_before_signing_and_binds_executor_receipts(wire_schema, monkeypatch):
    for vector in VECTORS:
        if "trace_hashes" in vector:
            assert trace_key(vector["trace_hashes"], vector["trigger_id"]) == (
                vector["unsigned_envelope"]["idempotency_key"]
            )

    ctx = context()
    ref = "Observation/syn-spec"
    observation = {"resourceType": "Observation", "id": "syn-spec", "status": "final"}
    tool_results = [{"fhir_refs": [ref], "value": 10}, {"fhir_refs": [ref], "value": 11}]
    execute = AsyncMock(side_effect=tool_results)
    tools = ToolRegistry()
    tools.register(ToolSpec("read_chart", "Read synthetic chart", {"type": "object"}), execute)
    router = Mock(complete=AsyncMock(side_effect=[
        reply(calls=[ToolCall("read-A", "read_chart", {}), ToolCall("read-B", "read_chart", {})]),
        reply("The synthetic chart has two observations."),
    ]))
    traces = AgentTraceRecorder(None)
    draft = await AgentRunner(router, tools, traces).run_turn(ctx)
    expected_hashes = [sha256(canonical_ascii(result)).hexdigest() for result in tool_results]
    assert draft.trace_hashes == expected_hashes

    original_record, original_sign = AgentTraceRecorder.record, runner_module.sign_envelope
    unlocks = []

    async def record(recorder, **kwargs):
        row = await original_record(recorder, **kwargs)
        if (row.tool_name, row.status) == ("grounding_gate", "UNLOCKED"):
            unlocks.append(row)
        return row

    def sign_after_unlock(*args):
        assert len(unlocks) == 1
        return original_sign(*args)

    monkeypatch.setattr(AgentTraceRecorder, "record", record)
    monkeypatch.setattr(runner_module, "sign_envelope", sign_after_unlock)
    reader = AsyncMock(return_value=observation)
    result = await submit(make_gate(traces, fhir_verifier=reader), draft)
    assert result.unlocked and result.signed_envelope is not None
    envelope = result.signed_envelope
    reader.assert_awaited_once_with(ref)
    wire_schema.validate(envelope)
    verify_signature(envelope, OUTBOUND["public_jwk"])
    assert envelope["contract_version"] == "1.1.0"
    assert envelope["in_reply_to"] == ctx.trigger_id
    assert envelope["body"]["answered_by"] == "agent_proposed"
    assert envelope["body"]["context_items"] == [{"fhir_refs": [ref]}]
    assert {"provenance", "draft_provenance"}.isdisjoint(envelope)

    rows = sorted(await traces.list_for_thread(ctx.thread_id), key=lambda r: (r.created_at, r.trace_id))
    assert [row.trace_id for row in rows] == result.trace_ids
    assert sorted((r.tool_name, r.status) for r in rows) == [
        ("grounding_gate", "UNLOCKED"), ("read_chart", "OK"), ("read_chart", "OK")
    ]
    assert all((r.message_id, r.in_reply_to, r.kid) == (
        envelope["message_id"], ctx.trigger_id, envelope["signature"]["kid"]
    ) for r in rows)
    assert unlocks[0].cited_refs == [ref]
    assert envelope["idempotency_key"] == trace_key([r.tool_result_sha256 for r in rows], ctx.trigger_id)


def forbid_network(request):
    pytest.fail(f"Unexpected outbound request to {request.url.host}")


async def test_demo_replay_normalizes_multi_turn_and_preserves_opaque_id(tmp_path, monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "replay")
    monkeypatch.setenv("APP_PROFILE", "test")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "")
    monkeypatch.delenv("HILUM_REPLAY_RECORD", raising=False)
    # The ID itself looks volatile and still has to survive byte-for-byte.
    call = ToolCall("B1C6F68D-45D2-4D67-AD39-1234567890AB", "read_chart", {})
    tools = [ToolSpec(call.name, "Read synthetic chart", {"type": "object"})]
    initial = LLMRequest([Message("user", "What is the synthetic chart value?")], tools,
                         model="recorded-model", provider="openai", cassette_name="spec-tdd")

    def followup(first, tool_call, relay_id, timestamp):
        payload = json.dumps({"receipt": {"id": relay_id, "at": timestamp}, "value": 11})
        return replace(first, messages=[
            *first.messages, Message("assistant", tool_calls=[tool_call]),
            Message("tool", payload, tool_call_id=tool_call.id, name=tool_call.name),
        ])

    store = ReplayStore(tmp_path)
    store.record(initial, reply(calls=[call]))
    store.record(followup(initial, call, "447a2a60-b716-44d2-8ea4-c05d5398db1e", "2026-11-22T14:05:06Z"),
                 reply("The synthetic chart value is 11."))
    changed = replace(initial, model="replacement-model", provider="gemini")
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbid_network)) as http:
        router = LLMRouter(replay_dir=tmp_path, http_client=http)
        first = await router.complete(changed)
        assert first.from_replay and first.tool_calls == [call]
        finish = await router.complete(followup(changed, first.tool_calls[0],
                                                "2c34bdb1-7a1d-488b-9ec0-d726608b13a1",
                                                "2026-11-30T22:19:45.123-06:00"))
        assert finish.from_replay and finish.text == "The synthetic chart value is 11."
        different_id = replace(call, id="5E011CD9-8DCB-48AC-B08F-1A2B3C4D5E6F")
        with pytest.raises(ReplayMissError):
            await router.complete(followup(changed, different_id, "2c34bdb1-7a1d-488b-9ec0-d726608b13a1",
                                           "2026-11-30T22:19:45.123-06:00"))
        with pytest.raises(ReplayMissError):
            await router.complete(replace(changed, messages=[Message("user", "Who wrote the chart?")]))


@pytest.mark.parametrize("provider", ("openai", "anthropic", "gemini"))
@pytest.mark.parametrize("unset", (True, False), ids=("default", "explicit-empty"))
async def test_phi_egress_denies_cloud_before_transport(monkeypatch, provider, unset):
    if unset:
        monkeypatch.delenv("OPENPACS_PHI_EGRESS_ALLOW", raising=False)
    else:
        monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "")
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbid_network)) as http:
        router = LLMRouter(mode="live", chaos_check=lambda: False, http_client=http)
        with pytest.raises(EgressDeniedError):
            await router.complete(LLMRequest([Message("user", "Synthetic question")], provider=provider))


@pytest.mark.parametrize("key_name", ("GEMINI_API_KEY", "GOOGLE_API_KEY"))
async def test_gemini_credential_alias_reaches_provider(monkeypatch, key_name):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "gemini")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    credential = "synthetic-test-value"
    monkeypatch.setenv(key_name, credential)

    def respond(request):
        assert request.url.host == "generativelanguage.googleapis.com"
        assert request.headers["x-goog-api-key"] == credential
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "Synthetic"}]}}]})

    transport = Mock(side_effect=respond)
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        router = LLMRouter(mode="live", chaos_check=lambda: False, http_client=http)
        response = await router.complete(LLMRequest(
            [Message("user", "Synthetic question")], provider="gemini", model="synthetic-model"
        ))
    transport.assert_called_once()
    assert response.provider == "gemini" and response.text == "Synthetic"


def test_env_example_covers_contract_registry_without_literal_credentials():
    entries = {}
    for line in (ROOT / ".env.example").read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, value = line.removeprefix("export ").split("=", 1)
        name = name.strip()
        assert name not in entries, f"Duplicate environment variable: {name}"
        entries[name] = value.strip().strip("'\042")
    assert not REQUIRED_VARIABLES.difference(entries)
    nonempty = [name for name in SECRET_VARIABLES if entries[name]]
    assert not nonempty, f"Secret variables must be empty: {sorted(nonempty)}"
    urls = {name: urlsplit(value) for name, value in entries.items() if "://" in value}
    credential_urls = [name for name, url in urls.items()
                       if url.username is not None or url.password is not None]
    assert not credential_urls, f"URLs must omit credentials: {credential_urls}"
