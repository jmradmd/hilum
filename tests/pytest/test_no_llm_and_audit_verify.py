import hashlib
import json
import re
import subprocess
import sys
from uuid import uuid4

import pytest

from tests.conftest import json_response


def test_audit_event_schema(schema_validator):
    validator = schema_validator("audit-event.schema.json")
    event = dict(contract_version="1.1.0", seq=1, prev_hash="0"*64, hash="a"*64,
                 event_type="message_accepted", thread_id=str(uuid4()), created_at="2026-11-17T12:00:00Z",
                 details={"message_id": str(uuid4()), "message_sha256": "b"*64})
    validator.validate(event)
    for change in ({"seq": 0}, {"prev_hash": "00"}, {"hash": "g"*64}, {"contract_version": "1.0.0"},
                   {"details": {}}, {"details": {"message_id": str(uuid4())}}, {"extra": True}):
        assert not validator.is_valid({**event, **change})


def test_rxnorm_anticoagulants(protocol_v1_dir):
    values = json.loads((protocol_v1_dir / "rxnorm-anticoagulants.json").read_text())
    members = {v["rxcui"]: v["name"].lower() for v in values["members"]}
    assert len(members) == len(values["members"]) == 16
    assert members["69646"] == "tinzaparin"
    assert {"104466", "1037041", "235473"} <= members.keys()
    assert "69528" not in members
    assert values["excluded_erroneous_codes"]["69528"] == "parnaparin"


def test_clinical_strings_are_current(repo_root):
    subprocess.run([sys.executable, "-B", "config/generate_clinical_strings.py", "--check"],
                   cwd=repo_root, check=True)


def test_trace_key_binding(protocol_v1_dir, schema_validator):
    vectors = json.loads((protocol_v1_dir / "test-vectors.json").read_text())["vectors"]
    wire = schema_validator("thread-message.schema.json")
    key_validator = wire.evolve(schema=wire.schema["properties"]["idempotency_key"])
    agents = [v for v in vectors if v["signed_envelope"]["sender"]["actor_type"] == "agent" and v["valid"]]
    assert agents
    for vector in agents:
        # JCS of an ordered array of ASCII hash strings has no spaces.
        canonical = json.dumps(vector["trace_hashes"], separators=(",", ":")).encode()
        key = f"tr:{hashlib.sha256(canonical).hexdigest()[:32]}:{vector['trigger_id'][:16]}"
        assert key == vector["signed_envelope"]["idempotency_key"]
        assert re.fullmatch(r"tr:[0-9a-f]{32}:[0-9a-f-]{16}", key)
        key_validator.validate(key)
    assert not key_validator.is_valid("tr:" + "!"*49)


def checkpoint_matches(checkpoint, verified, hash_at_checkpoint):
    length, head_hash = checkpoint
    if not verified["ok"] or verified["length"] < length:
        return False
    observed = verified["head_hash"] if verified["length"] == length else hash_at_checkpoint
    return head_hash == observed


def test_external_checkpoint_accepts_only_intact_prefix():
    checkpoint = (4, "a"*64)
    verified = {"ok": True, "length": 5, "head_hash": "b"*64}
    assert checkpoint_matches(checkpoint, verified, "a"*64)
    assert not checkpoint_matches(checkpoint, verified, "c"*64)
    assert not checkpoint_matches(checkpoint, {**verified, "length": 3}, checkpoint[1])


@pytest.mark.live
def test_live_audit_checkpoint(service, client):
    verified = json_response(client.get(service("relay") + "/v1/audit/verify"))
    assert verified["ok"] is True
    assert type(verified["length"]) is int and verified["length"] >= 0
    assert re.fullmatch(r"[0-9a-f]{64}", verified["head_hash"])
    checkpoint = verified["length"], verified["head_hash"]
    assert checkpoint_matches(checkpoint, verified, None)
    url = service("relay") + "/v1/audit/verify"
    params = {"checkpoint_length": checkpoint[0], "checkpoint_head_hash": checkpoint[1]}
    assert json_response(client.get(url, params=params))["ok"] is True
    # Present a later retained checkpoint to the verifier. This exercises truncation
    # without deleting live audit rows or racing normal appends on staging.
    truncated = json_response(client.get(url, params={**params, "checkpoint_length": 2**53}))
    assert truncated["ok"] is False and truncated["reason"] == "CHECKPOINT_TRUNCATED"
    other = ("1" if checkpoint[1][0] == "0" else "0") + checkpoint[1][1:]
    forked = json_response(client.get(url, params={**params, "checkpoint_head_hash": other}))
    assert forked["ok"] is False and forked["reason"] == "CHECKPOINT_MISMATCH"


@pytest.mark.live
@pytest.mark.parametrize("caller", [None, "patient"])
def test_export_denied(service, client, auth, caller):
    headers = auth(caller) if caller else {}
    response = client.get(service("relay") + "/v1/audit/export", headers=headers,
                          params={"format": "fhir", "thread_id": str(uuid4())})
    if caller is None:
        assert response.status_code in (401, 403)
    else:
        assert response.status_code == 403
