"""T8 coverage for runtime arsenal policy enforcement and sandbox identifiers."""

import asyncio
import json
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
import yaml

from hilum.agents.navigator import app as navigator
from hilum.agents.navigator.arsenal import Sandbox, spawn_sandbox
from hilum.agents.runner import AgentRunner, ToolRegistry
from hilum.agents.traces import AgentTraceRecorder, compute_tool_result_sha256
from hilum.llm import AgentTurnContext, LLMResponse, ToolCall, ToolSpec

ROLE_ID = "tumor-board.test"
ARGUMENTS = {"patient_ref": "Patient/syn-private-fixture", "note": "synthetic sensitive note"}
DENIED = {"error": "TOOL_NOT_PERMITTED"}
CLINICIAN = {"participant_id": "nav-test", "role": "care_navigator", "actor_type": "human"}
IDS = {"patient_ref": "Patient/1042", "accession": "TEST-1042"}


@pytest.fixture
def policy():
    return {
        "role_id": ROLE_ID,
        "allowed_tools": ["chart.read", "order.sign"],
        "forbidden_tools": ["order.sign"],
    }


@pytest.fixture
def policy_path(tmp_path, policy):
    path = tmp_path / "fixture.yaml"
    path.write_text(yaml.safe_dump(policy), encoding="utf-8")
    return path


def spec(name):
    return ToolSpec(name, "Test tool", {"type": "object"})


def denial(name, reason, stage):
    return {"event": "tool_denied", "role_id": ROLE_ID, "tool_name": name, "reason": reason, "stage": stage}


async def test_load_role_by_id_path_and_yaml_dict(policy, policy_path):
    radiologist = ToolRegistry.from_arsenal("radiologist.general")
    assert radiologist.role_id == "radiologist.general"
    handler = AsyncMock(return_value={"found": True})
    radiologist.register(spec("dicomweb.search_studies"), handler)
    assert await radiologist.call(ToolCall("rad", "dicomweb.search_studies", {})) == {"found": True}
    with pytest.raises(PermissionError, match=r"arsenal policy: ehr\.write"):
        radiologist.register(spec("ehr.write"), handler)

    for source in (policy, policy_path, ROLE_ID):
        registry = ToolRegistry.from_arsenal(source, arsenal_dir=policy_path.parent)
        assert registry.role_id == ROLE_ID
        registry.register(spec("chart.read"), handler)
        assert [tool.name for tool in registry.specs] == ["chart.read"]


def test_arsenal_digest_pins_raw_bytes_before_parsing(policy_path):
    digest = sha256(policy_path.read_bytes()).hexdigest()
    assert ToolRegistry.from_arsenal(policy_path, expected_sha256=digest).role_id == ROLE_ID
    assert ToolRegistry.from_arsenal(
        ROLE_ID, arsenal_dir=policy_path.parent, expected_sha256=digest
    ).role_id == ROLE_ID
    policy_path.write_bytes(b"invalid: [\n")
    with pytest.raises(ValueError, match="^arsenal policy digest mismatch$"):
        ToolRegistry.from_arsenal(policy_path, expected_sha256=digest)
    with pytest.raises(ValueError, match="invalid arsenal policy YAML"):
        ToolRegistry.from_arsenal(policy_path)


@pytest.mark.parametrize("field", ["allowed_tools", "forbidden_tools"])
@pytest.mark.parametrize("invalid", [None, "chart.read", [1]])
def test_arsenal_rejects_invalid_tool_lists(policy, field, invalid):
    if invalid is None:
        policy.pop(field)
    else:
        policy[field] = invalid
    with pytest.raises(ValueError, match=field):
        ToolRegistry.from_arsenal(policy)


def test_arsenal_rejects_missing_role(tmp_path):
    with pytest.raises(ValueError, match="missing .*arsenal role"):
        ToolRegistry.from_arsenal(ROLE_ID, arsenal_dir=tmp_path)


