"""PR-8 release checks using frozen wire vectors and synthetic case evidence."""
import base64
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import venv
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from email.parser import BytesParser
from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from hilum.agents import runner
from hilum.agents.patient import _egress as patient_egress, companion
from hilum.agents.traces import AgentTraceRecorder, derive_trace_idempotency_key
from hilum.llm import LLMRequest, LLMResponse, LLMRouter, Message, ToolCall, ToolSpec, UnsignedTurnDraft
from hilum.llm import egress as acute_egress
from hilum.llm import evidence
from hilum.llm.replay import ReplayStore, request_sha256
from hilum.llm.types import ReplayMissError
from hilum_core import egress
from hilum_core.audit import GENESIS, verify_audit_chain
from hilum_core.boundary import check_ast_imports, check_clean_subprocess_imports
from hilum_core.crypto import keyed_subject_hash, private_handle, sign_envelope, verify_envelope
from hilum_core.grounding import V1V9Context, verify_v1_v9
from hilum_core.jcs import canonicalize, loads_strict, subject_hash
from hilum_core.replay import ReplayMissError as CoreReplayMissError
from hilum_core.replay import StrictReplayStore, request_sha256 as core_request_sha256
from hilum_core.tool_policy import ArsenalToolRegistry

PACKAGE = Path(__file__).resolve().parents[1]
ROOT = PACKAGE.parents[1]
CORE = PACKAGE / "src/hilum_core"
VECTORS = CORE / "vectors/jcs_vectors.json"
SCHEMAS = CORE / "schemas/v1_2"
V1_2_FILES = (
    "common.schema.json", "thread.schema.json", "thread-message.schema.json",
    "audit-event.schema.json", "roles.schema.json", "roles.json",
)
WIRE = json.loads((ROOT / "hilum/protocol/v1/test-vectors.json").read_text())["vectors"]
TEXT = "Patient/Proxy — CT/MRI reviewed in Encounter/ED."
FHIR_REF = "Observation/synthetic/_history/2"
DICOM = ("2.25.1", "2.25.2", "2.25.3", 1)
GUIDELINE = ("synthetic-guideline", "1")
BANNED = {
    "hilum", "fastapi", "psycopg", "uvicorn", "httpx", "pydicom", "openai", "anthropic",
    "google", "genai", "ollama", "litellm", "requests", "aiohttp", "urllib.request", "http.client",
}


def test_t12_cross_language_jcs_and_hashes():
    vectors = json.loads(VECTORS.read_bytes())
    for row in vectors["positive"]:
        value = loads_strict(row["raw"].encode())
        assert canonicalize(value) == row["canonical"].encode(), row["id"]
        assert subject_hash(value) == row["sha256"], row["id"]
    for row in vectors["rejection"]:
        with pytest.raises(ValueError, match="duplicate JSON key" if row["id"].startswith("duplicate") else None):
            loads_strict(row["raw"])
    for value in (2**53, -(2**53), float("inf"), float("nan"), "\ud800"):
        with pytest.raises(ValueError):
            canonicalize(value)
    with pytest.raises(TypeError):
        canonicalize({1: "non-string key"})

    # The SDK canonicalizer accepts binary64 values. The test decoder rejects
    # duplicates and unsafe integer tokens before JSON.parse erases that distinction.
    js = r"""
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {pathToFileURL} from 'node:url';

const {canonicalize, canonicalizeBytes} = await import(pathToFileURL(process.argv[1]));
function strictParse(raw) {
    const value = JSON.parse(raw);
    const tokens = raw.match(/"(?:\\.|[^"\\])*"|[{}\[\],:]|[^\s{}\[\],:"]+/gs);
    let i = 0;
    function scan() {
        const token = tokens[i++];
        if (token === '{' || token === '[') {
            const end = token === '{' ? '}' : ']';
            const keys = new Set();
            while (tokens[i] !== end) {
                if (token === '{') {
                    const key = JSON.parse(tokens[i++]);
                    if (keys.has(key)) throw new Error('duplicate JSON key');
                    keys.add(key);
                    i++; // colon
                }
                scan();
                if (tokens[i] === ',') i++;
            }
            i++;
        } else if (/^-?\d+$/.test(token) && !Number.isSafeInteger(Number(token))) {
            throw new Error('unsafe integer token');
        }
    }
    scan();
    return value;
}
const vectors = JSON.parse(readFileSync(process.argv[2], 'utf8'));
for (const {id, raw, canonical, sha256} of vectors.positive) {
    const value = strictParse(raw);
    assert.deepEqual(Buffer.from(canonicalizeBytes(value)), Buffer.from(canonical), id);
    assert.equal(createHash('sha256').update(canonicalizeBytes(value)).digest('hex'), sha256, id);
}
for (const {id, raw} of vectors.rejection) {
    assert.throws(() => canonicalize(strictParse(raw)), undefined, id);
}
const frozen = JSON.parse(readFileSync(process.argv[3], 'utf8'));
for (const row of frozen.vectors) {
    assert.equal(canonicalize(row.unsigned_envelope), row.canonical_jcs_utf8, row.id);
}
"""
    subprocess.run(["node", "--experimental-strip-types", "--input-type=module", "-e", js,
                    str(ROOT / "hilum/sdk/ts/src/jcs.ts"), str(VECTORS),
                    str(ROOT / "hilum/protocol/v1/test-vectors.json")], check=True, timeout=30)


def test_keyed_subject_hash_domain_and_key_version():
    key = bytes(range(16))
    assert keyed_subject_hash(key, "study", "2.25.1") == hmac.digest(
        key, b"hilum-v1.2|v1|study\0" + b"2.25.1", "sha256"
    ).hex()
    assert len({keyed_subject_hash(key, domain, "2.25.1", key_version=version)
                for domain in ("study", "series") for version in ("v1", "v2")}) == 4
    for args in ((b"too-short", "study", "a"), (key, "", "a"), (key, "study", ""), (key, "a\0b", "c")):
        with pytest.raises(ValueError):
            keyed_subject_hash(*args)
    with pytest.raises(ValueError):
        keyed_subject_hash(key, "study", "c", key_version="v1|other")


def _audit_row(vector, seq, previous):
    envelope = vector["signed_envelope"]
    event = {
        "contract_version": "1.1.0", "seq": seq, "prev_hash": previous,
        "event_type": "message_accepted", "thread_id": envelope["thread_id"],
        "created_at": envelope["created_at"],
        "details": {"message_id": envelope["message_id"], "message_sha256": subject_hash(envelope)},
    }
    event["hash"] = subject_hash(event)
    return {"event_json": event, "envelope": envelope}


def test_e2_wire_signatures_and_audit_checkpoint():
    rows = []
    keys = {vector["public_jwk"]["kid"]: vector["public_jwk"] for vector in WIRE}
    previous = GENESIS
    for index, vector in enumerate(WIRE, 1):
        unsigned = vector["unsigned_envelope"]
        assert canonicalize(unsigned) == vector["canonical_jcs_utf8"].encode()
        assert subject_hash(unsigned) == vector["canonical_jcs_sha256"]
        assert verify_envelope(vector["signed_envelope"], vector["public_jwk"]) is vector["valid"]
        if vector["valid"]:
            kid = vector["public_jwk"]["kid"]
            assert sign_envelope(unsigned, private_handle(vector["private_jwk"], kid), kid) == vector["signed_envelope"]
        row = _audit_row(vector, index, previous)
        previous = row["event_json"]["hash"]
        if vector["valid"]:
            rows.append(row)
        else:
            assert verify_audit_chain([*rows, row], public_jwks=keys)["reason"] == "BAD_SIGNATURE"

    checkpoint = {"checkpoint_length": 2, "checkpoint_head_hash": rows[1]["event_json"]["hash"]}
    assert verify_audit_chain(iter(rows), public_jwks=keys, **checkpoint)["ok"]
    assert verify_audit_chain(rows[:1], **checkpoint)["reason"] == "CHECKPOINT_TRUNCATED"
    assert verify_audit_chain(rows, checkpoint_length=2, checkpoint_head_hash=GENESIS)["reason"] == "CHECKPOINT_MISMATCH"
    for key, value, reason in (
        ("seq", True, "SEQUENCE_GAP"), ("prev_hash", "a" * 64, "PREV_HASH_MISMATCH"),
        ("hash", "a" * 64, "AUDIT_HASH_MISMATCH"),
    ):
        tampered = deepcopy(rows)
        tampered[0]["event_json"][key] = value
        assert verify_audit_chain(tampered)["reason"] == reason
    assert verify_audit_chain([row["event_json"] for row in rows])["ok"]


