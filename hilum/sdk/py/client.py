"""Async HTTP and WebSocket client for the Hilum v1 relay."""

import asyncio
import inspect
import json
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from typing import Any, Literal, NotRequired, TypedDict
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedOK

from .crypto import Ed25519KeyPair, generate_nonce, sign_envelope
from .jcs import canonicalize_bytes

MessageType = Literal[
    "finding", "question", "answer", "symptom_report", "proposal", "order_draft",
    "approval_request", "approval", "patient_instruction", "status", "safety_net",
    "handoff", "close",
]
JSONObject = dict[str, Any]


class Sender(TypedDict):
    participant_id: str
    actor_type: Literal["human", "agent", "system"]
    role: str


class Authn(TypedDict):
    issuer: str
    subject_sha256: str
    auth_time: str
    method: Literal["oidc", "dev_jwt", "smart_pkce", "link+dob"]


class Visibility(TypedDict):
    scope: Literal["clinical_only", "all_participants"]
    roles: NotRequired[list[str]]


class HilumClient:
    """A relay session with an optional local signer.

    Share an instance among concurrent sends by the same sender. Callers
    supplying pre-signed envelopes manage their sequences.
    """

    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        *,
        keypair: Ed25519KeyPair | None = None,
        sender: Sender | None = None,
        authn: Authn | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.query or parsed.fragment:
            raise ValueError("Expected an HTTP(S) relay base URL without a query or fragment")
        self._ws_base = urlunsplit((
            "wss" if parsed.scheme == "https" else "ws", parsed.netloc,
            parsed.path.rstrip("/"), "", "",
        ))
        self._token = token
        self._timeout = timeout
        self._keypair = keypair
        self._sender = None if sender is None else sender.copy()
        self._authn = None if authn is None else authn.copy()
        self._seq_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._sequences: dict[tuple[str, str], int] = {}
        self._http = httpx.AsyncClient(
            base_url=base_url, transport=transport, timeout=timeout, trust_env=False,
            headers={"Authorization": f"Bearer {token}"} if token is not None else {},
        )

    async def __aenter__(self) -> "HilumClient":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(
        self, method: str, path: str, *,
        params: Mapping[str, str | int | None] | None = None,
        body: Mapping[str, Any] | None = None,
        envelope: JSONObject | None = None,
    ) -> Any:
        options: dict[str, Any] = {}
        if params is not None:
            options["params"] = {key: value for key, value in params.items() if value is not None}
        if body is not None:
            options["json"] = body
        if envelope is not None:
            options["content"] = canonicalize_bytes(envelope)
            options["headers"] = {"Content-Type": "application/json"}
        response = await self._http.request(method, path, **options)
        response.raise_for_status()
        return response.json() if response.content else None

    @staticmethod
    def _thread_path(thread_id: str) -> str:
        return f"/v1/threads/{quote(thread_id, safe='')}"

    async def healthz(self) -> JSONObject:
        return await self._request("GET", "/healthz")

    async def readyz(self) -> JSONObject:
        return await self._request("GET", "/readyz")

    async def get_agent_card(self) -> JSONObject:
        return await self._request("GET", "/.well-known/agent-card.json")

    async def get_jwks(self) -> JSONObject:
        return await self._request("GET", "/v1/jwks")

    async def list_agents(self) -> JSONObject | list[JSONObject]:
        return await self._request("GET", "/v1/directory/agents")

    async def register_agent(self, registration: Mapping[str, Any]) -> JSONObject:
        return await self._request("POST", "/v1/directory/agents", body=registration)

    async def create_thread(self, thread: Mapping[str, Any]) -> JSONObject:
        return await self._request("POST", "/v1/threads", body=thread)

    async def list_threads(
        self,
        *,
        accession: str | None = None,
        participant_id: str | None = None,
        state: str | None = None,
        patient_ref: str | None = None,
    ) -> JSONObject | list[JSONObject]:
        return await self._request(
            "GET",
            "/v1/threads",
            params={
                "accession": accession,
                "participant_id": participant_id,
                "state": state,
                "patient_ref": patient_ref,
            },
        )

    async def get_thread(self, thread_id: str) -> JSONObject:
        return await self._request("GET", self._thread_path(thread_id))

    async def send_message(
        self, thread_id: str, message_type: MessageType, body: JSONObject,
        visibility: Visibility | None = None, *, in_reply_to: str | None = None,
        idempotency_key: str | None = None, ack: JSONObject | None = None,
        provenance: JSONObject | None = None,
    ) -> JSONObject:
        if self._keypair is None or self._sender is None or self._authn is None:
            raise ValueError("send_message requires a keypair, sender, and authn")

        audience_visibility = visibility or {"scope": "clinical_only"}
        roles = audience_visibility.get("roles")
        audience = audience_visibility["scope"] + (":" + ",".join(sorted(roles)) if roles else "")
        key = (thread_id, audience)
        message_id = str(uuid4())
        envelope = json.loads(canonicalize_bytes({
            "contract_version": "1.1.0",
            "message_id": message_id,
            "thread_id": thread_id,
            "type": message_type,
            "sender": self._sender,
            "authn": self._authn,
            "visibility": audience_visibility,
            "idempotency_key": message_id if idempotency_key is None else idempotency_key,
            "body": body,
            **{name: value for name, value in {
                "in_reply_to": in_reply_to, "ack": ack, "provenance": provenance,
            }.items() if value is not None},
        }))
        async with self._seq_locks.setdefault(key, asyncio.Lock()):
            sequence = self._sequences.get(key, 0) + 1
            envelope.update(
                sequence=sequence, nonce=generate_nonce(),
                created_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            )
            signed = sign_envelope(envelope, self._keypair)
            # A response may be lost after the relay has accepted the sequence.
            self._sequences[key] = sequence
            return await self.send_signed_envelope(thread_id, signed)

    async def send_signed_envelope(self, thread_id: str, signed_envelope: JSONObject) -> JSONObject:
        if signed_envelope["thread_id"] != thread_id:
            raise ValueError("Envelope thread_id does not match the request")
        return await self._request(
            "POST", f"{self._thread_path(thread_id)}/messages", envelope=signed_envelope
        )

    async def send_a2a(
        self, signed_envelope: JSONObject, *, request_id: str | None = None
    ) -> JSONObject:
        payload: JSONObject = {
            "jsonrpc": "2.0",
            "id": request_id or str(signed_envelope.get("message_id") or uuid4()),
            "method": "message/send",
            "params": {
                "message": {
                    "parts": [
                        {
                            "mediaType": "application/vnd.hilum.thread-message+json",
                            "data": signed_envelope,
                        }
                    ]
                }
            },
        }
        return await self._request("POST", "/v1/a2a", envelope=payload)

    async def list_messages(
        self, thread_id: str, after: int | str | None = None
    ) -> JSONObject | list[JSONObject]:
        return await self._request(
            "GET", f"{self._thread_path(thread_id)}/messages", params={"after": after}
        )

    async def human_action(self, thread_id: str, action: Mapping[str, Any]) -> JSONObject:
        return await self._request(
            "POST", "/v1/human/actions", body={**action, "thread_id": thread_id}
        )

    async def verify_audit(
        self, thread_id: str | None = None, checkpoint_length: int | None = None,
        checkpoint_head_hash: str | None = None,
    ) -> JSONObject:
        return await self._request("GET", "/v1/audit/verify", params={
            "thread_id": thread_id, "checkpoint_length": checkpoint_length,
            "checkpoint_head_hash": checkpoint_head_hash,
        })

    async def create_enrollment(self, enrollment: Mapping[str, Any]) -> JSONObject:
        return await self._request("POST", "/v1/enrollments", body=enrollment)

    async def revoke_consent(self, party_id: str) -> JSONObject | None:
        return await self._request("POST", f"/v1/consents/{quote(party_id, safe='')}/revoke")

    async def _subscribe(
        self, path: str, *, send_subscribe_frame: bool = False, **params: str | int | None
    ) -> AsyncIterator[JSONObject]:
        if not self._token:
            raise ValueError("A token is required for WebSocket authentication")
        filtered = {key: value for key, value in params.items() if value is not None}
        query = urlencode(filtered)
        url = self._ws_base + path + (f"?{query}" if query else "")
        connect_kwargs: dict[str, Any] = {"open_timeout": self._timeout}
        params = inspect.signature(connect).parameters
        if "proxy" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            connect_kwargs["proxy"] = None
        async with connect(url, **connect_kwargs) as socket:
            async with asyncio.timeout(self._timeout):
                await socket.send(json.dumps({"type": "auth", "token": self._token}))
                if send_subscribe_frame and filtered:
                    await socket.send(json.dumps({"type": "subscribe", **filtered}))
            if hasattr(socket, "recv"):
                try:
                    first = await asyncio.wait_for(socket.recv(), timeout=self._timeout)
                except ConnectionClosedOK:
                    return
                yield json.loads(first)
                async for frame in socket:
                    yield json.loads(frame)
            else:
                frames = aiter(socket)
                try:
                    first = await asyncio.wait_for(anext(frames), timeout=self._timeout)
                except StopAsyncIteration:
                    return
                yield json.loads(first)
                async for frame in frames:
                    yield json.loads(frame)

    def subscribe_thread(
        self, thread_id: str | None = None, accession: str | None = None,
        after: str | int | None = None,
    ) -> AsyncIterator[JSONObject]:
        return self._subscribe(
            "/v1/ws", send_subscribe_frame=True,
            thread_id=thread_id, accession=accession, after=after,
        )

    def subscribe_role(self) -> AsyncIterator[JSONObject]:
        return self._subscribe("/v1/ws/role")