@pytest.mark.parametrize(
    ("name", "reason"),
    [("order.sign", "FORBIDDEN_TOOL"), ("unlisted.tool", "NOT_IN_ALLOWED_TOOLS")],
)
def test_register_denies_and_audits_with_sync_hook(policy, name, reason):
    audit = Mock()
    registry = ToolRegistry.from_arsenal(policy, audit_hook=audit)
    with pytest.raises(PermissionError) as exc:
        registry.register(spec(name), AsyncMock())
    assert str(exc.value) == f"Tool not permitted by arsenal policy: {name}"
    assert registry.specs == []
    expected = denial(name, reason, "register")
    assert registry.denial_audit_log == [expected]
    audit.assert_called_once_with(expected)


async def test_register_records_locally_before_async_hook_completes(policy):
    delivered = asyncio.Event()
    events = []

    async def audit(event):
        events.append(event)
        delivered.set()

    registry = ToolRegistry.from_arsenal(policy, audit_hook=audit)
    with pytest.raises(PermissionError):
        registry.register(spec("order.sign"), AsyncMock())
    expected = [denial("order.sign", "FORBIDDEN_TOOL", "register")]
    assert registry.denial_audit_log == expected
    await asyncio.wait_for(delivered.wait(), timeout=1)
    assert events == expected


async def test_failed_audit_hook_preserves_denial(policy, caplog):
    audit = AsyncMock(side_effect=RuntimeError("private hook failure"))
    registry = ToolRegistry.from_arsenal(policy, audit_hook=audit)
    assert await registry.call(ToolCall("denied", "order.sign", ARGUMENTS)) == DENIED
    expected = denial("order.sign", "FORBIDDEN_TOOL", "call")
    audit.assert_awaited_once_with(expected)
    assert registry.denial_audit_log == [expected]
    assert "Tool denial audit hook failed (RuntimeError)" in caplog.text
    assert "private hook failure" not in caplog.text


async def test_empty_allowlist_denies_all_and_forbidden_only_policy_is_supported():
    handler = AsyncMock(return_value={"ok": True})
    deny_all = ToolRegistry(allowed_tools=frozenset())
    with pytest.raises(PermissionError):
        deny_all.register(spec("chart.read"), handler)
    assert await deny_all.call(ToolCall("deny-all", "chart.read", {})) == DENIED
    handler.assert_not_called()

    forbidden_only = ToolRegistry(forbidden_tools=frozenset({"order.sign"}))
    with pytest.raises(PermissionError):
        forbidden_only.register(spec("order.sign"), handler)
    forbidden_only.register(spec("chart.read"), handler)
    assert await forbidden_only.call(ToolCall("read", "chart.read", {})) == {"ok": True}


@pytest.mark.parametrize(
    ("name", "reason"),
    [("order.sign", "FORBIDDEN_TOOL"), ("unlisted.tool", "NOT_IN_ALLOWED_TOOLS")],
)
async def test_call_denies_before_running_even_an_existing_handler(policy, name, reason):
    events = []

    async def audit(event):
        await asyncio.sleep(0)
        events.append(event)

    registry = ToolRegistry.from_arsenal(policy, audit_hook=audit)
    handler = AsyncMock()
    registry._tools[name] = (spec(name), handler, False)  # Simulate a handler already present at dispatch.
    assert await registry.call(ToolCall("denied", name, ARGUMENTS)) == DENIED
    handler.assert_not_called()
    assert events == registry.denial_audit_log == [denial(name, reason, "call")]
    for value in ARGUMENTS.values():
        assert value not in json.dumps(events)
        assert value not in json.dumps(registry.denial_audit_log)


async def test_unconfigured_registry_audits_unregistered_and_peer_denials():
    registry = ToolRegistry()
    handler = AsyncMock(return_value={"ok": True})
    registry.register(spec("peer"), handler, peer=True)
    assert await registry.call(ToolCall("missing", "unknown", {})) == DENIED
    assert await registry.call(ToolCall("no-hop", "peer", {}), peer_permitted=False) == DENIED
    handler.assert_not_called()
    assert await registry.call(ToolCall("hop", "peer", {})) == {"ok": True}
    assert [(event["tool_name"], event["reason"]) for event in registry.denial_audit_log] == [
        ("unknown", "UNREGISTERED_TOOL"), ("peer", "PEER_NOT_PERMITTED"),
    ]