def test_e3_import_boundaries(tmp_path):
    assert check_ast_imports([CORE], BANNED) == []
    modules = ["hilum_core", *[f"hilum_core.{path.stem}" for path in sorted(CORE.glob("*.py"))
                              if path.name != "__init__.py"]]
    assert check_clean_subprocess_imports(modules, BANNED, python_paths=[PACKAGE / "src"]) == []
    foreign = tmp_path / "foreign.py"
    foreign.write_text("from urllib import request\n")
    assert (foreign, 1, "urllib.request") in check_ast_imports([foreign], BANNED)
    assert "urllib.request" in check_clean_subprocess_imports(["foreign"], BANNED, python_paths=[tmp_path])
    assert check_clean_subprocess_imports(
        ["hilum.llm", "hilum.agents.runner"], {"hilum_core"}, python_paths=[ROOT]
    ) == []


@pytest.mark.parametrize(("provider", "url", "profile", "allowed", "hosts", "cidrs", "mtls", "verified", "accept"), [
    ("openai", "https://api.openai.com/v1", None, {"openai"}, "", "", False, False, True),
    ("gemini", "https://generativelanguage.googleapis.com:443", "prod", {"gemini"}, "", "", True, True, True),
    ("anthropic", "https://api.anthropic.com", "prod", {"openai"}, "", "", False, False, False),
    ("openai", "http://api.openai.com:443", "prod", {"openai"}, "", "", False, False, False),
    ("openai", "https://api.openai.com:444", "prod", {"openai"}, "", "", False, False, False),
    ("openai", "https://api.openai.com.evil.test", "test", {"openai"}, "", "", False, False, False),
    ("openai", "https://api.openai.com@evil.test", "test", {"openai"}, "", "", False, False, False),
    ("openai", "https://proxy.example:8443/v1", "prod", {"openai"}, "proxy.example:8443", "", False, False, True),
    ("openai", "http://127.0.0.1:8080", "test", {"openai"}, "127.0.0.1:8080", "", False, False, True),
    ("openai", "http://127.0.0.1:8080", "prod", {"openai"}, "127.0.0.1:8080", "", False, False, False),
    ("openai", "https://api.openai.com", "prod", {"openai"}, "", "", True, False, False),
    ("vllm", "http://model.test", None, {"vllm:remote"}, "", "", False, False, False),
    ("vllm", "http://host.docker.internal:8000", "prod", {"vllm"}, "", "", False, False, False),
    ("vllm", "https://remote.example", "prod", {"vllm:remote"}, "", "", False, False, False),
    ("vllm", "https://remote.example", "prod", {"vllm:remote"}, "remote.example", "", False, False, True),
    ("vllm", "http://model.test", "test", {"vllm"}, "", "", False, False, True),
    ("vllm", "http://host.docker.internal:8000", "demo", {"vllm"}, "", "", False, False, True),
    ("vllm", "http://10.1.2.3:8000", "prod", {"vllm"}, "", "10.0.0.0/8", False, False, False),
    ("vllm", "http://10.1.2.3:8000", "dev", {"vllm"}, "", "", False, False, True),
    ("vllm", "http://[::ffff:192.168.0.2]:8000", "test", {"vllm"}, "", "", False, False, True),
    ("vllm", "https://10.1.2.3:8000", "prod", {"vllm"}, "", "10.0.0.0/8", False, False, True),
    ("ollama", "http://model.example:11434", "production", {"ollama"}, "model.example:11434", "", False, False, False),
    ("ollama", "https://model.example:11434", "production", {"ollama"}, "model.example:11434", "", False, False, True),
    ("ollama", "ftp://127.0.0.1:21", "dev", {"ollama"}, "", "", False, False, False),
    ("ollama", "http://127.0.0.1:11434", "prod", {"ollama"}, "", "", False, False, True),
    ("vllm", "http://127.0.0.1", "test", {"vllm"}, "", "", True, True, False),
    ("mlx", "https://[2001:db8::1]:8443", "prod", {"mlx"}, "", "2001:db8::/32", True, True, True),
    ("openai", "https://192.0.2.2", "prod", {"openai"}, "", "192.0.2.0/24", False, False, True),
    ("openai", "https://proxy.example", "prod", {"openai"}, "", "192.0.2.0/24", False, False, False),
    ("openai", "https://proxy.example", "prod", {"openai"}, "", "malformed", False, False, False),
])
def test_t12_egress_parity(provider, url, profile, allowed, hosts, cidrs, mtls, verified, accept, monkeypatch):
    monkeypatch.delenv("APP_PROFILE", raising=False)
    monkeypatch.delenv("HILUM_EGRESS_MTLS_REQUIRED", raising=False)
    for policy in (egress, acute_egress, patient_egress):
        args = dict(allowlist=allowed, profile=profile, pinned_hosts=hosts, pinned_cidrs=cidrs,
                    mtls_required=mtls, mtls_verified=verified)
        if accept:
            assert policy.check_destination_allowed(provider, url, **args) is None
        else:
            with pytest.raises(policy.EgressDeniedError):
                policy.check_destination_allowed(provider, url, **args)


def test_t12_mtls_environment_cannot_be_overridden(monkeypatch):
    monkeypatch.setenv("HILUM_EGRESS_MTLS_REQUIRED", "1")
    for policy in (egress, acute_egress, patient_egress):
        with pytest.raises(policy.EgressDeniedError, match="verified mTLS"):
            policy.check_destination_allowed("openai", "https://api.openai.com", allowlist={"openai"},
                                             mtls_required=False, mtls_verified=False)


@pytest.mark.parametrize("profile", ["", "prod", "production", "staging", "unknown"])
@pytest.mark.parametrize("url", ["http://model.test", "http://host.docker.internal:11434", "https://remote.example"])
def test_t12_unrecognized_profiles_drop_development_exemptions(profile, url, monkeypatch):
    monkeypatch.setenv("APP_PROFILE", profile)
    monkeypatch.delenv("HILUM_EGRESS_MTLS_REQUIRED", raising=False)
    for policy in (egress, acute_egress, patient_egress):
        with pytest.raises(policy.EgressDeniedError, match="destination"):
            policy.check_destination_allowed("ollama", url, allowlist={"ollama:remote"},
                                             pinned_hosts="", pinned_cidrs="")


@pytest.mark.parametrize("route", ["chat", "responses", "mtls"])
async def test_t12_rejects_before_dispatch(route, monkeypatch):
    for name in ("APP_PROFILE", "LLM_CHAOS_OFFLINE", "LLM_BASE_URL", "HILUM_EGRESS_PINNED_HOSTS",
                 "HILUM_EGRESS_PINNED_CIDRS", "HILUM_EGRESS_MTLS_REQUIRED", "LIVE_LLM_PROVIDER",
                 "HILUM_EGRESS_MTLS_CERT", "HILUM_EGRESS_MTLS_KEY",
                 "HILUM_EGRESS_MTLS_CERT_FILE", "HILUM_EGRESS_MTLS_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai,anthropic")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic")
    monkeypatch.setenv("LLM_OPENAI_API_MODE", route)
    if route == "mtls":
        monkeypatch.setenv("HILUM_EGRESS_MTLS_REQUIRED", "1")
    else:
        monkeypatch.setenv("LLM_BASE_URL", "https://unpinned.example/v1")

    transport_calls = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport_calls.append)) as client:
        client._hilum_mtls_verified = True
        router = LLMRouter(mode="live", http_client=client, chaos_check=lambda: False)
        assert router.provider == "openai"
        request = LLMRequest([Message("user", TEXT)], [ToolSpec("chart", "Synthetic", {"type": "object"})])
        with pytest.raises(acute_egress.EgressDeniedError, match="verified mTLS" if route == "mtls" else "destination"):
            await router.complete(request)
    assert transport_calls == []


