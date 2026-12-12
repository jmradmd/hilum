"""PR-10B release checks with synthetic identifiers and the real relay fixture."""
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx
import pytest

from hilum.relay.tests.conftest import client, database, postgres  # noqa: F401
from hilum.relay.validator import validate
from hilum.sdk.py.client import HilumClient
from hilum.sdk.py.crypto import Ed25519KeyPair
from hilum.sdk.py.outbox import HilumOutboxClient, HilumOutboxTransport
from hilum_core import outbox
from hilum_core.crypto import keyed_subject_hash, private_handle, sign_envelope, verify_envelope
from hilum_core.jcs import subject_hash
from hilum_core.outbox import (
    InboundAuthorityError,
    OpaqueOutbox,
    OutboundDisclosureError,
    RelayTransportError,
    build_opaque_subject,
    verify_inbound_relay_event,
)

CARD = "/.well-known/agent-card.json"
THREADS = "/v1/threads"
BRIDGE = {"participant_id": "synthetic-tb-bridge", "role": "tb_bridge", "actor_type": "agent"}
KEY = b"synthetic keyed digest fixture"
MRN = "SYN-MRN-00112233"
ACCESSION = "SYN-ACC-445566"
STUDY_UID = "2.25.1234567890"


@pytest.fixture
def keypair():
    return Ed25519KeyPair.generate("pr10-bridge-signing-key")


@pytest.fixture(autouse=True)
def enable_bridge(monkeypatch):
    monkeypatch.setenv("TBP_HILUM_BRIDGE_ENABLED", "1")


def authn():
    return {
        "issuer": "hilum-relay", "method": "dev_jwt", "subject_sha256": subject_hash(BRIDGE),
        "auth_time": datetime.now(UTC).isoformat(),
    }


def credentials(keypair):
    return {
        "participant_id": BRIDGE["participant_id"], "private_jwk": keypair.private_jwk(), "authn": authn(),
    }


def subject(*, key_version="v1"):
    return build_opaque_subject(
        hmac_key=KEY, board_id="synthetic-board", appearance_id="synthetic-appearance",
        episode_id="synthetic-episode", assigning_authority="synthetic-authority", patient_id=MRN,
        study_uids=[STUDY_UID], key_version=key_version,
    )


def create_payload():
    return {
        "contract_version": "1.2.0", "thread_kind": "tb_case_appearance", "scenario_id": "synthetic.board",
        "subject": subject(), "accession_hash": keyed_subject_hash(KEY, "accession", ACCESSION),
        "discloses_result": False, "participants": [BRIDGE.copy()],
        "manifest_revision": 0,
        "deadline_policy": {
            "anchor": "meeting_start", "anchor_at": "2099-01-07T14:00:00Z", "tzid": "America/New_York",
            "offsets": ["-P1D", "-PT4H"], "on_reanchor": "reschedule_active_timers",
        },
    }


def manifest_payload(thread_id=None, revision=1):
    opaque = subject()
    return {
        "thread_id": str(uuid4()) if thread_id is None else thread_id,
        "action": "withdraw", "reason_code": "case_withdrawn", "manifest_revision": revision,
        "board_ref_hash": opaque["board_ref_hash"], "appearance_ref_hash": opaque["appearance_ref_hash"],
    }


def row(db_path, event_id):
    with sqlite3.connect(db_path) as db:
        db.row_factory = sqlite3.Row
        return dict(db.execute("SELECT * FROM outbox WHERE event_id=?", (event_id,)).fetchone())


def tamper(db_path, sql, args):
    with sqlite3.connect(db_path) as db:
        db.execute(sql, args)


class MockRelay:
    def __init__(self, keypair):
        self.jwk = keypair.public_jwk()
        self.threads = {}
        self.messages = {}
        self.calls = []
        self.posts = []
        self.card = {"supported_contract_versions": ["1.1.0", "1.2.0"]}
        self.card_failure = None
        self.post_failure = None
        self.lose_response = False
        self.hide_committed_reads = 0
        self.conflicts = 0

    @property
    def transport_calls(self):
        return len(self.calls)

    async def __call__(self, request):
        method, path = request.method, request.url.path
        self.calls.append((method, path))
        await asyncio.sleep(0)
        if path == CARD:
            if self.card_failure == "down":
                raise httpx.ConnectError("Synthetic relay outage", request=request)
            if self.card_failure == "timeout":
                raise httpx.ReadTimeout("Synthetic relay timeout", request=request)
            if self.card_failure == "503":
                return httpx.Response(503)
            return httpx.Response(200, json=self.card)
        if method == "GET" and path.endswith("/messages"):
            if self.hide_committed_reads:
                self.hide_committed_reads -= 1
                return httpx.Response(200, json={"messages": []})
            messages = [v for v in self.messages.values() if v["envelope"]["thread_id"] == path.split("/")[3]]
            return httpx.Response(200, json={"messages": messages})
        if method == "GET" and path.startswith(THREADS + "/"):
            thread = self.threads.get(path.split("/")[-1])
            return httpx.Response(404) if thread is None else httpx.Response(200, json=thread)

        assert method == "POST"
        payload = json.loads(request.content)
        self.posts.append(payload)
        if self.post_failure:
            return httpx.Response(503)
        if path == THREADS:
            thread_id = payload["thread_id"]
            if thread_id in self.threads:
                return httpx.Response(409, json={"error": {"code": "CONFLICT"}})
            self.threads[thread_id] = payload
            if self.lose_response:
                self.lose_response = False
                raise httpx.ReadTimeout("Synthetic response loss", request=request)
            return httpx.Response(201, json=payload)

        assert path == f"{THREADS}/{payload['thread_id']}/messages"
        validate("thread-message", payload, version="1.2.0")
        assert verify_envelope(payload, self.jwk)
        assert payload["contract_version"] == "1.2.0"
        assert payload["sender"] == BRIDGE
        assert payload["visibility"] == {"scope": "clinical_only"}
        assert payload["hop_count"] == 0
        event_id = payload["idempotency_key"]
        if event_id in self.messages:
            self.conflicts += 1
            return httpx.Response(409, json={"error": {"code": "IDEMPOTENCY_CONFLICT"}})
        receipt = {"relay_seq": len(self.messages) + 1, "audit_hash": subject_hash(payload)}
        self.messages[event_id] = {**receipt, "envelope": payload}
        if self.lose_response:
            self.lose_response = False
            raise httpx.ReadTimeout("Synthetic response loss", request=request)
        return httpx.Response(202, json={
            **receipt, "thread_id": payload["thread_id"], "message_id": payload["message_id"],
        })

    def client(self):
        return httpx.AsyncClient(base_url="https://relay.example", transport=httpx.MockTransport(self))


def test_opaque_subject_is_domain_and_version_separated():
    result = subject()
    assert result["patient_ref_hash"] == keyed_subject_hash(KEY, "patient", MRN)
    assert result["study_uid_hashes"] == [keyed_subject_hash(KEY, "study", STUDY_UID)]
    assert result != subject(key_version="v2")
    assert MRN not in json.dumps(result) and STUDY_UID not in json.dumps(result)


