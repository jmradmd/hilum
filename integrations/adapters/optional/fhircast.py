"""Session-scoped FHIRcast STU3 hub with in-memory subscriptions and versions."""

import asyncio
import json
import logging
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from ._body import read_body

router = APIRouter()
LOG = logging.getLogger(__name__)
EVENTS = (
    "ImagingStudy-open", "ImagingStudy-close", "Patient-open", "Patient-close",
    "DiagnosticReport-open", "DiagnosticReport-update", "DiagnosticReport-close",
)
EVENT_NAME = {name.lower(): name for name in EVENTS}
TOPIC = re.compile(r"[A-Za-z0-9._~-]{1,128}")
MAX_SUBSCRIPTIONS = 1024
MAX_VERSIONS = 4096
PARAMS = {
    "hub.mode", "hub.topic", "hub.events", "hub.channel.type", "hub.callback",
    "hub.lease", "hub.lease_seconds", "hub.channel.endpoint", "subscriber.name",
}


@dataclass
class Subscription:
    topic: str
    events: frozenset[str]
    expires: float
    callback: str | None = None
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=32))
    connected: bool = False


class Hub:
    def __init__(self):
        self.versions: OrderedDict[str, int] = OrderedDict()
        self.subscriptions: dict[str, Subscription] = {}

    def remove(self, token):
        sub = self.subscriptions.pop(token)
        if sub.queue.full():
            sub.queue.get_nowait()
        sub.queue.put_nowait(None)

    def expire(self):
        now = time.monotonic()
        for token, sub in list(self.subscriptions.items()):
            if sub.expires <= now:
                self.remove(token)


def state(connection):
    hub = getattr(connection.app.state, "fhircast_hub", None)
    if hub is None:
        hub = connection.app.state.fhircast_hub = Hub()
    hub.expire()
    return hub


def valid_topic(topic):
    return isinstance(topic, str) and TOPIC.fullmatch(topic) is not None