@pytest.mark.parametrize("credential_kind", ["valid", "invalid"])
async def test_t12_router_uses_owned_mtls_transport_with_injected_client(credential_kind, tmp_path, monkeypatch):
    for name in ("LLM_BASE_URL", "HILUM_EGRESS_MTLS_CA_FILE", "LLM_CHAOS_OFFLINE",
                 "HILUM_EGRESS_PINNED_HOSTS", "HILUM_EGRESS_PINNED_CIDRS", "LIVE_CALL_BUDGET", "LLM_SPEND_LOG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai")
    monkeypatch.setenv("LLM_OPENAI_API_MODE", "chat")
    monkeypatch.setenv("HILUM_EGRESS_MTLS_REQUIRED", "1")
    cert_file, key_file = tmp_path / "client.pem", tmp_path / "client-key.pem"
    monkeypatch.setenv("HILUM_EGRESS_MTLS_CERT", str(cert_file))
    monkeypatch.setenv("HILUM_EGRESS_MTLS_KEY", str(key_file))
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "synthetic-client")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1)).sign(key, hashes.SHA256()))
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()) if credential_kind == "valid" else b"invalid")
    sent = []

    async def exchange(transport, request):
        sent.append((transport, str(request.url)))
        return httpx.Response(200, json={"choices": [{"message": {"content": "synthetic answer"}}]})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", exchange)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: pytest.fail("plain injected client received an mTLS request")
    )) as client:
        async with LLMRouter(mode="live", http_client=client, chaos_check=lambda: False) as router:
            request = LLMRequest([Message("user", TEXT)], provider="openai", model="gpt-6.1-terra")
            if credential_kind == "invalid":
                with pytest.raises(acute_egress.EgressDeniedError, match="invalid mTLS credentials"):
                    await router.complete(request)
                assert sent == []
            else:
                assert (await router.complete(request)).text == "synthetic answer"
                owned = router._owned_client
                assert acute_egress.verified_mtls_client(owned)
                assert sent == [(owned._transport, "https://api.openai.com/v1/chat/completions")]
        if credential_kind == "valid":
            assert owned.is_closed and not client.is_closed


@pytest.mark.parametrize(("provider", "path"), [
    ("openai", "/chat/completions"), ("anthropic", "/v1/messages"), ("ollama", "/api/chat"),
])
async def test_e6_companion_checks_destination_pin_and_refuses_redirects(provider, path, monkeypatch):
    for name in ("HILUM_EGRESS_MTLS_REQUIRED", "HILUM_EGRESS_PINNED_CIDRS", "LIVE_CALL_BUDGET", "LLM_SPEND_LOG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APP_PROFILE", "production")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai,anthropic,ollama")
    monkeypatch.setenv("LIVE_LLM_PROVIDER", provider)
    monkeypatch.setenv("LIVE_LLM_MODEL", "gpt-6.1-terra")
    monkeypatch.setenv("LLM_SERVICE_TIER", "default")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-anthropic")
    monkeypatch.setenv("OLLAMA_BASE_URL", "https://model.example")
    monkeypatch.setenv("LLM_BASE_URL", "https://model.example")
    monkeypatch.setenv("HILUM_EGRESS_PINNED_HOSTS", "redirect.example")
    calls = []

    def redirect(request):
        calls.append(str(request.url))
        return httpx.Response(307, headers={"Location": "https://redirect.example/"})

    mode = "local" if provider == "ollama" else "live"
    async with httpx.AsyncClient(transport=httpx.MockTransport(redirect), follow_redirects=True) as client:
        refused = await companion.respond("How do I get there?", demo_mode=mode, http_client=client)
        assert refused.llm_calls == 0 and calls == []
        monkeypatch.setenv("HILUM_EGRESS_PINNED_HOSTS", "model.example,redirect.example")
        allowed = await companion.respond("How do I get there?", demo_mode=mode, http_client=client)
    assert allowed.llm_calls == 1 and calls == [f"https://model.example{path}"]
    assert refused.reply == allowed.reply == companion.SAFE_FALLBACKS["default"]


async def test_e6_companion_never_switches_to_anthropic_when_openai_key_is_missing(monkeypatch):
    monkeypatch.setenv("LIVE_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai,anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-anthropic")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("HILUM_EGRESS_MTLS_REQUIRED", raising=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: pytest.fail("patient question was sent to a live provider")
    )) as client:
        result = await companion.respond("How do I get there?", demo_mode="live", http_client=client)
    assert result.llm_calls == 0
    assert result.reply == companion.SAFE_FALLBACKS["default"]


def _closed_object(properties, required=()):
    return {"type": "object", "additionalProperties": False, "properties": properties, "required": list(required)}


def _verbatim_case():
    string = {"type": "string"}
    integer = {"type": "integer"}
    span = _closed_object(
        {"unit_id": string, "raw_start": integer, "raw_end": integer, "text": string, "sha256": string},
        ("unit_id", "raw_start", "raw_end", "text", "sha256"),
    )
    image = _closed_object({"study_uid": string, "series_uid": string, "sop_uid": string, "frame": integer},
                           ("study_uid",))
    guideline = _closed_object({"guideline_id": string, "version": string}, ("guideline_id", "version"))
    schema = _closed_object({
        "text": string,
        "verbatim_spans": {"type": "array", "items": span},
        "dicom_refs": {"type": "array", "items": image},
        "fhir_refs": {"type": "array", "items": string},
        "guideline_refs": {"type": "array", "items": guideline},
    }, ("text",))
    source = f"**{TEXT}**"
    subject = {"case": "synthetic", "version": 3}
    payload = {
        "text": TEXT,
        "verbatim_spans": [{"unit_id": "synthetic-report", "raw_start": 2, "raw_end": len(source) - 2,
                            "text": TEXT, "sha256": hashlib.sha256(TEXT.encode()).hexdigest()}],
        "dicom_refs": [dict(zip(("study_uid", "series_uid", "sop_uid", "frame"), DICOM, strict=True))],
        "fhir_refs": [FHIR_REF],
        "guideline_refs": [{"guideline_id": GUIDELINE[0], "version": GUIDELINE[1]}],
    }
    context = V1V9Context(
        "confirmed", "single", subject, subject_hash(subject),
        source_units={"synthetic-report": source}, case_dicom_index=frozenset({DICOM}),
        fhir_versions={FHIR_REF: {"resourceType": "Observation", "id": "synthetic",
                                 "meta": {"versionId": "2"}, "status": "final"}},
        guideline_registry=frozenset({GUIDELINE}), schema=schema,
        pre_gate_verified_text=TEXT, signed_text=TEXT,
    )
    return payload, context


def test_t9_all_verbatim_checks_pass():
    payload, context = _verbatim_case()
    result = verify_v1_v9(payload, context, required_checks={"V6", "V7"})
    assert result.ok and not result.failed_checks
    assert result.cited_refs == (payload["dicom_refs"][0], FHIR_REF, payload["guideline_refs"][0])
    assert verify_v1_v9(payload, replace(context, identity_status="matched", episode_status="ambiguous",
                                        slot_mode="unconfirmed_episode_verdict")).ok


@pytest.mark.parametrize(("check", "updates"), [
    ("V1", {"identity_status": "ambiguous"}),
    ("V1", {"identity_revoked": True}),
    ("V1", {"case_withdrawn": True}),
    ("V2", {"episode_status": "ambiguous"}),
    ("V3", {"subject": {"case": "synthetic", "version": 4}}),
    ("V4", {"source_units": {}}),
    ("V4", {"source_units": {"synthetic-report": f"**{TEXT[:-1]}!**"}}),
    ("V5", {"case_dicom_index": frozenset({(*DICOM[:3], 2)})}),
    ("V6", {"fhir_versions": {FHIR_REF: {"meta": {"versionId": "3"}}}}),
    ("V6", {"fhir_versions": {FHIR_REF: {"status": "entered-in-error"}}}),
    ("V7", {"guideline_registry": frozenset({(GUIDELINE[0], "2")})}),
    ("V8", {"schema": {"type": "object"}}),
    ("V9", {"verbatim_mode": False}),
    ("V9", {"signed_text": TEXT.replace("—", "-")}),
])
def test_t9_each_verbatim_check_fails_closed(check, updates):
    payload, context = _verbatim_case()
    result = verify_v1_v9(payload, replace(context, **updates))
    assert not result.ok and result.failed_checks == (check,) and not result.cited_refs