DISCLOSURES = [
    (("subject", "mrn"), MRN),
    (("accession",), ACCESSION),
    (("subject", "study_instance_uid"), STUDY_UID),
    (("subject", "series_instance_uid"), STUDY_UID),
    (("subject", "sop_instance_uid"), STUDY_UID),
    (("subject", "patient_ref"), MRN),
    (("subject", "patient_name"), "Synthetic Patient"),
    (("subject", "dob"), "1980-01-01"),
    (("subject", "study_uid_hashes"), [STUDY_UID]),
    (("deadline_policy", "report_text"), "Synthetic clinical report"),
    (("deadline_policy", "note"), "Synthetic clinical note"),
    (("deadline_policy", "free_text"), "Synthetic detail"),
    (("deadline_policy", "text"), "Synthetic detail"),
    (("deadline_policy", "summary"), "Synthetic summary"),
    (("participants", 0, "clarification"), "Synthetic free-text clarification"),
    (("participants", 0, "notes"), "Synthetic clinical notes"),
    (("participants", 0, "relevance_hint"), "Synthetic clinical hint"),
    (("participants", 0, "pixel_data"), "/9j/4AAQ"),
    (("participants", 0, "data_b64"), "iVBORw0KGgoAAAA"),
    (("participants", 0, "InlineBinary"), "data:application/dicom;base64,AAAA"),
    (("participants", 0, "participant_id"), "iVBORw0KGgoAAAA"),
    (("participants", 0, "participant_id"), "/9j/4AAQ"),
    (("participants", 0, "participant_id"), "UklGRAAAA"),
    (("participants", 0, "participant_id"), "data:image/png;base64,AAAA"),
    (("participants", 0, "participant_id"), "data:application/dicom;base64,AAAA"),
    (("participants", 0, "participant_id"), STUDY_UID),
    (("participants", 0, "participant_id"), MRN),
    (("participants", 0, "participant_id"), "0112233"),
    (("scenario_id",), ACCESSION.lower()),
    (("accession_hash",), ACCESSION),
    (("subject", "patient_ref_hash"), MRN),
    (("contract_version",), "1.1.0"),
    (("discloses_result",), 0),
    (("manifest_revision",), True),
    (("deadline_policy", "tzid"), "America/Not_A_Real_Zone"),
    (("deadline_policy", "anchor_at"), "2026-03-09T09:00:00-05:00"),
]


@pytest.mark.parametrize("path,leak", DISCLOSURES, ids=[".".join(map(str, path)) for path, _ in DISCLOSURES])
async def test_disclosure_rejected_before_enqueue_and_on_serialized_retry(tmp_path, keypair, path, leak):
    relay = MockRelay(keypair)
    db_path = tmp_path / "outbox.sqlite"
    async with relay.client() as http:
        queue = HilumOutboxClient(db_path, client=http, **credentials(keypair))
        clean = create_payload()
        poisoned = create_payload()
        node = poisoned
        for part in path[:-1]:
            node = node[part]
        node[path[-1]] = leak
        with pytest.raises(OutboundDisclosureError):
            await queue.enqueue("thread_create", poisoned)
        assert not db_path.exists()
        assert relay.transport_calls == 0

        event_id = await queue.enqueue("thread_create", clean)
        relay.post_failure = True
        assert await queue.flush() == {"status": "local_only", "reason": "relay_unavailable"}
        assert row(db_path, event_id)["status"] == "RETRY"
        poisoned["thread_id"] = event_id
        tamper(db_path, "UPDATE outbox SET payload_json=? WHERE event_id=?", (json.dumps(poisoned), event_id))
        relay.post_failure = False
        restarted = HilumOutboxClient(db_path, client=http, **credentials(keypair))
        before = relay.transport_calls
        with pytest.raises(OutboundDisclosureError):
            await restarted.flush()
        assert relay.calls[before:] == [("GET", CARD)]
        assert len(relay.posts) == 1
        assert row(db_path, event_id)["status"] == "REJECTED"


@pytest.mark.parametrize("column", ["payload_json", "signed_envelope_json"])
async def test_manifest_retry_rejects_tampering_even_with_valid_signature(tmp_path, keypair, column):
    relay = MockRelay(keypair)
    db_path = tmp_path / "outbox.sqlite"
    async with relay.client() as http:
        queue = HilumOutboxClient(db_path, client=http, **credentials(keypair))
        payload = manifest_payload()
        with pytest.raises(OutboundDisclosureError):
            await queue.enqueue("manifest_update", {**payload, "reason_code": "See the synthetic report"})
        with pytest.raises(OutboundDisclosureError):
            await queue.enqueue("manifest_update", payload, event_id=str(uuid5(NAMESPACE_URL, "withdraw-1")))
        event_id = await queue.enqueue("manifest_update", payload)
        relay.post_failure = True
        await queue.flush()
        if column == "payload_json":
            poisoned = {**payload, "appearance_ref_hash": STUDY_UID}
        else:
            unsigned = json.loads(row(db_path, event_id)[column])
            del unsigned["signature"]
            unsigned["body"]["report_text"] = "Synthetic report never leaves SQLite"
            poisoned = sign_envelope(unsigned, private_handle(keypair.private_jwk(), keypair.kid), keypair.kid)
            assert verify_envelope(poisoned, keypair.public_jwk())
        if column == "payload_json":
            tamper(db_path, "UPDATE outbox SET payload_json=? WHERE event_id=?", (json.dumps(poisoned), event_id))
        else:
            tamper(db_path, "UPDATE outbox SET signed_envelope_json=? WHERE event_id=?", (json.dumps(poisoned), event_id))
        relay.post_failure = False
        before = relay.transport_calls
        with pytest.raises(OutboundDisclosureError):
            await queue.flush()
        assert relay.calls[before:] == [("GET", CARD)]
        assert len(relay.posts) == 1 and row(db_path, event_id)["status"] == "REJECTED"