async def test_agent_runner_records_denied_executor_receipt(policy, monkeypatch):
    monkeypatch.delenv("LLM_CHAOS_OFFLINE", raising=False)
    registry = ToolRegistry.from_arsenal(policy)
    call = ToolCall("llm-call", "order.sign", ARGUMENTS)
    complete = AsyncMock(side_effect=[
        LLMResponse("", [call], "synthetic", "fixture", 0, {}),
        LLMResponse("Review complete.", [], "synthetic", "fixture", 0, {}),
    ])
    recorder = AgentTraceRecorder(None)
    runner = AgentRunner(SimpleNamespace(complete=complete), registry, recorder)
    ctx = AgentTurnContext(str(uuid4()), str(uuid4()), "ordering_provider",
                           "fixture-agent", "Use the synthetic chart.", "Review the case.")
    draft = await runner.run_turn(ctx)

    tool_reply = complete.await_args_list[1].args[0].messages[-1]
    assert (tool_reply.role, tool_reply.tool_call_id, tool_reply.name) == ("tool", call.id, call.name)
    assert json.loads(tool_reply.content) == DENIED
    (receipt,) = await recorder.list_for_thread(ctx.thread_id)
    assert (receipt.in_reply_to, receipt.role, receipt.tool_name, receipt.status) == (
        ctx.trigger_id, ctx.role, call.name, "DENIED",
    )
    assert receipt.cited_refs == []
    assert receipt.tool_result_sha256 == compute_tool_result_sha256(DENIED)
    assert draft.trace_ids == [receipt.trace_id]
    assert draft.trace_hashes == [receipt.tool_result_sha256]
    assert registry.denial_audit_log == [denial(call.name, "FORBIDDEN_TOOL", "call")]


@pytest.mark.parametrize(
    ("profile", "caller", "method", "accepts"),
    [
        (" DeMo ", CLINICIAN, "oidc", False),
        (None, CLINICIAN, "oidc", False),
        ("", CLINICIAN, "oidc", False),
        ("prod", None, None, False),
        ("prod", CLINICIAN, None, False),
        ("prod", CLINICIAN, "unknown", False),
        ("prod", CLINICIAN, "dev_jwt", False),
        ("test", CLINICIAN, "dev_jwt", False),
        ("prod", CLINICIAN, "oidc", True),
        ("prod", CLINICIAN, "smart_pkce", True),
    ],
)
async def test_sandbox_identifier_policy_at_runtime_and_http(monkeypatch, profile, caller, method, accepts):
    for name in ("RELAY_URL", "HILUM_DB_URL", "NAVIGATOR_STATE_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APP_PROFILE", "test")
    claims = {**caller, "side": "clinical", "method": method} if caller else None
    app = navigator.create_app(authorizer=AsyncMock(return_value=claims))
    if profile is None:
        monkeypatch.delenv("APP_PROFILE")
    else:
        monkeypatch.setenv("APP_PROFILE", profile)

    if accepts:
        manifest = await spawn_sandbox(Sandbox(roles=["radiologist"], **IDS), caller=caller, auth_method=method)
        assert {key: manifest["thread"][key] for key in IDS} == IDS
    else:
        for key, value in IDS.items():
            with pytest.raises(ValueError, match="Synthetic"):
                await spawn_sandbox(Sandbox(roles=["radiologist"], **{key: value}), caller=caller, auth_method=method)

    headers = {"Authorization": "Bearer test-token"} if caller else {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/nav/v1/arsenal/spawn-sandbox", json={"roles": ["radiologist"], **IDS},
                                     headers=headers)
    assert response.status_code == (201 if accepts else 422)
    if accepts:
        assert {key: response.json()["thread"][key] for key in IDS} == IDS