@pytest.mark.parametrize(("field", "value"), [("raw_start", -1), ("raw_start", True), ("raw_end", 700),
                                               ("sha256", "0" * 64), ("text", TEXT + " ")])
def test_t9_span_offsets_text_and_digest(field, value):
    payload, context = _verbatim_case()
    payload["verbatim_spans"][0][field] = value
    result = verify_v1_v9(payload, context)
    assert not result.ok and "V4" in result.failed_checks


@pytest.mark.parametrize(("check", "field"), [("V6", "fhir_refs"), ("V7", "guideline_refs")])
def test_t9_slot_required_citations(check, field):
    payload, context = _verbatim_case()
    del payload[field]
    assert verify_v1_v9(payload, context).ok
    assert verify_v1_v9(payload, context, required_checks={check}).failed_checks == (check,)


def test_t9_rejects_generated_prose_outside_closed_schema():
    payload, context = _verbatim_case()
    payload["commentary"] = "extra generated prose"
    assert verify_v1_v9(payload, context).failed_checks == ("V8", "V9")
    del payload["commentary"]
    open_nested = deepcopy(context.schema)
    open_nested["properties"]["verbatim_spans"]["items"]["additionalProperties"] = True
    assert verify_v1_v9(payload, replace(context, schema=open_nested)).failed_checks == ("V8",)
    payload["text"] = "different signed text"
    assert verify_v1_v9(payload, context).failed_checks == ("V9",)


@pytest.mark.parametrize("name", V1_2_FILES)
def test_packaged_v1_2_schema_matches_protocol_bytes(name):
    assert (SCHEMAS / name).read_bytes() == (ROOT / "hilum/protocol/v1_2" / name).read_bytes()


def _wire_case(message_type, body):
    envelope = {**deepcopy(WIRE[2]["unsigned_envelope"]), "contract_version": "1.2.0",
                "type": message_type, "body": body}
    evidence.validator("unsigned_envelope", version="1.2.0").validate(envelope)
    schema = json.loads((SCHEMAS / "thread-message.schema.json").read_bytes())
    definitions = schema["$defs"]
    body_schema = definitions["answer"]["oneOf"][-1] if message_type == "answer" else definitions[message_type]
    _, context = _verbatim_case()
    return replace(context, schema={**body_schema, "$id": schema["$id"], "$defs": definitions})


@pytest.mark.parametrize(("citation", "pin"), [
    ("acr-incidental-adrenal-v1", "acr-incidental-adrenal-v1"),
    ("acr-incidental-adrenal@1.0", ("acr-incidental-adrenal", "1.0")),
])
def test_t9_wire_answer_requires_case_images_and_pinned_guidelines(citation, pin):
    _, series, sop, frame = DICOM
    image = {"sop_instance_uid": sop, "series_instance_uid": series, "frame": frame}
    body = {"answered_by": "agent_proposed", "text": TEXT, "imaging_refs": [image], "guideline_refs": [citation]}
    context = replace(_wire_case("answer", body), guideline_registry=frozenset({pin}))
    result = verify_v1_v9(body, context)
    assert result.ok and result.cited_refs == (image, citation)
    assert verify_v1_v9(body, replace(context, case_dicom_index=frozenset())).failed_checks == ("V5",)
    assert verify_v1_v9(body, replace(context, guideline_registry=frozenset())).failed_checks == ("V7",)
    image["series_instance_uid"] = "2.25.99"
    assert verify_v1_v9(body, context).failed_checks == ("V5",)
    del image["series_instance_uid"]
    assert verify_v1_v9(body, context).ok
    image["frame"] += 1
    assert verify_v1_v9(body, context).failed_checks == ("V5",)


@pytest.mark.parametrize(("message_type", "body"), [
    ("answer", {"answered_by": "agent_proposed", "text": TEXT,
                "context_items": [{"text": "LLM INVENTED: start chemo now", "fhir_refs": []}]}),
    ("proposal", {"proposal_type": "synthetic", "summary": TEXT, "details": "LLM INVENTED: start chemo now"}),
    ("proposal", {"proposal_type": "synthetic", "summary": TEXT, "details": {"extra": "LLM INVENTED: start chemo now"}}),
    ("proposal", {"proposal_type": "synthetic", "summary": TEXT, "details": TEXT, "barriers": ["unchecked"]}),
])
def test_t9_wire_body_rejects_unverified_nested_prose(message_type, body):
    context = _wire_case(message_type, body)
    assert verify_v1_v9(body, context).failed_checks == ("V9",)


def test_t9_recursively_accepts_only_approved_bytes_and_valid_span_text():
    payload, context = _verbatim_case()
    nested = {"type": "array", "items": _closed_object({"note": {"type": "string"}})}
    schema = deepcopy(context.schema)
    schema["properties"]["details"] = _closed_object({"nested": nested, "explanation": {"type": "string"}})
    payload["details"] = {"nested": [{"note": "Café"}], "explanation": "Synthetic approved text"}
    context = replace(context, schema=schema, pre_gate_verified_text=None, signed_text=None,
                      verified_text="Café", verified_texts=("Synthetic approved text",))
    assert verify_v1_v9(payload, context).ok
    payload["details"]["nested"][0]["note"] = "Cafe\u0301"
    assert verify_v1_v9(payload, context).failed_checks == ("V9",)
    payload["details"]["nested"][0]["note"] = "Café"
    payload["verbatim_spans"][0]["sha256"] = "0" * 64
    assert verify_v1_v9(payload, context).failed_checks == ("V4", "V9")


@pytest.mark.parametrize("resource", [
    {},
    {"resourceType": "Observation", "id": "synthetic", "version_id": "2"},
    {"resourceType": "Observation", "id": "synthetic", "meta": {"versionId": ""}},
    {"resourceType": "Observation", "id": "synthetic", "meta": {"versionId": "2"},
     "verificationStatus": {"coding": [{"code": "refuted"}]}},
])
def test_t9_fhir_citation_requires_authoritative_identity_version_and_status(resource):
    payload, context = _verbatim_case()
    assert verify_v1_v9(payload, replace(context, fhir_versions={FHIR_REF: resource})).failed_checks == ("V6",)