@pytest.mark.parametrize("setting", [None, "0", "true", "  "])
async def test_disable_switch_makes_zero_transport_calls(tmp_path, keypair, monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv("TBP_HILUM_BRIDGE_ENABLED")
    else:
        monkeypatch.setenv("TBP_HILUM_BRIDGE_ENABLED", setting)
    relay = MockRelay(keypair)
    db_path = tmp_path / "outbox.sqlite"
    async with relay.client() as http:
        queue = HilumOutboxClient(db_path, client=http, **credentials(keypair))
        event_id = await queue.enqueue("thread_create", create_payload())
        assert await queue.flush() == {"status": "local_only", "reason": "bridge_disabled"}
    assert relay.transport_calls == 0
    assert row(db_path, event_id)["status"] == "PENDING"


@pytest.mark.parametrize("card", [{"supported_contract_versions": ["1.1.0"]}, {"version": "1.2.0"}])
async def test_incompatible_relay_keeps_rows_queued_without_posts(tmp_path, keypair, card):
    relay = MockRelay(keypair)
    relay.card = card
    db_path = tmp_path / "outbox.sqlite"
    async with relay.client() as http:
        queue = HilumOutboxClient(db_path, client=http, **credentials(keypair))
        tid = await queue.enqueue("thread_create", create_payload())
        event_id = await queue.enqueue("manifest_update", manifest_payload(tid))
        assert await queue.flush() == {"status": "local_only", "reason": "contract_incompatible"}
    assert relay.calls == [("GET", CARD)]
    assert [row(db_path, key)["status"] for key in (tid, event_id)] == ["PENDING", "PENDING"]


@pytest.mark.parametrize("failure", ["down", "503", "timeout"])
async def test_relay_outage_preserves_queue_across_restart(tmp_path, keypair, failure):
    relay = MockRelay(keypair)
    relay.card_failure = failure
    db_path = tmp_path / "outbox.sqlite"
    async with relay.client() as http:
        queue = HilumOutboxClient(db_path, client=http, **credentials(keypair))
        tid = await queue.enqueue("thread_create", create_payload())
        event_id = await queue.enqueue("manifest_update", manifest_payload(tid))
        assert await queue.flush() == {"status": "local_only", "reason": "relay_unavailable"}
    assert row(db_path, tid)["status"] == row(db_path, event_id)["status"] == "PENDING"
    assert relay.posts == []

    relay.card_failure = None
    relay.card = {"supported_contract_versions": ["1.1.0", "1.2.0"]}
    async with relay.client() as http:
        restarted = OpaqueOutbox(db_path, transport=HilumOutboxTransport(http), **credentials(keypair))
        assert await restarted.flush() == {"status": "flushed", "delivered": 2, "retry": 0}
    assert row(db_path, event_id)["status"] == "DELIVERED"
    assert relay.posts[0]["contract_version"] == relay.posts[1]["contract_version"] == "1.2.0"


async def test_concurrent_workers_preserve_fifo_and_no_duplicate_delivery(tmp_path, keypair):
    relay = MockRelay(keypair)
    db_path = tmp_path / "outbox.sqlite"
    started, release = asyncio.Event(), asyncio.Event()

    async def gated_relay(request):
        if request.method == "POST" and request.url.path.endswith(f"/{tid}/messages"):
            started.set()
            await release.wait()
        return await relay(request)

    async with (
        httpx.AsyncClient(base_url="https://relay.example", transport=httpx.MockTransport(gated_relay)) as a,
        relay.client() as b,
    ):
        first = HilumOutboxClient(db_path, client=a, **credentials(keypair))
        second = HilumOutboxClient(db_path, client=b, **credentials(keypair))
        tid = str(uuid4())
        one = await first.enqueue("manifest_update", manifest_payload(tid, 1))
        two = await second.enqueue("manifest_update", manifest_payload(tid, 2))
        running = asyncio.create_task(first.flush())
        try:
            await asyncio.wait_for(started.wait(), 5)
            independent = await asyncio.wait_for(second.enqueue("manifest_update", manifest_payload()), 5)
            assert await second.flush() == {"status": "flushed", "delivered": 1, "retry": 0}
            assert list(relay.messages) == [independent]
        finally:
            release.set()
            await running
    assert list(relay.messages) == [independent, one, two]
    assert [p["sequence"] for p in relay.posts] == [1, 1, 2]
    assert all(row(db_path, key)["attempts"] == 1 for key in relay.messages)
    with sqlite3.connect(db_path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


async def test_failing_thread_does_not_starve_independent_thread_withdrawal(tmp_path, keypair):
    relay = MockRelay(keypair)
    failing_tid = str(uuid4())
    healthy_tid = str(uuid4())

    async def thread_specific_503(request):
        if request.method == "POST" and f"/{failing_tid}/messages" in request.url.path:
            return httpx.Response(503)
        return await relay(request)

    db_path = tmp_path / "isolation.sqlite"
    async with httpx.AsyncClient(
        base_url="https://relay.example", transport=httpx.MockTransport(thread_specific_503)
    ) as http:
        queue = HilumOutboxClient(db_path, client=http, **credentials(keypair))
        fail_1 = await queue.enqueue("manifest_update", manifest_payload(failing_tid, 1))
        fail_2 = await queue.enqueue("manifest_update", manifest_payload(failing_tid, 2))
        healthy_withdraw = await queue.enqueue("manifest_update", manifest_payload(healthy_tid, 1))
        summary = await queue.flush()
    assert summary == {"status": "flushed", "delivered": 1, "retry": 1}
    assert row(db_path, healthy_withdraw)["status"] == "DELIVERED"
    assert row(db_path, fail_1)["status"] == "RETRY"
    # Second event on the failing thread stays PENDING (per-thread FIFO preserved).
    assert row(db_path, fail_2)["status"] == "PENDING"
    assert list(relay.messages) == [healthy_withdraw]


async def test_lost_thread_creation_response_uses_stable_uuid(tmp_path, keypair):
    relay = MockRelay(keypair)
    relay.lose_response = True
    async with relay.client() as http:
        queue = HilumOutboxClient(tmp_path / "outbox.sqlite", client=http, **credentials(keypair))
        event_id = str(uuid4())
        assert await queue.enqueue("thread_create", create_payload(), event_id=event_id) == event_id
        assert await queue.enqueue("thread_create", create_payload(), event_id=event_id) == event_id
        assert await queue.flush() == {"status": "local_only", "reason": "relay_unavailable"}
        assert (await queue.flush())["delivered"] == 1
    assert len(relay.posts) == 1 and relay.threads[event_id]["thread_id"] == event_id
    assert relay.calls[-1] == ("GET", f"{THREADS}/{event_id}")


async def test_thread_reconciliation_rejects_lower_revision_and_normalizes_role_aliases(tmp_path, keypair):
    relay = MockRelay(keypair)
    event_id = str(uuid4())
    # Pre-seed an existing revision-0 thread with the same ID.
    existing = {**create_payload(), "thread_id": event_id, "manifest_revision": 0}
    relay.threads[event_id] = existing
    async with relay.client() as http:
        queue = HilumOutboxClient(tmp_path / "conflict.sqlite", client=http, **credentials(keypair))
        queued = {**create_payload(), "manifest_revision": 2}
        await queue.enqueue("thread_create", queued, event_id=event_id)
        result = await queue.flush()
    assert result == {"status": "flushed", "delivered": 0, "retry": 1}
    assert row(tmp_path / "conflict.sqlite", event_id)["status"] == "RETRY"
    assert row(tmp_path / "conflict.sqlite", event_id)["last_error"] == "relay_http_409"

    # Lost-response recovery succeeds when relay normalizes deprecated role aliases (provider -> ordering_provider).
    relay2 = MockRelay(keypair)
    alias_tid = str(uuid4())
    alias_payload = {
        **create_payload(),
        "participants": [
            BRIDGE.copy(),
            {"participant_id": "synthetic-md", "actor_type": "human", "role": "provider"},
        ],
    }
    relay2.threads[alias_tid] = {
        **alias_payload,
        "thread_id": alias_tid,
        "manifest_revision": 1,
        "participants": [
            BRIDGE.copy(),
            {"participant_id": "synthetic-md", "actor_type": "human", "role": "ordering_provider"},
        ],
    }
    async with relay2.client() as http:
        queue2 = HilumOutboxClient(tmp_path / "alias.sqlite", client=http, **credentials(keypair))
        await queue2.enqueue("thread_create", alias_payload, event_id=alias_tid)
        result2 = await queue2.flush()
    assert result2 == {"status": "flushed", "delivered": 1, "retry": 0}
    stored = row(tmp_path / "alias.sqlite", alias_tid)
    assert stored["status"] == "DELIVERED"
    assert json.loads(stored["receipt_json"]) == {"reconciled": True, "thread_id": alias_tid}

    # Same-revision thread with missing/different deadline_policy must NOT falsely reconcile as DELIVERED.
    relay3 = MockRelay(keypair)
    mismatch_tid = str(uuid4())
    no_deadline = {k: v for k, v in create_payload().items() if k != "deadline_policy"}
    relay3.threads[mismatch_tid] = {**no_deadline, "thread_id": mismatch_tid, "manifest_revision": 0}
    async with relay3.client() as http:
        queue3 = HilumOutboxClient(tmp_path / "deadline_mismatch.sqlite", client=http, **credentials(keypair))
        await queue3.enqueue("thread_create", create_payload(), event_id=mismatch_tid)
        result3 = await queue3.flush()
    assert result3 == {"status": "flushed", "delivered": 0, "retry": 1}
    assert row(tmp_path / "deadline_mismatch.sqlite", mismatch_tid)["status"] == "RETRY"
    assert row(tmp_path / "deadline_mismatch.sqlite", mismatch_tid)["last_error"] == "relay_http_409"


@pytest.mark.parametrize("stale_read", [False, True])
async def test_lost_manifest_response_reconciles_after_expiry_and_conflict(
    tmp_path, keypair, monkeypatch, stale_read,
):
    relay = MockRelay(keypair)
    db_path = tmp_path / "outbox.sqlite"
    relay.lose_response = True
    async with relay.client() as http:
        queue = HilumOutboxClient(db_path, client=http, **credentials(keypair))
        payload = manifest_payload()
        event_id = await queue.enqueue("manifest_update", payload)
        assert await queue.flush() == {"status": "local_only", "reason": "relay_unavailable"}
        old = relay.posts[0]
        assert json.loads(row(db_path, event_id)["signed_envelope_json"]) == old
        future = datetime.fromisoformat(old["created_at"]) + timedelta(seconds=241)
        monkeypatch.setattr(outbox, "_now", lambda: future)
        relay.hide_committed_reads = int(stale_read)
        before = relay.transport_calls
        restarted = HilumOutboxClient(db_path, client=http, **credentials(keypair))
        assert (await restarted.flush())["delivered"] == 1

    path = f"{THREADS}/{payload['thread_id']}/messages"
    expected_calls = [("GET", CARD), ("GET", path)]
    if stale_read:
        expected_calls.extend([("POST", path), ("GET", path)])
        new = relay.posts[1]
        assert new["nonce"] != old["nonce"] and new["created_at"] != old["created_at"]
        assert new["idempotency_key"] == old["idempotency_key"] == event_id
        assert new["sequence"] == old["sequence"] == 1
    assert relay.calls[before:] == expected_calls
    assert relay.conflicts == int(stale_read)
    assert list(relay.messages) == [event_id]
    stored = row(db_path, event_id)
    assert stored["status"] == "DELIVERED"
    receipt = json.loads(stored["receipt_json"])
    assert receipt["reconciled"] is True
    assert receipt["audit_hash"] == relay.messages[event_id]["audit_hash"]


@pytest.mark.parametrize("age", [60, 241])
async def test_expired_claim_recovers_and_only_expired_envelope_is_resigned(tmp_path, keypair, monkeypatch, age):
    relay = MockRelay(keypair)
    db_path = tmp_path / "outbox.sqlite"
    relay.post_failure = True
    async with relay.client() as http:
        queue = HilumOutboxClient(db_path, client=http, **credentials(keypair))
        event_id = await queue.enqueue("manifest_update", manifest_payload())
        assert await queue.flush() == {"status": "local_only", "reason": "relay_unavailable"}
        old = relay.posts[0]
        # Simulate a process dying with a claim and signed bytes persisted.
        future = datetime.fromisoformat(old["created_at"]) + timedelta(seconds=age)
        tamper(db_path, "UPDATE outbox SET claimed_by=?, claimed_at=? WHERE event_id=?", (
            "dead-worker", future.timestamp() - 91, event_id,
        ))
        monkeypatch.setattr(outbox, "_now", lambda: future)
        relay.post_failure = False
        restarted = HilumOutboxClient(db_path, client=http, **credentials(keypair))
        assert (await restarted.flush())["delivered"] == 1
    new = relay.posts[1]
    assert (new != old) is (age > 240)
    assert new["sequence"] == old["sequence"] and new["idempotency_key"] == old["idempotency_key"]


def test_inbound_signatures_and_relay_claims_cannot_mutate_human_state(keypair):
    attacker = Ed25519KeyPair.generate("unknown-attacker")
    human_key = Ed25519KeyPair.generate("pr10-human-key")
    coord_key = Ed25519KeyPair.generate("pr10-coord-agent-key")
    relay_key = Ed25519KeyPair.generate("pr10-relay-system-key")
    ack_key = Ed25519KeyPair.generate("pr10-ordering-md-key")
    human = {"participant_id": "synthetic-reviewer", "actor_type": "human", "role": "tb_radiologist"}
    coord_agent = {"participant_id": "synthetic-tb-coord", "actor_type": "agent", "role": "tb_coordinator"}
    relay_sender = {"participant_id": "hilum-relay", "actor_type": "system", "role": "relay"}
    ack_sender = {"participant_id": "synthetic-ordering-md", "actor_type": "human", "role": "ordering_provider"}
    known = {
        human_key.kid: {"jwk": human_key.public_jwk(), **human},
        coord_key.kid: {"jwk": coord_key.public_jwk(), **coord_agent},
        keypair.kid: {"jwk": keypair.public_jwk(), **BRIDGE},
        relay_key.kid: {"jwk": relay_key.public_jwk(), **relay_sender},
        ack_key.kid: {
            "jwk": ack_key.public_jwk(), **ack_sender,
            "actor_display": "Dr. Pat Lee", "actor_credential": "MD",
        },
    }
    protected = dict.fromkeys(("identity_confirmed", "episode_confirmed", "agenda_published", "review_attested"), False)
    tb_subj = subject()
    tid = str(uuid4())
    expected_tb_gate = {
        "thread_id": tid,
        "gate_type": "review_attestation",
        "target_id": "appearance",
        "board_ref_hash": tb_subj["board_ref_hash"],
        "appearance_ref_hash": tb_subj["appearance_ref_hash"],
        "manifest_revision": 1,
    }
    valid_tb_digest = subject_hash({
        "board_ref_hash": tb_subj["board_ref_hash"],
        "appearance_ref_hash": tb_subj["appearance_ref_hash"],
        "manifest_revision": 1,
    })
    valid_approval_body = {
        "gate_type": "review_attestation",
        "target_id": "appearance",
        "decision": "approved",
        "subject_hash": valid_tb_digest,
    }
    unsigned = {
        "contract_version": "1.2.0",
        "message_id": str(uuid4()),
        "thread_id": tid,
        "type": "approval",
        "sender": human,
        "authn": authn(),
        "visibility": {"scope": "clinical_only"},
        "idempotency_key": str(uuid4()),
        "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "sequence": 1,
        "nonce": "AAAAAAAAAAAAAAAAAAAAAA",
        "body": valid_approval_body,
    }

    def sign(value, pair=human_key):
        return sign_envelope(value, private_handle(pair.private_jwk(), pair.kid), pair.kid)

    valid = sign(unsigned, human_key)
    relay_signed_human_approval = sign(unsigned, relay_key)
    sig = valid["signature"]["jws"]
    header, _, detached = sig.split(".")
    bad_signature = {
        **valid, "signature": {
            **valid["signature"], "jws": f"{header}..{'A' if detached[0] != 'A' else 'B'}{detached[1:]}",
        },
    }

    def apply(candidate):
        verified = verify_inbound_relay_event(candidate, trusted_keys=known, expected_open_gate=expected_tb_gate)
        protected.update({name: verified["body"][name] for name in protected if name in verified["body"]})

    # Envelope missing required wire audit/replay fields is rejected.
    for missing_field in ("message_id", "authn", "idempotency_key", "created_at", "sequence", "nonce"):
        incomplete_env = sign({k: v for k, v in unsigned.items() if k != missing_field}, human_key)
        with pytest.raises(InboundAuthorityError):
            verify_inbound_relay_event(
                incomplete_env, trusted_keys=known, local_human_session_verifier=lambda _: True,
                expected_open_gate=expected_tb_gate,
            )

    # Bare JWK without sender binding is rejected fail-closed.
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(
            valid, trusted_keys={human_key.kid: human_key.public_jwk()},
            local_human_session_verifier=lambda _: True,
            expected_open_gate=expected_tb_gate,
        )

    # Approval missing expected_open_gate, wrong thread_id, missing appearance_ref_hash, or stale revision is rejected.
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(
            valid, trusted_keys=known, local_human_session_verifier=lambda _: True,
        )
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(
            valid, trusted_keys=known, local_human_session_verifier=lambda _: True,
            expected_open_gate={**expected_tb_gate, "thread_id": str(uuid4())},
        )
    digest_missing_appearance = subject_hash({"board_ref_hash": tb_subj["board_ref_hash"], "manifest_revision": 1})
    bad_digest_approval = sign(
        {**unsigned, "body": {**valid_approval_body, "subject_hash": digest_missing_appearance}}, human_key
    )
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(
            bad_digest_approval, trusted_keys=known, local_human_session_verifier=lambda _: True,
            expected_open_gate=expected_tb_gate,
        )
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(
            valid, trusted_keys=known, local_human_session_verifier=lambda _: True,
            expected_open_gate={**expected_tb_gate, "manifest_revision": 2},
        )
    incomplete_approval = sign({**unsigned, "body": {"gate_type": "review_attestation"}}, human_key)
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(
            incomplete_approval, trusted_keys=known, local_human_session_verifier=lambda _: True,
            expected_open_gate=expected_tb_gate,
        )
    wrong_gate_approval = sign(
        {**unsigned, "body": {**valid_approval_body, "gate_type": "order_draft"}}, human_key
    )
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(
            wrong_gate_approval, trusted_keys=known, local_human_session_verifier=lambda _: True,
            expected_open_gate={**expected_tb_gate, "gate_type": "order_draft"},
        )

    # Relay-signed /v1/human/actions approval (target_id="appearance") verifies ONLY with local human session + matching gate.
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(
            relay_signed_human_approval, trusted_keys=known, expected_open_gate=expected_tb_gate,
        )
    assert verify_inbound_relay_event(
        relay_signed_human_approval, trusted_keys=known,
        local_human_session_verifier=lambda e: e == relay_signed_human_approval,
        expected_open_gate=expected_tb_gate,
    ) == relay_signed_human_approval

    # Relay key cannot impersonate an agent sender.
    relay_forged_agent = sign(
        {**unsigned, "sender": coord_agent, "type": "status", "body": {"code": "reminder"}}, relay_key
    )
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(relay_forged_agent, trusted_keys=known)

    # manifest_update is permitted on tb_case_appearance (closed body without inner thread_id),
    # rejected if body includes forbidden inner thread_id or on actionable_finding (rule.thread_kinds).
    valid_manifest_body = {k: v for k, v in manifest_payload().items() if k != "thread_id"}
    bridge_manifest = sign(
        {**unsigned, "sender": BRIDGE, "type": "manifest_update", "hop_count": 0, "body": valid_manifest_body},
        keypair,
    )
    assert verify_inbound_relay_event(bridge_manifest, trusted_keys=known) == bridge_manifest
    manifest_with_inner_tid = sign(
        {**unsigned, "sender": BRIDGE, "type": "manifest_update", "hop_count": 0, "body": manifest_payload()},
        keypair,
    )
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(manifest_with_inner_tid, trusted_keys=known)
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(bridge_manifest, trusted_keys=known, thread_kind="actionable_finding")

    # Closed schema checks reject short/newline idempotency_key, extra sender keys, hop_count > 1 on TB, and agent provenance.
    for bad_env in (
        sign({**unsigned, "sender": coord_agent, "type": "status", "idempotency_key": "short", "body": {"code": "reminder"}}, coord_key),
        sign({**unsigned, "sender": coord_agent, "type": "status", "idempotency_key": "a" * 16 + "\n", "body": {"code": "reminder"}}, coord_key),
        sign({**unsigned, "sender": {**coord_agent, "extra": "x"}, "type": "status", "body": {"code": "reminder"}}, coord_key),
        sign({**unsigned, "sender": coord_agent, "type": "status", "hop_count": 2, "body": {"code": "reminder"}}, coord_key),
        sign({
            **unsigned, "sender": coord_agent, "type": "status",
            "provenance": {"model": "test"}, "body": {"code": "reminder"},
        }, coord_key),
    ):
        with pytest.raises(InboundAuthorityError):
            verify_inbound_relay_event(bad_env, trusted_keys=known)

    # Accountable receipt (status.acknowledged) requires eligible LIP credential + display name,
    # and human-key-signed acknowledgments must match the registered key holder's name and credential.
    ack_bad_cred = sign({
        **unsigned, "sender": ack_sender, "type": "status",
        "body": {"code": "acknowledged", "actor_display": "Pat Lee", "actor_credential": "RN"},
    }, relay_key)
    ack_missing_display = sign({
        **unsigned, "sender": ack_sender, "type": "status",
        "body": {"code": "acknowledged", "actor_display": "   ", "actor_credential": "MD"},
    }, relay_key)
    ack_spoofed_display = sign({
        **unsigned, "sender": ack_sender, "type": "status",
        "body": {"code": "acknowledged", "actor_display": "Dr. Other Clinician", "actor_credential": "MD"},
    }, ack_key)
    ack_spoofed_cred = sign({
        **unsigned, "sender": ack_sender, "type": "status",
        "body": {"code": "acknowledged", "actor_display": "Dr. Pat Lee", "actor_credential": "DO"},
    }, ack_key)
    ack_valid_relay = sign({
        **unsigned, "sender": ack_sender, "type": "status",
        "body": {"code": "acknowledged", "actor_display": "Dr. Pat Lee", "actor_credential": "MD"},
    }, relay_key)
    ack_valid_human_key = sign({
        **unsigned, "sender": ack_sender, "type": "status",
        "body": {"code": "acknowledged", "actor_display": "Dr. Pat Lee", "actor_credential": "MD"},
    }, ack_key)
    ack_on_call_role = sign({
        **unsigned,
        "sender": {"participant_id": "synthetic-oncall-md", "actor_type": "human", "role": "department_on_call"},
        "type": "status",
        "body": {"code": "acknowledged", "actor_display": "Dr. On Call", "actor_credential": "MD"},
    }, relay_key)
    for bad_ack in (ack_bad_cred, ack_missing_display, ack_spoofed_display, ack_spoofed_cred, ack_on_call_role):
        with pytest.raises(InboundAuthorityError):
            verify_inbound_relay_event(
                bad_ack, trusted_keys=known, thread_kind="actionable_finding",
                local_human_session_verifier=lambda _: True,
            )
    for good_ack in (ack_valid_relay, ack_valid_human_key):
        assert verify_inbound_relay_event(
            good_ack, trusted_keys=known, thread_kind="actionable_finding",
            local_human_session_verifier=lambda e, expected=good_ack: e == expected,
        ) == good_ack

    for forged in (bad_signature, sign(unsigned, attacker), {**valid, "body": {"review_attested": True}}):
        with pytest.raises(InboundAuthorityError):
            apply(forged)
    for field in protected:
        with pytest.raises(InboundAuthorityError):
            apply(sign({**unsigned, "body": {**valid_approval_body, field: True}}, human_key))
        with pytest.raises(InboundAuthorityError):
            apply(sign({**unsigned, "type": "status", "body": {"code": "reminder", "nested": [{"path": f"/{field}"}]}}, human_key))
    for gate in ("review_attestation", "identity_confirmation", "agenda_publication"):
        with pytest.raises(InboundAuthorityError):
            apply(sign({**unsigned, "type": "status", "body": {"code": "reminder", "gate_type": gate}}, human_key))
    assert not any(protected.values())

    ordinary_human = sign({**unsigned, "type": "status", "body": {"code": "reminder"}}, human_key)
    human_answer = sign({**unsigned, "type": "answer", "body": {"text": "Clinician answer"}}, human_key)
    for claimed_human in (ordinary_human, human_answer):
        with pytest.raises(InboundAuthorityError):
            verify_inbound_relay_event(claimed_human, trusted_keys=known)
    assert verify_inbound_relay_event(
        ordinary_human, trusted_keys=known, local_human_session_verifier=lambda e: e == ordinary_human
    ) == ordinary_human

    # Visibility scope and TB thread allowlist are enforced: all_participants proposal is rejected.
    broad_proposal = sign({
        **unsigned, "sender": coord_agent, "type": "proposal",
        "visibility": {"scope": "all_participants"}, "body": {"kind": "review_duplicate"},
    }, coord_key)
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(broad_proposal, trusted_keys=known)

    # Bound agent key cannot impersonate system/relay close or another agent participant_id.
    forged_system_close = sign({**unsigned, "sender": relay_sender, "type": "close", "body": {"reason": "timeout"}}, coord_key)
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(forged_system_close, trusted_keys=known)
    forged_peer_agent = sign({
        **unsigned, "sender": {**coord_agent, "participant_id": "other-agent"},
        "type": "status", "body": {"code": "reminder"},
    }, coord_key)
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(forged_peer_agent, trusted_keys=known)

    # Relay system close is rejected on TB threads, allowed on actionable_finding (except human_withdraw).
    relay_close_ok = sign(
        {**unsigned, "sender": relay_sender, "type": "close", "body": {"reason": "policy_closes_on_ack"}},
        relay_key,
    )
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(relay_close_ok, trusted_keys=known)
    assert verify_inbound_relay_event(
        relay_close_ok, trusted_keys=known, thread_kind="actionable_finding"
    ) == relay_close_ok
    relay_human_withdraw = sign(
        {**unsigned, "sender": relay_sender, "type": "close", "body": {"reason": "human_withdraw"}},
        relay_key,
    )
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(relay_human_withdraw, trusted_keys=known, thread_kind="actionable_finding")

    # Valid bound coordinator agent events pass; human/relay-only events signed by agent fail.
    agent_reminder = sign({**unsigned, "sender": coord_agent, "type": "status", "body": {"code": "reminder"}}, coord_key)
    assert verify_inbound_relay_event(agent_reminder, trusted_keys=known) == agent_reminder
    agent_proposed_answer = sign({
        **unsigned, "sender": coord_agent, "type": "answer",
        "body": {"answered_by": "agent_proposed", "text": "Proposed draft"},
    }, coord_key)
    assert verify_inbound_relay_event(agent_proposed_answer, trusted_keys=known) == agent_proposed_answer
    for forbidden_agent in (
        {"type": "answer", "body": {"text": "Forged answer"}},
        {"type": "finding", "body": {"category": "CAT1"}},
        {"type": "patient_instruction", "body": {"text": "Take meds"}},
        {"type": "status", "body": {"code": "acknowledged"}},
        {"type": "status", "body": {"code": "result_communicated"}},
        {"type": "status", "body": {"code": "report_signed"}},
        {"type": "close", "body": {"reason": "done"}},
        {"type": "handoff", "body": {"to": "oncall"}},
        {"type": "question", "body": {"item_id": "q1"}},
    ):
        with pytest.raises(InboundAuthorityError):
            verify_inbound_relay_event(
                sign({**unsigned, "sender": coord_agent, **forbidden_agent}, coord_key),
                trusted_keys=known, local_human_session_verifier=lambda _: True,
            )
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(
            valid, trusted_keys=known, local_human_session_verifier=lambda _: False,
            expected_open_gate=expected_tb_gate,
        )
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(
            valid, local_human_session_verifier=lambda _: True,
            expected_open_gate=expected_tb_gate,
        )
    with pytest.raises(InboundAuthorityError):
        verify_inbound_relay_event(
            sign({**unsigned, "sender": BRIDGE}, keypair), trusted_keys=known,
            local_human_session_verifier=lambda _: True,
            expected_open_gate=expected_tb_gate,
        )
    assert verify_inbound_relay_event(
        valid, trusted_keys=known, local_human_session_verifier=lambda e: e == valid,
        expected_open_gate=expected_tb_gate,
    ) == valid


async def test_real_postgres_relay_v120_withdraw_and_audit(client, tmp_path, keypair):
    def login(principal):
        response = client.post("/v1/dev/login", json=principal)
        assert response.status_code == 200, response.text
        return response.json()["token"]

    admin = {"Authorization": f"Bearer {login({'participant_id': 'pr10-admin', 'role': 'admin'})}"}
    response = client.post("/v1/directory/agents", headers=admin, json={
        **BRIDGE, "agent_id": "pr10-tb-bridge", "public_jwk": keypair.public_jwk(),
        "agent_card": {"name": "Synthetic outbox bridge"},
    })
    assert response.status_code == 201, response.text
    response = client.post("/v1/admin/board-assignments", headers=admin, json={
        "participant_id": BRIDGE["participant_id"], "role": BRIDGE["role"], "kid": keypair.kid,
        "board_ref_hash": subject()["board_ref_hash"],
    })
    assert response.status_code == 200 and response.json() == {"active": True}
    token = login({**BRIDGE, "kid": keypair.kid})
    results = []

    async def forward(request):
        response = await asyncio.to_thread(
            client.request, request.method, str(request.url), headers=dict(request.headers), content=request.content,
        )
        results.append((request.method, request.url.path, response.status_code))
        return httpx.Response(response.status_code, content=response.content)

    db_path = tmp_path / "outbox.sqlite"
    async with HilumClient("http://testserver", token, transport=httpx.MockTransport(forward)) as session:
        queue = HilumOutboxClient(db_path, client=session, **credentials(keypair))
        tid = await queue.enqueue("thread_create", create_payload())
        event_id = await queue.enqueue("manifest_update", manifest_payload(tid))
        assert await queue.flush() == {"status": "flushed", "delivered": 2, "retry": 0}
        assert results == [("GET", CARD, 200), ("POST", THREADS, 201), ("POST", f"{THREADS}/{tid}/messages", 202)]
        assert row(db_path, event_id)["status"] == "DELIVERED"
        projection = await session.get_thread(tid)
        assert projection["contract_version"] == "1.2.0"
        assert projection["state"] == "CREATED"
        assert projection["manifest_revision"] == 1
        backlog = await session.list_messages(tid)
        envelope = backlog["messages"][0]["envelope"]
        assert envelope["idempotency_key"] == event_id and envelope["body"]["action"] == "withdraw"
        audit = await session.verify_audit()
        assert audit["ok"] is True, audit


async def test_real_postgres_relay_stale_manifest_update_unblocks_later_withdrawal(client, tmp_path, keypair):
    def login(principal):
        response = client.post("/v1/dev/login", json=principal)
        assert response.status_code == 200, response.text
        return response.json()["token"]

    coord_human = {"participant_id": "pr10-tb-coord-human", "role": "tb_coordinator", "actor_type": "human"}
    admin = {"Authorization": f"Bearer {login({'participant_id': 'pr10-admin', 'role': 'admin'})}"}
    assert client.post("/v1/directory/agents", headers=admin, json={
        **BRIDGE, "agent_id": "pr10-tb-bridge-stale", "public_jwk": keypair.public_jwk(),
        "agent_card": {"name": "Synthetic outbox bridge"},
    }).status_code == 201
    for assignment in (
        {"participant_id": BRIDGE["participant_id"], "role": BRIDGE["role"], "kid": keypair.kid},
        {"participant_id": coord_human["participant_id"], "role": coord_human["role"], "kid": "hilum-relay"},
    ):
        assert client.post("/v1/admin/board-assignments", headers=admin, json={
            **assignment, "board_ref_hash": subject()["board_ref_hash"],
        }).status_code == 200

    bridge_token = login({**BRIDGE, "kid": keypair.kid})
    coord_headers = {"Authorization": f"Bearer {login({'participant_id': coord_human['participant_id'], 'role': coord_human['role']})}"}

    async def forward(request):
        response = await asyncio.to_thread(
            client.request, request.method, str(request.url), headers=dict(request.headers), content=request.content,
        )
        return httpx.Response(response.status_code, content=response.content)

    db_path = tmp_path / "stale_recovery.sqlite"
    payload = {**create_payload(), "participants": [BRIDGE.copy(), coord_human.copy()]}
    async with HilumClient("http://testserver", bridge_token, transport=httpx.MockTransport(forward)) as session:
        queue = HilumOutboxClient(db_path, client=session, **credentials(keypair))
        tid = await queue.enqueue("thread_create", payload)
        assert await queue.flush() == {"status": "flushed", "delivered": 1, "retry": 0}

        # Human coordinator advances the relay directly to manifest_revision=2.
        advance = client.post(
            "/v1/human/actions", headers=coord_headers,
            json={
                "thread_id": tid, "action": "post", "type": "manifest_update",
                "body": {
                    "action": "reorder_unpresented",
                    "board_ref_hash": subject()["board_ref_hash"],
                    "appearance_ref_hash": subject()["appearance_ref_hash"],
                    "manifest_revision": 2,
                    "order_index": 3,
                    "reason_code": "agenda_reordered",
                },
            },
        )
        assert advance.status_code == 202, advance.text

        # Bridge queues an obsolete rev-1 update followed by a rev-3 withdrawal.
        stale_id = await queue.enqueue("manifest_update", {
            **manifest_payload(tid, revision=1), "action": "reorder_unpresented",
            "order_index": 1, "reason_code": "agenda_reordered",
        })
        withdraw_id = await queue.enqueue("manifest_update", manifest_payload(tid, revision=3))
        summary = await queue.flush()
        assert summary == {
            "status": "flushed", "delivered": 1, "retry": 0,
            "superseded": 1, "superseded_event_ids": [stale_id],
        }
        assert row(db_path, stale_id)["status"] == "SUPERSEDED"
        assert row(db_path, withdraw_id)["status"] == "DELIVERED"
        assert row(db_path, withdraw_id)["wire_sequence"] == 1
        projection = await session.get_thread(tid)
        assert projection["manifest_revision"] == 3
        backlog = await session.list_messages(tid)
        bridge_msgs = [m["envelope"] for m in backlog["messages"] if m["envelope"]["sender"]["role"] == "tb_bridge"]
        assert len(bridge_msgs) == 1
        assert bridge_msgs[0]["sequence"] == 1
        assert bridge_msgs[0]["body"]["action"] == "withdraw"
        assert bridge_msgs[0]["body"]["manifest_revision"] == 3
        audit = await session.verify_audit()
        assert audit["ok"] is True, audit

        # A permanent 422 on a manifest_update (e.g. mismatched appearance_ref_hash) is REJECTED
        # and does not block a later valid manifest_update or break sender sequencing.
        bad_id = await queue.enqueue("manifest_update", {
            **manifest_payload(tid, revision=4), "appearance_ref_hash": "f" * 64,
        })
        good_id = await queue.enqueue("manifest_update", {
            **manifest_payload(tid, revision=4), "action": "add_late", "reason_code": "late_addition",
        })
        summary2 = await queue.flush()
        assert summary2 == {
            "status": "flushed", "delivered": 1, "retry": 0,
            "rejected": 1, "rejected_event_ids": [bad_id],
        }
        assert row(db_path, bad_id)["status"] == "REJECTED"
        assert row(db_path, bad_id)["last_error"] == "relay_http_422"
        assert row(db_path, good_id)["status"] == "DELIVERED"
        assert row(db_path, good_id)["wire_sequence"] == 2
        assert (await session.verify_audit())["ok"] is True


def test_outbox_imports_cleanly_in_zero_daemon_subprocess():
    root = Path(__file__).resolve().parents[4]
    env = {**os.environ, "PYTHONPATH": str(root / "packages/hilum-core/src")}
    code = """
import ast
import sys
from pathlib import Path

from hilum_core import outbox

forbidden = {"hilum", "fastapi", "psycopg", "httpx", "uvicorn", "pydicom", "openai", "anthropic", "google"}
assert not (forbidden & {name.split(".")[0] for name in sys.modules})
stdlib = {
    "sqlite3", "asyncio", "json", "os", "re", "secrets", "datetime", "pathlib",
    "typing", "uuid", "zoneinfo", "jsonschema", "referencing",
}
for node in ast.walk(ast.parse(Path(outbox.__file__).read_text())):
    if isinstance(node, ast.Import):
        assert {alias.name for alias in node.names} <= stdlib
    if isinstance(node, ast.ImportFrom):
        assert (node.level == 1 and node.module in {"jcs", "crypto"}) or node.module in stdlib
"""
    result = subprocess.run([sys.executable, "-B", "-c", code], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


async def test_outbox_permanent_4xx_rejected_and_auth_403_bounded(tmp_path, keypair):
    class Permanent4xxTransport:
        def __init__(self, status, code=None, *, get_status=404):
            self.status = status
            self.code = code
            self.get_status = get_status
            self.posts = 0
            self.requests = 0

        async def request(self, method, path, *, payload=None):
            if path == CARD:
                return {"supported_contract_versions": ["1.2.0"]}
            self.requests += 1
            if method == "GET" and path.endswith("/messages"):
                return {"messages": []}
            if method == "GET":
                if self.get_status == 200:
                    return {"manifest_revision": 0}
                raise RelayTransportError(self.get_status)
            self.posts += 1
            raise RelayTransportError(self.status, self.code)

    # 400 and 404 reject immediately on thread_create without looping.
    for status in (400, 404):
        db_case = tmp_path / f"outbox_{status}.sqlite"
        transport = Permanent4xxTransport(status)
        queue = OpaqueOutbox(db_case, **credentials(keypair), transport=transport)
        eid = await queue.enqueue("thread_create", create_payload())
        summary = await queue.flush()
        assert summary["rejected"] == 1 and summary["rejected_event_ids"] == [eid]
        assert row(db_case, eid)["status"] == "REJECTED"
        assert row(db_case, eid)["last_error"] == f"relay_http_{status}"
        assert transport.posts == 1

    # Non-reconcilable manifest_update 409 (e.g., withdrawn thread with lower revision) rejects immediately.
    db_409 = tmp_path / "outbox_409.sqlite"
    transport_409 = Permanent4xxTransport(409, "SUBJECT_CHANGED", get_status=200)
    queue_409 = OpaqueOutbox(db_409, **credentials(keypair), transport=transport_409)
    eid_409 = await queue_409.enqueue("manifest_update", manifest_payload(revision=2))
    s_409 = await queue_409.flush()
    assert s_409["rejected"] == 1 and s_409["rejected_event_ids"] == [eid_409]
    assert row(db_409, eid_409)["status"] == "REJECTED"
    assert row(db_409, eid_409)["last_error"] == "relay_http_409"
    assert transport_409.posts == 1

    # 403 retries up to max_auth_retries then transitions to terminal REJECTED.
    db_path = tmp_path / "outbox_403.sqlite"
    transport_403 = Permanent4xxTransport(403, get_status=403)
    queue_403 = OpaqueOutbox(
        db_path, **credentials(keypair), transport=transport_403, max_auth_retries=2,
    )
    eid_403 = await queue_403.enqueue("thread_create", create_payload())
    s1 = await queue_403.flush()
    assert s1["retry"] == 1 and row(db_path, eid_403)["status"] == "RETRY"
    s2 = await queue_403.flush()
    assert s2["rejected"] == 1 and s2["rejected_event_ids"] == [eid_403]
    assert row(db_path, eid_403)["status"] == "REJECTED"
    assert row(db_path, eid_403)["last_error"] == "relay_http_403_exhausted"
    s3 = await queue_403.flush()
    assert s3["delivered"] == 0 and s3["retry"] == 0 and transport_403.requests == 2


class RejectCreateTransport:
    def __init__(self):
        self.posts = 0

    async def request(self, method, path, *, payload=None):
        if path == CARD:
            return {"supported_contract_versions": ["1.2.0"]}
        self.posts += 1
        raise RelayTransportError(422)


async def test_late_manifest_inherits_terminal_create_rejection(tmp_path, keypair):
    db = tmp_path / "late.sqlite"
    relay = RejectCreateTransport()
    queue = OpaqueOutbox(db, **credentials(keypair), transport=relay)
    tid = str(uuid4())
    create = await queue.enqueue("thread_create", {**create_payload(), "thread_id": tid})
    assert (await queue.flush())["rejected_event_ids"] == [create]

    queue = OpaqueOutbox(db, **credentials(keypair), transport=relay)
    payload = manifest_payload(tid)
    dep = await queue.enqueue("manifest_update", payload)
    stored = row(db, dep)
    assert (stored["status"], stored["last_error"], stored["attempts"]) == ("REJECTED", "thread_create_rejected", 0)
    assert await queue.enqueue("manifest_update", payload, event_id=dep) == dep
    with pytest.raises(ValueError, match="another payload"):
        await queue.enqueue("manifest_update", manifest_payload(tid, revision=2), event_id=dep)
    with pytest.raises(OutboundDisclosureError):
        await queue.enqueue("manifest_update", {**payload, "mrn": MRN})
    assert await queue.flush() == {"status": "flushed", "delivered": 0, "retry": 0}
    assert relay.posts == 1 and row(db, dep) == stored


@pytest.mark.parametrize("enabled", [True, False])
async def test_flush_repairs_stranded_manifest_once(tmp_path, keypair, monkeypatch, enabled):
    db = tmp_path / "stranded.sqlite"
    relay = RejectCreateTransport()
    queue = OpaqueOutbox(db, **credentials(keypair), transport=relay)
    tid = await queue.enqueue("thread_create", create_payload())
    pending = await queue.enqueue("manifest_update", manifest_payload(tid))
    retry = await queue.enqueue("manifest_update", manifest_payload(tid, revision=2))
    # Reproduce a crash after the old parent-only commit, with a stale lease on a retry.
    tamper(db, "UPDATE outbox SET status='REJECTED' WHERE event_id=?", (tid,))
    tamper(db, """UPDATE outbox SET status='RETRY', claimed_by='old', claimed_at=1, wire_sequence=1,
                  signed_envelope_json='{}', signed_at='old' WHERE event_id=?""", (retry,))
    monkeypatch.setenv("TBP_HILUM_BRIDGE_ENABLED", "1" if enabled else "0")
    summary = await queue.flush()
    assert summary["rejected"] == 2 and summary["rejected_event_ids"] == [pending, retry]
    for dep in (pending, retry):
        stored = row(db, dep)
        assert stored["status"] == "REJECTED" and stored["last_error"] == "thread_create_rejected"
        assert all(stored[k] is None for k in ("claimed_by", "claimed_at", "wire_sequence", "signed_envelope_json", "signed_at"))
    assert "rejected" not in await queue.flush()
    assert relay.posts == 0


async def test_create_rejection_rolls_back_if_cascade_aborts(tmp_path, keypair):
    db = tmp_path / "atomic.sqlite"
    queue = OpaqueOutbox(db, **credentials(keypair), transport=RejectCreateTransport())
    tid = await queue.enqueue("thread_create", create_payload())
    dep = await queue.enqueue("manifest_update", manifest_payload(tid))
    tamper(db, """CREATE TRIGGER abort_cascade BEFORE UPDATE OF status ON outbox
                  WHEN NEW.sequence > 0 AND NEW.status='REJECTED'
                  BEGIN SELECT RAISE(ABORT, 'cascade interrupted'); END""", ())
    with pytest.raises(sqlite3.IntegrityError, match="cascade interrupted"):
        await queue.flush()
    parent = row(db, tid)
    assert parent["status"] == "RETRY" and parent["claimed_by"]
    assert row(db, dep)["status"] == "PENDING"
    tamper(db, "DROP TRIGGER abort_cascade", ())
    tamper(db, "UPDATE outbox SET claimed_at=0 WHERE event_id=?", (tid,))
    assert (await queue.flush())["rejected_event_ids"] == [tid, dep]


async def test_standalone_manifest_needs_no_local_create(tmp_path, keypair):
    db = tmp_path / "standalone.sqlite"
    relay = MockRelay(keypair)
    async with relay.client() as http:
        queue = HilumOutboxClient(db, client=http, **credentials(keypair))
        dep = await queue.enqueue("manifest_update", manifest_payload())
        assert row(db, dep)["status"] == "PENDING"
        assert await queue.flush() == {"status": "flushed", "delivered": 1, "retry": 0}
    assert list(relay.messages) == [dep]
    assert row(db, dep)["status"] == "DELIVERED"


async def test_outbox_cascades_rejected_thread_create_separates_5xx_and_holds_ambiguous_seq(tmp_path, keypair):
    # M1: terminal rejection of thread_create cascades REJECTED to queued dependent manifest_updates.
    db_m1 = tmp_path / "cascade.sqlite"
    t_m1 = RejectCreateTransport()
    q_m1 = OpaqueOutbox(db_m1, **credentials(keypair), transport=t_m1)
    tid = await q_m1.enqueue("thread_create", create_payload())
    dep = await q_m1.enqueue("manifest_update", manifest_payload(tid, revision=1))
    s_m1 = await q_m1.flush()
    assert s_m1["rejected"] == 2 and s_m1["rejected_event_ids"] == [tid, dep]
    assert row(db_m1, dep)["status"] == "REJECTED"
    assert row(db_m1, dep)["last_error"] == "thread_create_rejected"
    assert t_m1.posts == 1

    # M2: transient 503 outages do not consume the max_auth_retries budget.
    class MixedOutageTransport:
        def __init__(self):
            self.outcomes = [RelayTransportError(503), RelayTransportError(403), {"thread_id": None}]
            self.calls = 0

        async def request(self, method, path, *, payload=None):
            if path == CARD:
                return {"supported_contract_versions": ["1.2.0"]}
            if method == "GET":
                raise RelayTransportError(404)
            outcome = self.outcomes[self.calls]
            self.calls += 1
            if isinstance(outcome, Exception):
                raise outcome
            return {"thread_id": payload["thread_id"]}

    db_m2 = tmp_path / "mixed_5xx_403.sqlite"
    t_m2 = MixedOutageTransport()
    q_m2 = OpaqueOutbox(db_m2, **credentials(keypair), transport=t_m2, max_auth_retries=2)
    eid_m2 = await q_m2.enqueue("thread_create", create_payload())
    assert (await q_m2.flush()) == {"status": "local_only", "reason": "relay_unavailable"}
    assert row(db_m2, eid_m2)["status"] == "RETRY" and row(db_m2, eid_m2)["auth_failures"] == 0
    s_403 = await q_m2.flush()
    assert s_403["retry"] == 1 and row(db_m2, eid_m2)["status"] == "RETRY"
    assert row(db_m2, eid_m2)["auth_failures"] == 1
    s_ok = await q_m2.flush()
    assert s_ok == {"status": "flushed", "delivered": 1, "retry": 0}
    assert row(db_m2, eid_m2)["status"] == "DELIVERED"

    # B5: lost POST response followed by 403 exhaustion on reconciliation preserves wire_sequence
    # and holds later manifest_updates instead of reusing sequence 1.
    class AmbiguousSeqTransport:
        def __init__(self):
            self.phase = "drop_post"
            self.posted_sequences = []

        async def request(self, method, path, *, payload=None):
            if path == CARD:
                return {"supported_contract_versions": ["1.2.0"]}
            if method == "POST":
                self.posted_sequences.append(payload["sequence"])
                if self.phase == "drop_post":
                    self.phase = "forbid_reconcile"
                    raise RelayTransportError()
                return {"thread_id": payload["thread_id"], "message_id": payload["message_id"], "relay_seq": 2, "audit_hash": "a" * 64}
            if method == "GET" and path.endswith("/messages"):
                raise RelayTransportError(403)
            return {}

    db_b5 = tmp_path / "ambiguous_seq.sqlite"
    t_b5 = AmbiguousSeqTransport()
    q_b5 = OpaqueOutbox(db_b5, **credentials(keypair), transport=t_b5, max_auth_retries=2)
    ambig_tid = str(uuid4())
    e1 = await q_b5.enqueue("manifest_update", manifest_payload(ambig_tid, revision=1))
    e2 = await q_b5.enqueue("manifest_update", manifest_payload(ambig_tid, revision=2))
    assert (await q_b5.flush()) == {"status": "local_only", "reason": "relay_unavailable"}
    assert row(db_b5, e1)["wire_sequence"] == 1 and row(db_b5, e1)["signed_envelope_json"] is not None
    assert (await q_b5.flush())["retry"] == 1
    s_exhaust = await q_b5.flush()
    assert s_exhaust["rejected"] == 1 and s_exhaust["rejected_event_ids"] == [e1]
    assert row(db_b5, e1)["status"] == "REJECTED"
    assert row(db_b5, e1)["last_error"] == "relay_http_403_ambiguous_exhausted"
    assert row(db_b5, e1)["wire_sequence"] == 1
    assert row(db_b5, e1)["signed_envelope_json"] is not None
    # Subsequent flush must NOT dispatch e2 with a reused wire_sequence=1.
    assert (await q_b5.flush()) == {"status": "flushed", "delivered": 0, "retry": 0}
    assert row(db_b5, e2)["status"] == "PENDING"
    assert t_b5.posted_sequences == [1]

    # M6: A first-time POST rejected with 409 SUBJECT_CHANGED where _find_message confirms absence
    # is NOT an ambiguous delivery even if the subsequent GET /threads/{id} fails with 403; after
    # exhausting auth retries, wire_sequence is cleared so a later withdrawal delivers at seq 1.
    class Definite409Then403Transport:
        def __init__(self):
            self.forbid_thread_get = True
            self.delivered_sequences = []

        async def request(self, method, path, *, payload=None):
            if path == CARD:
                return {"supported_contract_versions": ["1.2.0"]}
            if method == "GET" and path.endswith("/messages"):
                return {"messages": []}
            if method == "GET":
                if self.forbid_thread_get:
                    raise RelayTransportError(403)
                return {"manifest_revision": 0}
            if method == "POST":
                if payload["body"]["manifest_revision"] == 1:
                    raise RelayTransportError(409, "SUBJECT_CHANGED")
                self.delivered_sequences.append(payload["sequence"])
                return {
                    "thread_id": payload["thread_id"], "message_id": payload["message_id"],
                    "relay_seq": 2, "audit_hash": "b" * 64,
                }
            return {}

    db_m6 = tmp_path / "definite_409_403.sqlite"
    t_m6 = Definite409Then403Transport()
    q_m6 = OpaqueOutbox(db_m6, **credentials(keypair), transport=t_m6, max_auth_retries=2)
    m6_tid = str(uuid4())
    stale_e = await q_m6.enqueue("manifest_update", manifest_payload(m6_tid, revision=1))
    withdraw_e = await q_m6.enqueue("manifest_update", manifest_payload(m6_tid, revision=2))
    assert (await q_m6.flush())["retry"] == 1
    assert row(db_m6, stale_e)["wire_sequence"] is None
    s_m6 = await q_m6.flush()
    assert s_m6["rejected"] == 1 and s_m6["rejected_event_ids"] == [stale_e]
    assert s_m6["delivered"] == 1
    assert row(db_m6, stale_e)["status"] == "REJECTED" and row(db_m6, stale_e)["wire_sequence"] is None
    assert row(db_m6, withdraw_e)["status"] == "DELIVERED"
    assert t_m6.delivered_sequences == [1]