def unique_members(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON member")
    return obj


async def hub_parameters(request):
    try:
        body = await read_body(request)
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() == "application/json":
            params = json.loads(body, object_pairs_hook=unique_members)
        else:
            pairs = parse_qsl(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=16)
            params = dict(pairs)
            if len(params) != len(pairs):
                raise ValueError("Duplicate hub parameter")
        if not isinstance(params, dict) or set(params) - PARAMS:
            raise ValueError("Unexpected hub parameter")
        return params
    except (ValueError, RecursionError) as exc:
        raise HTTPException(400, "Invalid FHIRcast subscription parameters") from exc


def lease_seconds(params):
    if "hub.lease" in params and "hub.lease_seconds" in params:
        raise HTTPException(400, "Specify a single FHIRcast subscription lease")
    lease = str(params.get("hub.lease_seconds", params.get("hub.lease", 3600)))
    if not re.fullmatch(r"[1-9][0-9]{0,4}", lease):
        raise HTTPException(400, "Invalid FHIRcast subscription lease")
    return min(int(lease), 86400)


def callback_url(params):
    callback = params.get("hub.callback")
    if not isinstance(callback, str):
        raise HTTPException(400, "A REST-hook callback URL is required")
    try:
        url = urlsplit(callback)
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment:
            raise ValueError("Invalid callback")
    except ValueError as exc:
        raise HTTPException(400, "Invalid REST-hook callback URL") from exc
    allowed = {url.strip() for url in os.getenv("FHIRCAST_REST_HOOK_CALLBACKS", "").split(",")}
    if callback not in allowed:
        raise HTTPException(403, "REST-hook callback is not configured in the allowlist")
    return callback


@router.get("/.well-known/fhircast-configuration")
async def configuration(request: Request):
    return {
        "fhircastVersion": "3.0.0", "eventsSupported": list(EVENTS),
        "hubUrl": str(request.url_for("subscribe")), "websocketSupport": True,
    }


@router.post("/hub")
async def subscribe(request: Request):
    params = await hub_parameters(request)
    mode, topic, channel = (params.get(k) for k in ("hub.mode", "hub.topic", "hub.channel.type"))
    if mode not in ("subscribe", "unsubscribe") or not valid_topic(topic) or channel not in ("websocket", "rest-hook"):
        raise HTTPException(400, "Invalid FHIRcast subscription mode, topic or channel")
    hub = state(request)
    callback = callback_url(params) if channel == "rest-hook" else None
    endpoint = params.get("hub.channel.endpoint")
    if endpoint is not None and (channel != "websocket" or not isinstance(endpoint, str)):
        raise HTTPException(400, "Invalid FHIRcast WebSocket endpoint")
    if channel == "websocket" and "hub.callback" in params:
        raise HTTPException(400, "WebSocket subscriptions do not use REST-hook callbacks")

    def ws_url(token):
        return str(request.url_for("fhircast_socket", token=token))

    token = next((
        token for token, sub in hub.subscriptions.items()
        if sub.topic == topic and ((callback and sub.callback == callback)
                                   or (endpoint and not sub.callback and ws_url(token) == endpoint))
    ), None)
    if mode == "unsubscribe":
        if token is None:
            raise HTTPException(404, "FHIRcast subscription not found")
        hub.remove(token)
        return {"hub.mode": mode, "hub.topic": topic, "hub.channel.type": channel}
    if endpoint and token is None:
        raise HTTPException(404, "FHIRcast subscription not found")

    requested = params.get("hub.events")
    if not isinstance(requested, str) or not requested:
        raise HTTPException(400, "hub.events must list supported events")
    events = [EVENT_NAME.get(name.strip().lower()) for name in requested.split(",")]
    if any(name is None for name in events):
        raise HTTPException(400, "Unsupported FHIRcast event")
    lease = lease_seconds(params)
    if token is None:
        if len(hub.subscriptions) >= MAX_SUBSCRIPTIONS:
            raise HTTPException(503, "FHIRcast subscription limit reached")
        token = uuid4().hex
        hub.subscriptions[token] = Subscription(topic, frozenset(events), time.monotonic() + lease, callback)
    else:
        sub = hub.subscriptions[token]
        sub.events, sub.expires = frozenset(events), time.monotonic() + lease
        if sub.connected and not sub.queue.full():
            sub.queue.put_nowait(confirmation(sub))
    result = {"hub.mode": mode, "hub.topic": topic, "hub.channel.type": channel, "hub.lease_seconds": lease}
    result["hub.channel.endpoint" if channel == "websocket" else "hub.callback"] = ws_url(token) if channel == "websocket" else callback
    return JSONResponse(result, status_code=202)


def confirmation(sub):
    return {
        "hub.mode": "subscribe", "hub.topic": sub.topic, "hub.events": ",".join(sorted(sub.events)),
        "hub.lease_seconds": max(0, round(sub.expires - time.monotonic())),
    }


@router.websocket("/hub/ws/{token}", name="fhircast_socket")
async def websocket(socket: WebSocket, token: str):
    hub = state(socket)
    sub = hub.subscriptions.get(token)
    if sub is None or sub.callback or sub.connected:
        await socket.close(code=1008)
        return
    sub.connected = True
    incoming = outgoing = None
    try:
        await socket.accept()
        await socket.send_json(confirmation(sub))
        incoming = asyncio.create_task(socket.receive())
        outgoing = asyncio.create_task(sub.queue.get())
        while (remaining := sub.expires - time.monotonic()) > 0:
            done, _ = await asyncio.wait((incoming, outgoing), timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if incoming in done:
                if incoming.result()["type"] == "websocket.disconnect":
                    return
                incoming = asyncio.create_task(socket.receive())
            if outgoing in done:
                message = outgoing.result()
                if message is None or token not in hub.subscriptions:
                    break
                async with asyncio.timeout(5):
                    await socket.send_json(message)
                outgoing = asyncio.create_task(sub.queue.get())
        await socket.close()
    except (WebSocketDisconnect, TimeoutError, OSError):
        LOG.debug("FHIRcast subscriber disconnected")
    finally:
        sub.connected = False
        tasks = [task for task in (incoming, outgoing) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if token in hub.subscriptions:
            hub.remove(token)


def version_values(obj):
    keys = ("versionId", "context.versionId")
    supplied = [obj[k] for k in keys if k in obj]
    context = obj.get("context")
    if isinstance(context, dict) and "versionId" in context:
        supplied.append(context["versionId"])
    return supplied


@router.post("/hub/{topic}")
async def publish(topic: str, request: Request):
    if not valid_topic(topic):
        raise HTTPException(400, "Invalid FHIRcast topic")
    try:
        body = json.loads(await read_body(request), object_pairs_hook=unique_members)
        if not isinstance(body, dict):
            raise ValueError("Expected an object")
        json.dumps(body, allow_nan=False)
        nested = isinstance(body.get("event"), dict)
        event = body["event"] if nested else body
        name = event.get("hub.event", event.get("event"))
        name = EVENT_NAME.get(name.lower()) if isinstance(name, str) else None
        if not name or event.get("hub.topic", topic) != topic:
            raise ValueError("Invalid event or mismatched topic")
        context = event.get("context", [])
        if not isinstance(context, (list, dict)):
            raise ValueError("Invalid event context")
    except (ValueError, RecursionError) as exc:
        raise HTTPException(400, "Invalid FHIRcast event") from exc

    hub = state(request)
    current = hub.versions.get(topic, 0)
    versions = version_values(event) + (version_values(body) if nested else [])
    if (name == "DiagnosticReport-update" and not versions) or any(
        type(value) not in (str, int) or str(value) != str(current) for value in versions
    ):
        raise HTTPException(409, {"message": "FHIRcast context version conflict", "versionId": str(current)})
    version = str(current + 1)
    hub.versions[topic] = current + 1
    hub.versions.move_to_end(topic)
    if len(hub.versions) > MAX_VERSIONS:
        hub.versions.popitem(last=False)
    if isinstance(context, dict) and "versionId" in context:
        context = {**context, "versionId": version}
    notice = {
        "id": body.get("id") or str(uuid4()),
        "timestamp": datetime.now(UTC).isoformat(),
        "event": {"hub.topic": topic, "hub.event": name, "context": context,
                  "context.priorVersionId": str(current), "context.versionId": version},
    }
    callbacks, failed = [], 0
    for token, sub in list(hub.subscriptions.items()):
        if sub.topic != topic or name not in sub.events:
            continue
        if sub.callback:
            callbacks.append(sub.callback)
        elif sub.queue.full():
            hub.remove(token)
            failed += 1
        else:
            sub.queue.put_nowait(notice)
    if callbacks:
        async with httpx.AsyncClient(timeout=3, follow_redirects=False, trust_env=False) as client:
            async def deliver(callback):
                try:
                    response = await client.post(callback, json=notice)
                    return response.is_success
                except httpx.RequestError:
                    LOG.warning("FHIRcast REST-hook delivery could not reach configured subscriber")
                    return False

            failed += (await asyncio.gather(*(deliver(callback) for callback in callbacks))).count(False)
    return {"topic": topic, "versionId": version, "event": notice["event"], "failed_deliveries": failed}