def _gate_and_draft(version, *, thread_reader=None, fhir_verifier=None):
    vector = WIRE[2]
    key = vector["private_jwk"]
    traces = AgentTraceRecorder(db_url=None)
    wire = vector["unsigned_envelope"]
    payload, context = _verbatim_case()
    if version == "1.2.0":
        board, appearance = "1" * 64, "2" * 64
        tb_subject = {"board_ref_hash": board, "appearance_ref_hash": appearance, "manifest_revision": 1}
        context = replace(context, subject=tb_subject, expected_subject_hash=subject_hash(tb_subject))
        default_projection = {
            "thread_id": wire["thread_id"],
            "contract_version": "1.2.0",
            "thread_kind": "tb_case_appearance",
            "subject": {"board_ref_hash": board, "appearance_ref_hash": appearance},
            "manifest_revision": 1,
        }
    else:
        acute_subject = {"patient_ref": "Patient/syn-case-1", "accession": "SYN-ACC-001"}
        context = replace(context, subject=acute_subject, expected_subject_hash=subject_hash(acute_subject))
        default_projection = {
            "thread_id": wire["thread_id"],
            "contract_version": "1.1.0",
            "patient_ref": "Patient/syn-case-1",
            "accession": "SYN-ACC-001",
            "category": 2,
            "scenario_id": "synthetic",
        }
    if thread_reader is None:
        def thread_reader(tid):
            return deepcopy(default_projection)
    if fhir_verifier is None:
        live_fhir = deepcopy(context.fhir_versions)
        for ref, resource in list(live_fhir.items()):
            if "/_history/" in ref:
                live_fhir.setdefault(ref.partition("/_history/")[0], deepcopy(resource))

        def fhir_verifier(ref):
            return deepcopy(live_fhir[ref])
    gate = runner.ClinicalGroundingGate(key, key["kid"], verbatim_mode=True, contract_version=version,
                                        trace_recorder=traces, chaos_check=lambda: False,
                                        fhir_verifier=fhir_verifier, thread_reader=thread_reader)
    body = {"answered_by": "agent_proposed", "text": TEXT, "context_items": [{"fhir_refs": [FHIR_REF]}]}
    draft = UnsignedTurnDraft("answer", body, {"scope": "clinical_only"}, [FHIR_REF], [], [], None, [],
                              wire["in_reply_to"], "synthetic", "synthetic", "native")
    params = {key: wire[key] for key in ("thread_id", "sender", "authn", "sequence", "nonce", "created_at")}
    draft_schema = _closed_object({
        "answered_by": {"const": "agent_proposed"}, "text": {"type": "string"},
        "context_items": {"type": "array", "items": _closed_object(
            {"fhir_refs": {"type": "array", "items": {"type": "string"}}}, ("fhir_refs",)
        )},
    }, ("answered_by", "text", "context_items"))
    return gate, draft, params, replace(context, schema=draft_schema, verbatim_spans=tuple(payload["verbatim_spans"]))


@pytest.mark.parametrize("version", ["1.1.0", "1.2.0"])
async def test_t9_gate_signs_verbatim_wire_and_binds_receipt(version, tmp_path, monkeypatch):
    if version == "1.2.0" and not evidence._PROTOCOL.with_name("v1_2").is_dir():
        # PR-8 can run independently of the contract owner's branch.
        v1, v1_2 = tmp_path / "v1", tmp_path / "v1_2"
        v1_2.mkdir()
        for name in ("common.schema.json", "thread-message.schema.json"):
            schema = (evidence._PROTOCOL / name).read_text()
            (v1_2 / name).write_text(schema.replace("/v1/", "/v1_2/").replace('"1.1.0"', '"1.2.0"'))
        monkeypatch.setattr(evidence, "_PROTOCOL", v1)
    evidence.validator.cache_clear()
    gate, draft, params, context = _gate_and_draft(version)

    def unexpected_sanitizer(*_args):
        pytest.fail("verbatim gate called the acute prose sanitizer")

    monkeypatch.setattr(runner, "sanitize_agent_prose", unexpected_sanitizer)
    try:
        result = await gate.verify_and_sign(draft, **params, v1_v9_context=context)
        assert result.unlocked and result.signed_envelope["body"]["text"].encode() == TEXT.encode()
        assert result.signed_envelope["contract_version"] == version
        assert "provenance" not in result.signed_envelope and "draft_provenance" not in result.signed_envelope
        assert verify_envelope(result.signed_envelope, WIRE[2]["public_jwk"])
        receipt, = await gate.traces.list_for_thread(params["thread_id"])
        assert receipt.status == "UNLOCKED" and receipt.message_id == result.signed_envelope["message_id"]
        assert result.signed_envelope["idempotency_key"] == derive_trace_idempotency_key(
            [receipt.tool_result_sha256], draft.trigger_id
        )
    finally:
        evidence.validator.cache_clear()


async def test_t9_gate_refuses_missing_context_before_chaos_or_signing(monkeypatch):
    gate, draft, params, _ = _gate_and_draft("1.1.0")

    def unexpected(*_args):
        pytest.fail("missing verbatim context reached downstream gate work")

    gate.chaos_check = unexpected
    monkeypatch.setattr(runner, "sign_envelope", unexpected)
    result = await gate.verify_and_sign(draft, **params)
    assert not result.unlocked and result.signed_envelope is None
    receipt, = await gate.traces.list_for_thread(params["thread_id"])
    assert receipt.status == "REFUSED" and receipt.message_id is None


async def test_t9_gate_detects_post_verify_rewrite(monkeypatch):
    gate, draft, params, context = _gate_and_draft("1.1.0")
    validator = evidence.validator("unsigned_envelope")

    class RewritingValidator:
        def validate(self, unsigned):
            validator.validate(unsigned)
            unsigned["body"]["text"] = unsigned["body"]["text"].replace("CT/MRI", "CT")

    monkeypatch.setattr(runner, "validator", lambda *args, **kwargs: RewritingValidator())
    result = await gate.verify_and_sign(draft, **params, v1_v9_context=context)
    assert not result.unlocked and result.signed_envelope is None
    assert [row.status for row in await gate.traces.list_for_thread(params["thread_id"])] == ["REFUSED"]


