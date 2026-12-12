import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest

from hilum.sdk.py import Ed25519KeyPair, HilumClient, verify_envelope

SENDER = {"participant_id": "synthetic-user", "actor_type": "human", "role": "radiologist"}
AUTHN = {
    "issuer": "urn:hilum:synthetic",
    "subject_sha256": "0" * 64,
    "auth_time": "2026-11-17T14:00:01Z",
    "method": "dev_jwt",
}


async def test_concurrent_sends_lock_by_thread_and_audience():
    keypair = Ed25519KeyPair.generate("synthetic")
    clinical_started = asyncio.Event()
    other_finished = asyncio.Event()
    sequences = {}

    async def handle(request):
        envelope = json.loads(request.content)
        assert request.url.path == f"/v1/threads/{envelope['thread_id']}/messages"
        assert verify_envelope(envelope, keypair.public_jwk())
        visibility = envelope["visibility"]
        key = (envelope["thread_id"], visibility["scope"], tuple(sorted(visibility.get("roles", []))))
        seen = sequences.setdefault(key, [])
        sequence = envelope["sequence"]
        if key == ("thread", "clinical_only", ()) and sequence == 1:
            clinical_started.set()
            await asyncio.wait_for(other_finished.wait(), 2)
        if sequence != len(seen) + 1:
            return httpx.Response(409, json={"code": "REPLAY"})
        seen.append(sequence)
        return httpx.Response(201, json={"sequence": sequence})

    async with HilumClient(
        "https://relay.example", keypair=keypair, sender=SENDER, authn=AUTHN,
        transport=httpx.MockTransport(handle),
    ) as client:
        first = asyncio.create_task(client.send_message("thread", "status", {"state": "CREATED"}))
        await asyncio.wait_for(clinical_started.wait(), 2)
        peers = asyncio.gather(*(
            client.send_message("thread", "status", {"state": "CREATED"}) for _ in range(7)
        ))
        try:
            await asyncio.gather(*(
                client.send_message("thread", "status", {}, {"scope": "all_participants"})
                for _ in range(4)
            ), client.send_message("other-thread", "status", {}))
        finally:
            other_finished.set()
        await asyncio.gather(first, peers)
        await asyncio.gather(*(
            client.send_message("thread", "status", {}, {"scope": "clinical_only", "roles": roles})
            for roles in (["radiologist", "ordering_provider"], ["ordering_provider", "radiologist"])
        ))
    assert sequences == {
        ("thread", "clinical_only", ()): list(range(1, 9)),
        ("thread", "all_participants", ()): list(range(1, 5)),
        ("other-thread", "clinical_only", ()): [1],
        ("thread", "clinical_only", ("ordering_provider", "radiologist")): [1, 2],
    }


async def test_http_helpers():
    requests = []

    def handle(request):
        assert request.headers["Authorization"] == "Bearer synthetic"
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.raw_path.decode(), body))
        if request.url.path.endswith("/revoke"):
            return httpx.Response(204)
        return httpx.Response(200, json={"ok": True})

    async with HilumClient(
        "https://relay.example", "synthetic", transport=httpx.MockTransport(handle)
    ) as client:
        assert await client.healthz() == {"ok": True}
        await client.readyz()
        await client.get_agent_card()
        await client.get_jwks()
        await client.list_agents()
        await client.register_agent({"name": "synthetic"})
        await client.create_thread({"accession": "SYN & 1"})
        await client.list_threads(accession="SYN & 1")
        await client.get_thread("thread")
        signed = {"message_id": "msg-1", "thread_id": "thread", "signature": {"jws": "head..sig"}}
        await client.send_signed_envelope("thread", signed)
        await client.send_a2a(signed)
        await client.list_messages("thread", after=0)
        await client.human_action("thread", {"action": "acknowledge"})
        await client.verify_audit("thread", 0, "abc")
        await client.create_enrollment({"party_id": "party"})
        assert await client.revoke_consent("party/a") is None
        with pytest.raises(ValueError, match="thread_id"):
            await client.send_signed_envelope("other", signed)

    assert requests == [
        ("GET", "/healthz", None),
        ("GET", "/readyz", None),
        ("GET", "/.well-known/agent-card.json", None),
        ("GET", "/v1/jwks", None),
        ("GET", "/v1/directory/agents", None),
        ("POST", "/v1/directory/agents", {"name": "synthetic"}),
        ("POST", "/v1/threads", {"accession": "SYN & 1"}),
        ("GET", "/v1/threads?accession=SYN+%26+1", None),
        ("GET", "/v1/threads/thread", None),
        ("POST", "/v1/threads/thread/messages", signed),
        (
            "POST",
            "/v1/a2a",
            {
                "jsonrpc": "2.0",
                "id": "msg-1",
                "method": "message/send",
                "params": {
                    "message": {
                        "parts": [
                            {
                                "mediaType": "application/vnd.hilum.thread-message+json",
                                "data": signed,
                            }
                        ]
                    }
                },
            },
        ),
        ("GET", "/v1/threads/thread/messages?after=0", None),
        ("POST", "/v1/human/actions", {"action": "acknowledge", "thread_id": "thread"}),
        ("GET", "/v1/audit/verify?thread_id=thread&checkpoint_length=0&checkpoint_head_hash=abc", None),
        ("POST", "/v1/enrollments", {"party_id": "party"}),
        ("POST", "/v1/consents/party%2Fa/revoke", None),
    ]