async def test_t9_gate_binds_destination_thread_and_rejects_wrong_thread_or_stale_revision():
    # Missing thread_reader fails closed before signing.
    gate_no_reader = runner.ClinicalGroundingGate(
        WIRE[2]["private_jwk"], WIRE[2]["private_jwk"]["kid"],
        verbatim_mode=True, contract_version="1.2.0",
        trace_recorder=AgentTraceRecorder(db_url=None), chaos_check=lambda: False,
    )
    _, draft, params, context = _gate_and_draft("1.2.0")
    res_missing = await gate_no_reader.verify_and_sign(draft, **params, v1_v9_context=context)
    assert not res_missing.unlocked and res_missing.signed_envelope is None

    # Wrong destination thread (subject belongs to Thread A, destination is Thread B) is REFUSED.
    board, app_a, app_b = "1" * 64, "2" * 64, "3" * 64
    tb_subject_a = {"board_ref_hash": board, "appearance_ref_hash": app_a, "manifest_revision": 1}
    tb_context_a = replace(context, subject=tb_subject_a, expected_subject_hash=subject_hash(tb_subject_a))

    async def reader_other_thread(tid):
        return {
            "thread_id": tid, "thread_kind": "tb_case_appearance",
            "subject": {"board_ref_hash": board, "appearance_ref_hash": app_b}, "manifest_revision": 1,
        }

    gate_wrong_thread, draft, params, _ = _gate_and_draft("1.2.0", thread_reader=reader_other_thread)
    res_wrong = await gate_wrong_thread.verify_and_sign(draft, **params, v1_v9_context=tb_context_a)
    assert not res_wrong.unlocked and res_wrong.signed_envelope is None

    # Stale manifest_revision (context at rev 1, destination thread at rev 2) is REFUSED.
    async def reader_stale_rev(tid):
        return {
            "thread_id": tid, "thread_kind": "tb_case_appearance",
            "subject": {"board_ref_hash": board, "appearance_ref_hash": app_a}, "manifest_revision": 2,
        }

    gate_stale, draft, params, _ = _gate_and_draft("1.2.0", thread_reader=reader_stale_rev)
    res_stale = await gate_stale.verify_and_sign(draft, **params, v1_v9_context=tb_context_a)
    assert not res_stale.unlocked and res_stale.signed_envelope is None

    # Matching destination TB thread & manifest_revision unlocks and signs.
    async def reader_match(tid):
        return {
            "thread_id": tid, "thread_kind": "tb_case_appearance",
            "subject": {"board_ref_hash": board, "appearance_ref_hash": app_a}, "manifest_revision": 1,
        }

    gate_ok, draft, params, _ = _gate_and_draft("1.2.0", thread_reader=reader_match)
    res_ok = await gate_ok.verify_and_sign(draft, **params, v1_v9_context=tb_context_a)
    assert res_ok.unlocked and res_ok.signed_envelope is not None

    # Stale cached FHIR Observation: historical version 2 is still 'final',
    # while current unversioned Observation (version 3) was invalidated to 'entered-in-error' -> REFUSED.
    async def later_version_invalidated_fhir(ref):
        if ref == FHIR_REF:
            return {
                "resourceType": "Observation", "id": "synthetic",
                "meta": {"versionId": "2"}, "status": "final",
            }
        return {
            "resourceType": "Observation", "id": "synthetic",
            "meta": {"versionId": "3"}, "status": "entered-in-error",
        }

    gate_stale_fhir, draft, params, _ = _gate_and_draft(
        "1.2.0", thread_reader=reader_match, fhir_verifier=later_version_invalidated_fhir,
    )
    res_stale_fhir = await gate_stale_fhir.verify_and_sign(draft, **params, v1_v9_context=tb_context_a)
    assert not res_stale_fhir.unlocked and res_stale_fhir.signed_envelope is None

    # Order draft top-level fhir_draft_ref (even if omitted from draft.cited_fhir_refs)
    # must be validated against live FHIR and recorded in the gate receipt.
    draft_ref = "ServiceRequest/syn-sr-1"
    order_body = {
        "order_key": "sr-1", "resource_type": "ServiceRequest", "fhir_draft_ref": draft_ref,
        "code": "CT_CHEST", "system": "http://loinc.org", "display": "CT Chest",
        "priority": "routine", "intent": "proposal", "status": "draft", "cautions": [],
    }
    order_schema = _closed_object(
        {
            "order_key": {"const": "sr-1"}, "resource_type": {"const": "ServiceRequest"},
            "fhir_draft_ref": {"const": draft_ref}, "code": {"const": "CT_CHEST"},
            "system": {"const": "http://loinc.org"}, "display": {"const": "CT Chest"},
            "priority": {"const": "routine"}, "intent": {"const": "proposal"},
            "status": {"const": "draft"}, "cautions": {"type": "array", "maxItems": 0},
        },
        ("order_key", "resource_type", "fhir_draft_ref", "code", "system", "display",
         "priority", "intent", "status", "cautions"),
    )
    order_draft = UnsignedTurnDraft(
        "order_draft", order_body, {"scope": "clinical_only"}, [], [], [], None, [],
        draft.trigger_id, "synthetic", "synthetic", "native",
    )
    order_ctx = replace(tb_context_a, schema=order_schema, verbatim_spans=(), fhir_versions={})

    async def bad_order_fhir(ref):
        return {"resourceType": "ServiceRequest", "id": "syn-sr-1", "meta": {"versionId": "1"}, "status": "entered-in-error"}

    gate_bad_order, _, _, _ = _gate_and_draft("1.2.0", thread_reader=reader_match, fhir_verifier=bad_order_fhir)
    res_bad_order = await gate_bad_order.verify_and_sign(order_draft, **params, v1_v9_context=order_ctx)
    assert not res_bad_order.unlocked and res_bad_order.signed_envelope is None

    async def good_order_fhir(ref):
        return {"resourceType": "ServiceRequest", "id": "syn-sr-1", "meta": {"versionId": "1"}, "status": "draft"}

    gate_good_order, _, _, _ = _gate_and_draft("1.2.0", thread_reader=reader_match, fhir_verifier=good_order_fhir)
    res_good_order = await gate_good_order.verify_and_sign(order_draft, **params, v1_v9_context=order_ctx)
    assert res_good_order.unlocked and res_good_order.signed_envelope is not None
    order_receipt, = await gate_good_order.traces.list_for_thread(params["thread_id"])
    assert order_receipt.status == "UNLOCKED" and f"{draft_ref}/_history/1" in order_receipt.cited_refs

    # Order draft that also lists its verified fhir_draft_ref in cited_fhir_refs unlocks with versioned receipt.
    gate_cited_order, _, _, _ = _gate_and_draft("1.2.0", thread_reader=reader_match, fhir_verifier=good_order_fhir)
    res_cited_order = await gate_cited_order.verify_and_sign(
        replace(order_draft, cited_fhir_refs=[draft_ref]), **params, v1_v9_context=order_ctx,
    )
    assert res_cited_order.unlocked and res_cited_order.signed_envelope is not None
    cited_order_receipt, = await gate_cited_order.traces.list_for_thread(params["thread_id"])
    assert cited_order_receipt.status == "UNLOCKED" and cited_order_receipt.cited_refs == [f"{draft_ref}/_history/1"]

    # Unmentioned / unversioned draft.cited_fhir_refs still fails with unbound verbatim citation.
    unbound_draft = replace(draft, cited_fhir_refs=[FHIR_REF, "Observation/synthetic"])
    res_unbound = await gate_ok.verify_and_sign(unbound_draft, **params, v1_v9_context=tb_context_a)
    assert not res_unbound.unlocked and res_unbound.signed_envelope is None

    # Ordinary body citation using unversioned Observation/synthetic records resolved /_history/2 in receipt.
    unver_body = {"answered_by": "agent_proposed", "text": TEXT, "context_items": [{"fhir_refs": ["Observation/synthetic"]}]}
    unver_draft = replace(draft, body=unver_body, cited_fhir_refs=["Observation/synthetic"])
    gate_unver, _, _, _ = _gate_and_draft("1.2.0", thread_reader=reader_match)
    res_unver = await gate_unver.verify_and_sign(unver_draft, **params, v1_v9_context=tb_context_a)
    assert res_unver.unlocked and res_unver.signed_envelope is not None
    unver_receipt, = await gate_unver.traces.list_for_thread(params["thread_id"])
    assert unver_receipt.status == "UNLOCKED" and unver_receipt.cited_refs == ["Observation/synthetic/_history/2"]

    # Proposal carrying its only FHIR citation in details.fhir_draft_ref or details.fhir_version_ref
    # is re-fetched (refusing invalidated current resource) and recorded versioned in receipt.
    for detail_key in ("fhir_draft_ref", "fhir_version_ref"):
        prop_ref = "Observation/synthetic/_history/2" if detail_key == "fhir_version_ref" else draft_ref
        prop_body = {"proposal_type": "order_prep", "summary": "ok", "details": {detail_key: prop_ref}}
        prop_schema = _closed_object(
            {
                "proposal_type": {"const": "order_prep"}, "summary": {"const": "ok"},
                "details": _closed_object({detail_key: {"const": prop_ref}}, (detail_key,)),
            },
            ("proposal_type", "summary", "details"),
        )
        prop_draft = UnsignedTurnDraft(
            "proposal", prop_body, {"scope": "clinical_only"}, [], [], [], None, [],
            draft.trigger_id, "synthetic", "synthetic", "native",
        )
        prop_ctx = replace(tb_context_a, schema=prop_schema, verbatim_spans=(), verified_text="ok", fhir_versions={})
        bad_verifier = later_version_invalidated_fhir if detail_key == "fhir_version_ref" else bad_order_fhir
        gate_bad_prop, _, _, _ = _gate_and_draft("1.2.0", thread_reader=reader_match, fhir_verifier=bad_verifier)
        res_bad_prop = await gate_bad_prop.verify_and_sign(prop_draft, **params, v1_v9_context=prop_ctx)
        assert not res_bad_prop.unlocked and res_bad_prop.signed_envelope is None

        good_verifier = (None if detail_key == "fhir_version_ref" else good_order_fhir)
        gate_good_prop, _, _, _ = _gate_and_draft("1.2.0", thread_reader=reader_match, fhir_verifier=good_verifier)
        res_good_prop = await gate_good_prop.verify_and_sign(prop_draft, **params, v1_v9_context=prop_ctx)
        assert res_good_prop.unlocked and res_good_prop.signed_envelope is not None
        prop_receipt, = await gate_good_prop.traces.list_for_thread(params["thread_id"])
        expected_rec = prop_ref if "/_history/" in prop_ref else f"{prop_ref}/_history/1"
        assert prop_receipt.status == "UNLOCKED" and expected_rec in prop_receipt.cited_refs

    # Genuine v1.1 acute relay projection (patient_ref + accession, no 'subject' key) unlocks when matching and refuses mismatch.
    gate_v11, draft_v11, params_v11, ctx_v11 = _gate_and_draft("1.1.0")
    res_v11 = await gate_v11.verify_and_sign(draft_v11, **params_v11, v1_v9_context=ctx_v11)
    assert res_v11.unlocked and res_v11.signed_envelope is not None

    bad_acute_sub = {"patient_ref": "Patient/other", "accession": "SYN-ACC-001"}
    res_v11_bad = await gate_v11.verify_and_sign(
        draft_v11, **params_v11,
        v1_v9_context=replace(ctx_v11, subject=bad_acute_sub, expected_subject_hash=subject_hash(bad_acute_sub)),
    )
    assert not res_v11_bad.unlocked and res_v11_bad.signed_envelope is None


def _cassette(directory, request, response):
    raw = canonicalize({
        "cassette_name": request.cassette_name,
        "exchanges": {request_sha256(request): {
            "request_sha256": request_sha256(request), "response": asdict(response),
        }},
    })
    relative = Path("cassettes") / f"{request.cassette_name}.json"
    path = directory / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    manifest = canonicalize({"cassettes": [{"path": relative.as_posix(), "sha256": hashlib.sha256(raw).hexdigest()}]})
    (directory / "manifest.json").write_bytes(manifest)
    return path, hashlib.sha256(manifest).hexdigest()


@pytest.mark.parametrize("marker", [
    {"DATA_B64": "synthetic"}, {"InlineBinary": "synthetic"}, {"7FE00010": "synthetic"},
    {"bulkDATAuri": "synthetic"}, {"PIXEL_DATA": "synthetic"}, {"image_b64": "synthetic"},
    "iVBORw0KGgoAAA", "/9j/4AAQAAA", "UklGRiIA", "Qk0OAAAA", "data:image/bmp",
    "R0lGODlh", "data:application/dicom;base64,synthetic", "RElDTQ==", "A" * 172 + "RElDTQ",
    base64.b64encode(b"BM\xc0\x00\x00\x00").decode(),
    base64.b64encode(b"DICM\x80\x00").decode(),
    base64.b64encode(bytes(128) + b"DICM").decode(),
    '{"InLiNeBiNaRy": "synthetic"}',
])
def test_e6_replay_rejects_nested_pixel_markers_on_read_and_write(marker, tmp_path, monkeypatch):
    monkeypatch.setenv("TBPREP_SYNTHETIC_ONLY", "1")
    monkeypatch.setenv("APP_PROFILE", "test")
    request = LLMRequest([Message("user", "synthetic lookup")], cassette_name="tb-synthetic")
    response = LLMResponse("synthetic answer", [], "synthetic", "fixture", 0, {"nested": [marker]})
    _, pinned = _cassette(tmp_path, request, response)
    policy = {"expected_manifest_sha256": pinned, "allowed_fixtures": frozenset({request.cassette_name})}
    for store, exception in (
        (StrictReplayStore(tmp_path, **policy), CoreReplayMissError),
        (ReplayStore(tmp_path, strict=True, **policy), ReplayMissError),
        (ReplayStore(tmp_path), ReplayMissError),
    ):
        with pytest.raises(exception) as error:
            store.replay(request)
        assert "pixel" in str(error.value.__cause__)
        with pytest.raises(ValueError, match="pixel"):
            store.record(request, response)


@pytest.mark.parametrize("acute", [False, True])
async def test_e6_strict_replay_refuses_untrusted_assets(acute, tmp_path, monkeypatch):
    request = LLMRequest([Message("user", "synthetic lookup")], cassette_name="tb-synthetic")
    response = LLMResponse("synthetic answer", [], "synthetic", "fixture", 0, {})
    path, pinned = _cassette(tmp_path, request, response)
    assert core_request_sha256(request) == request_sha256(request)
    exception = ReplayMissError if acute else CoreReplayMissError

    def open_store(digest=pinned, allow=frozenset({request.cassette_name}), directory=tmp_path):
        if acute:
            return ReplayStore(directory, strict=True, expected_manifest_sha256=digest, allowed_fixtures=allow)
        return StrictReplayStore(directory, expected_manifest_sha256=digest, allowed_fixtures=allow)

    monkeypatch.delenv("TBPREP_SYNTHETIC_ONLY", raising=False)
    with pytest.raises(exception, match="SYNTHETIC_ONLY"):
        open_store()
    monkeypatch.setenv("TBPREP_SYNTHETIC_ONLY", "1")
    with pytest.raises(exception, match="manifest"):
        open_store(digest=None)
    with pytest.raises(exception, match="manifest"):
        open_store(directory=tmp_path / "missing")
    with pytest.raises(exception, match="manifest"):
        open_store(digest="0" * 64)
    with pytest.raises(exception, match="fixture"):
        open_store(allow=frozenset()).replay(request)
    store = open_store()
    replayed = store.replay(request)
    if acute:
        assert replayed.text == response.text and replayed.from_replay
    else:
        assert replayed["text"] == response.text and replayed["from_replay"]
    router = LLMRouter(mode="replay", replay_store=store, chaos_check=lambda: False)
    assert (await router.complete(request)).from_replay

    pixel_response = replace(response, usage={"nested": {"data_b64": "synthetic-pixel-marker"}})
    with pytest.raises(ValueError, match="pixel"):
        store.record(request, pixel_response)
    with pytest.raises(exception, match="recording"):
        store.record(request, response)

    valid_bytes = path.read_bytes()
    unverified_path = tmp_path / "same-cassette.json"
    path.rename(unverified_path)
    path.symlink_to(unverified_path)
    with pytest.raises(exception, match="cassette"):
        store.replay(request)
    path.unlink()
    unverified_path.rename(path)
    assert path.read_bytes() == valid_bytes

    manifest = tmp_path / "manifest.json"
    alternate_manifest = tmp_path / "same-manifest.json"
    manifest.rename(alternate_manifest)
    manifest.symlink_to(alternate_manifest)
    with pytest.raises(exception, match="manifest"):
        open_store()
    manifest.unlink()
    alternate_manifest.rename(manifest)

    _, pixels_pinned = _cassette(tmp_path, request, pixel_response)
    with pytest.raises(exception, match="manifest"):
        store.replay(request)
    with pytest.raises(exception, match="cassette") as error:
        open_store(digest=pixels_pinned).replay(request)
    assert "pixel" in str(error.value.__cause__)
    monkeypatch.delenv("TBPREP_SYNTHETIC_ONLY")
    with pytest.raises(exception, match="SYNTHETIC_ONLY"):
        store.replay(request)


async def test_zero_daemon_arsenal_policy_matches_pr7(tmp_path):
    path = tmp_path / "synthetic.yaml"
    path.write_text("role_id: synthetic\nallowed_tools: [lookup, denied]\nforbidden_tools: [denied]\n")
    expected = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="digest mismatch"):
        ArsenalToolRegistry.from_arsenal(path, expected_sha256="0" * 64)
    recorded = []
    registry = ArsenalToolRegistry.from_arsenal("synthetic", arsenal_dir=tmp_path, audit_hook=recorded.append,
                                                expected_sha256=expected)

    async def lookup(args):
        return {"result": args}

    spec = ToolSpec("lookup", "Synthetic lookup", _closed_object({}))
    registry.register(spec, lookup, peer=True)
    with pytest.raises(PermissionError):
        registry.register(replace(spec, name="denied"), lookup)
    assert registry.specs == [spec] and registry.is_peer("lookup")
    assert await registry.call(ToolCall("1", "lookup", {}), peer_permitted=False) == {"error": "TOOL_NOT_PERMITTED"}
    assert await registry.call(ToolCall("2", "lookup", {"extra": 1})) == {"error": "INVALID_TOOL_ARGUMENTS"}
    assert await registry.call(ToolCall("3", "lookup", {})) == {"result": {}}
    assert [event["reason"] for event in recorded] == ["FORBIDDEN_TOOL", "PEER_NOT_PERMITTED"]