async def test_send_failure_releases_sequence_lock():
    sequences = []

    async def handle(request):
        sequences.append(json.loads(request.content)["sequence"])
        if len(sequences) == 1:
            raise httpx.ReadTimeout("synthetic timeout")
        return httpx.Response(201, json={"ok": True})

    async with HilumClient(
        "https://relay.example", keypair=Ed25519KeyPair.generate("synthetic"),
        sender=SENDER, authn=AUTHN, transport=httpx.MockTransport(handle),
    ) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.send_message("thread", "status", {})
        assert await client.send_message("thread", "status", {}) == {"ok": True}
    assert sequences == [1, 2]


async def test_websocket_subscriptions_authenticate_first(monkeypatch):
    opened = []

    class Socket:
        def __init__(self):
            self.sent = []

        async def send(self, frame):
            self.sent.append(json.loads(frame))

        async def __aiter__(self):
            assert self.sent[0] == {"type": "auth", "token": "synthetic"}
            yield '{"type":"event"}'

    @asynccontextmanager
    async def connect(url, *, open_timeout, proxy=True):
        opened.append((url, open_timeout, proxy))
        yield Socket()

    monkeypatch.setattr("hilum.sdk.py.client.connect", connect)
    async with HilumClient("https://relay.example/base/", "synthetic", timeout=2) as client:
        assert [frame async for frame in client.subscribe_thread(accession="SYN 1", after=0)] == [
            {"type": "event"}
        ]
        assert [frame async for frame in client.subscribe_role()] == [{"type": "event"}]

    assert opened == [
        ("wss://relay.example/base/v1/ws?accession=SYN+1&after=0", 2, None),
        ("wss://relay.example/base/v1/ws/role", 2, None),
    ]


async def test_client_ignores_ambient_proxy_environment(monkeypatch):
    import inspect
    from hilum.sdk.py import client as sdk_client

    assert "proxy" in inspect.signature(sdk_client.connect).parameters
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")

    ws_kwargs = []

    class Socket:
        async def send(self, _frame):
            return None

        async def __aiter__(self):
            yield '{"type":"ready"}'

    @asynccontextmanager
    async def connect(url, **kwargs):
        ws_kwargs.append((url, kwargs))
        yield Socket()

    monkeypatch.setattr("hilum.sdk.py.client.connect", connect)
    async with HilumClient("http://relay.example:8100", "synthetic", timeout=3) as client:
        assert client._http._trust_env is False
        assert [frame async for frame in client.subscribe_role()] == [{"type": "ready"}]

    assert ws_kwargs == [("ws://relay.example:8100/v1/ws/role", {"open_timeout": 3, "proxy": None})]


async def test_websocket_auth_response_timeout_raises(monkeypatch):
    sent_frames = []

    class HungSocket:
        async def send(self, frame):
            sent_frames.append(json.loads(frame))

        async def recv(self):
            await asyncio.Future()

        async def __aiter__(self):
            yield await self.recv()

    @asynccontextmanager
    async def connect(_url, **_kwargs):
        yield HungSocket()

    monkeypatch.setattr("hilum.sdk.py.client.connect", connect)
    async with HilumClient("https://relay.example", "synthetic", timeout=0.05) as client:
        with pytest.raises(TimeoutError):
            async for _ in client.subscribe_role():
                pass
        with pytest.raises(TimeoutError):
            async for _ in client.subscribe_thread(thread_id="thread-1", after=0):
                pass
    assert sent_frames[0] == {"type": "auth", "token": "synthetic"}


async def test_websocket_recv_yields_auth_then_stream_frames(monkeypatch):
    class RecvSocket:
        def __init__(self):
            self.sent = []
            self._frames = ['{"type":"authenticated"}', '{"type":"message","relay_seq":1}']

        async def send(self, frame):
            self.sent.append(json.loads(frame))

        async def recv(self):
            return self._frames.pop(0)

        async def __aiter__(self):
            while self._frames:
                yield self._frames.pop(0)

    @asynccontextmanager
    async def connect(_url, **_kwargs):
        yield RecvSocket()

    monkeypatch.setattr("hilum.sdk.py.client.connect", connect)
    async with HilumClient("https://relay.example", "synthetic", timeout=1.0) as client:
        frames = [frame async for frame in client.subscribe_role()]
    assert frames == [{"type": "authenticated"}, {"type": "message", "relay_seq": 1}]