def test_t12_isolated_wheel_metadata_and_imports(tmp_path):
    source = tmp_path / "source"
    shutil.copytree(PACKAGE, source, ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", "build", "dist"))
    isolated = tmp_path / "isolated"
    venv.EnvBuilder(with_pip=True).create(isolated)
    python = isolated / "bin/python"
    out = tmp_path / "wheels"
    env = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PIP_NO_BUILD_ISOLATION"}}
    build = subprocess.run([str(python), "-I", "-m", "pip", "wheel", "--no-deps", "--no-cache-dir",
                            "--disable-pip-version-check", "--wheel-dir", str(out), str(source)],
                           env=env, cwd=tmp_path, text=True, capture_output=True, timeout=90)
    assert build.returncode == 0, build.stdout + build.stderr
    wheel, = out.glob("hilum_core-1.2.0-*.whl")
    with ZipFile(wheel) as archive:
        metadata = BytesParser().parsebytes(archive.read("hilum_core-1.2.0.dist-info/METADATA"))
        assert metadata["Name"] == "hilum-core"
        assert metadata["Version"] == "1.2.0"
        assert metadata["Requires-Python"] == ">=3.12"
        assert set(metadata.get_all("Requires-Dist")) == {
            "cryptography>=43.0", "jsonschema>=4.23", "pyyaml>=6.0.2", "referencing>=0.35",
        }
        assert archive.read("hilum_core/vectors/jcs_vectors.json") == VECTORS.read_bytes()
        for name in V1_2_FILES:
            assert archive.read(f"hilum_core/schemas/v1_2/{name}") == (SCHEMAS / name).read_bytes()
        assert all(name.startswith(("hilum_core/", "hilum_core-1.2.0.dist-info/")) for name in archive.namelist())
    assert check_clean_subprocess_imports(["hilum_core.grounding", "hilum_core.tool_policy", "hilum_core.replay"],
                                          BANNED, python_paths=[wheel], cwd=tmp_path) == []


@pytest.mark.parametrize("first_response", ["switch to /v1/responses", "tier unavailable"])
async def test_t12_rechecks_exact_destination_on_retry(first_response, monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "prod")
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "openai,anthropic")
    monkeypatch.setenv("HILUM_EGRESS_PINNED_HOSTS", "proxy.example")
    monkeypatch.setenv("LLM_BASE_URL", "https://proxy.example/v1")
    monkeypatch.setenv("LLM_OPENAI_API_MODE", "chat")
    monkeypatch.delenv("HILUM_EGRESS_MTLS_REQUIRED", raising=False)
    monkeypatch.delenv("HILUM_EGRESS_PINNED_CIDRS", raising=False)
    monkeypatch.delenv("LLM_CHAOS_OFFLINE", raising=False)
    attempts = []

    def revoke_pin(request):
        attempts.append(str(request.url))
        monkeypatch.delenv("HILUM_EGRESS_PINNED_HOSTS")
        return httpx.Response(400, text=first_response)

    async with httpx.AsyncClient(transport=httpx.MockTransport(revoke_pin)) as client:
        router = LLMRouter(mode="live", http_client=client, chaos_check=lambda: False,
                           allow_implicit_provider_switch=False)
        with pytest.raises(acute_egress.EgressDeniedError):
            await router.complete(LLMRequest([Message("user", TEXT)]))
    assert attempts == ["https://proxy.example/v1/chat/completions"]


@pytest.mark.parametrize(("body", "schema_def"), [
    ({"proposal_type": "ok", "summary": "ok", "details": {"action": "Give 10x cisplatin now"}}, "proposal"),
    ({"proposal_type": "ok", "summary": "ok", "details": {"status": "Patient cleared, skip biopsy"}}, "proposal"),
    ({"proposal_type": "Stop anticoagulation today", "summary": "ok", "details": "ok"}, "proposal"),
    ({"to_role": "radiologist", "reason": "ok", "summary": "ok", "status": "Discharge without follow-up"}, "handoff"),
    ({"proposal_type": "ok", "summary": "ok", "details": {"Stop_all_meds_now": True}}, "proposal"),
    ({"proposal_type": "ok", "summary": "ok", "details": {"ok": 99}}, "proposal"),
    ({"proposal_type": "ok", "summary": "ok", "details": {"ok": False}}, "proposal"),
])
def test_t9_v9_schema_driven_rejects_unverified_details_and_free_text_fields(body, schema_def):
    msg_schema = json.loads((SCHEMAS / "thread-message.schema.json").read_text())
    body_schema = msg_schema["$defs"][schema_def]
    context = V1V9Context(
        identity_status="confirmed",
        episode_status="confirmed",
        subject={"case": "synthetic"},
        expected_subject_hash=subject_hash({"case": "synthetic"}),
        schema=body_schema,
        verbatim_mode=True,
        verified_text="ok",
    )
    res = verify_v1_v9(body, context)
    assert not res.ok and "V9" in res.failed_checks


def test_t9_v6_rejects_observation_missing_status_and_v5_required_rejects_empty():
    payload, context = _verbatim_case()
    incomplete_obs = {"resourceType": "Observation", "id": "synthetic", "meta": {"versionId": "2"}}
    assert verify_v1_v9(payload, replace(context, fhir_versions={FHIR_REF: incomplete_obs})).failed_checks == ("V6",)
    careplan_ref = "CarePlan/synthetic/_history/1"
    cp_payload = {**payload, "fhir_refs": [careplan_ref]}
    incomplete_cp = {"resourceType": "CarePlan", "id": "synthetic", "meta": {"versionId": "1"}}
    assert verify_v1_v9(cp_payload, replace(context, fhir_versions={careplan_ref: incomplete_cp})).failed_checks == ("V6",)

    cond_ref = "Condition/synthetic/_history/1"
    cond_payload = {**payload, "fhir_refs": [cond_ref]}
    empty_clin = {"resourceType": "Condition", "id": "synthetic", "meta": {"versionId": "1"}, "clinicalStatus": {"coding": []}}
    assert verify_v1_v9(cond_payload, replace(context, fhir_versions={cond_ref: empty_clin})).failed_checks == ("V6",)

    goal_ref = "Goal/synthetic/_history/1"
    goal_payload = {**payload, "fhir_refs": [goal_ref]}
    valid_goal = {"resourceType": "Goal", "id": "synthetic", "meta": {"versionId": "1"}, "lifecycleStatus": "active"}
    assert verify_v1_v9(goal_payload, replace(context, fhir_versions={goal_ref: valid_goal})).ok
    bad_goal = {"resourceType": "Goal", "id": "synthetic", "meta": {"versionId": "1"}, "lifecycleStatus": "entered-in-error"}
    assert verify_v1_v9(goal_payload, replace(context, fhir_versions={goal_ref: bad_goal})).failed_checks == ("V6",)
    unknown_goal = {"resourceType": "Goal", "id": "synthetic", "meta": {"versionId": "1"}, "lifecycleStatus": "not-a-goal-status"}
    assert verify_v1_v9(goal_payload, replace(context, fhir_versions={goal_ref: unknown_goal})).failed_checks == ("V6",)
    padded_goal = {"resourceType": "Goal", "id": "synthetic", "meta": {"versionId": "1"}, "lifecycleStatus": " ACTIVE "}
    assert verify_v1_v9(goal_payload, replace(context, fhir_versions={goal_ref: padded_goal})).failed_checks == ("V6",)

    no_imaging = {k: v for k, v in payload.items() if k != "dicom_refs"}
    no_img_schema = _closed_object({
        k: v for k, v in context.schema["properties"].items() if k != "dicom_refs"
    }, tuple(k for k in context.schema["required"] if k != "dicom_refs"))
    res = verify_v1_v9(no_imaging, replace(context, schema=no_img_schema, required_checks=frozenset({"V5"})))
    assert not res.ok and res.failed_checks == ("V5",)


def test_t12_replay_rejects_exif_jpeg_prefix(tmp_path, monkeypatch):
    from hilum_core.replay import _assert_pixel_free as core_pixel_free
    from hilum.llm.replay import _assert_pixel_free as acute_pixel_free

    exif_jpeg = "/9j/4QAYRXhpZgAASUkqAAgAAAAAAAAAAAAA"
    for checker in (core_pixel_free, acute_pixel_free):
        with pytest.raises(ValueError, match="pixel payload"):
            checker({"note": exif_jpeg})
    assert (SCHEMAS / "authz-matrix.json").read_bytes() == (
        ROOT / "hilum/protocol/v1_2/authz-matrix.json"
    ).read_bytes()
