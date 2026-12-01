"""Session-scoped WebSocket routing for the frozen viewer protocol."""

import asyncio
import json
import logging
import math
import os
import re
from contextlib import suppress
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

LOG = logging.getLogger(__name__)
VERSION = "1.1.0"
PROTOCOL = "openpacs.viewer/1"
SCHEMAS = Path(__file__).resolve().parents[2] / "hilum/protocol/v1"
SCHEMA, COMMON, HANGING = (
    json.loads((SCHEMAS / name).read_bytes())
    for name in ("viewer-command.schema.json", "common.schema.json", "hanging-protocol.v2.schema.json")
)
REGISTRY = Registry().with_resources(
    (schema["$id"], Resource.from_contents(schema)) for schema in (SCHEMA, COMMON, HANGING)
)
VALIDATOR = Draft202012Validator(SCHEMA, registry=REGISTRY, format_checker=Draft202012Validator.FORMAT_CHECKER)
COMMANDS = frozenset(SCHEMA["$defs"]["command"]["enum"])
SESSION_ID = re.compile(r"[A-Za-z0-9._~-]{1,128}")
BROWSER_ORIGIN = re.compile(r"https?://(?P<host>[A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\])(?::(?P<port>[0-9]{1,5}))?")
ERRORS = {
    "INVALID_PARAMS": ("Invalid viewer frame or unexpected response", False),
    "UNSUPPORTED_COMMAND": ("Unknown viewer command", False),
    "VIEWER_DISCONNECTED": ("No connected peer is available", True),
    "COMMAND_IN_PROGRESS": ("A response for this command is still pending", True),
}


def failure(command, error):
    message, retryable = ERRORS[error]
    return {"ok": False, "command": command, "error": {"code": error, "message": message, "retryable": retryable}}


def finite_number(raw):
    number = float(raw)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON member")
    return obj


async def receive(socket):
    message = await socket.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message["code"])
    data = message.get("text") or message.get("bytes") or ""
    if len(data) > 1024 * 1024:
        raise ValueError("Viewer frame too large")
    return json.loads(data, parse_float=finite_number, parse_constant=finite_number, object_pairs_hook=unique_object)


@dataclass(eq=False)
class Peer:
    socket: WebSocket
    role: str
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send(self, frame) -> bool:
        try:
            async with asyncio.timeout(5), self.write_lock:
                await self.socket.send_json(frame)
            return True
        except (WebSocketDisconnect, TimeoutError, OSError, RuntimeError):
            LOG.debug("Viewer bridge peer no longer writable")
            return False


@dataclass
class Session:
    peers: dict[Peer, None] = field(default_factory=dict)
    pending: dict[tuple[Peer, str], Peer | None] = field(default_factory=dict)

    async def route(self, sender: Peer, frame):
        raw_command = frame.get("command") if isinstance(frame, dict) else None
        known = isinstance(raw_command, str) and raw_command in COMMANDS
        command = raw_command if known else "getViewportState"
        if not VALIDATOR.is_valid(frame):
            error = "UNSUPPORTED_COMMAND" if isinstance(raw_command, str) and not known else "INVALID_PARAMS"
            await sender.send(failure(command, error))
            return
        if "ok" in frame:
            key = (sender, command)
            if key not in self.pending:
                await sender.send(failure(command, "INVALID_PARAMS"))
            elif (requester := self.pending.pop(key)) is not None:
                await requester.send(frame)
            return

        target = next((p for p in reversed(self.peers) if p.role != sender.role), None)
        if target is None:
            await sender.send(failure(command, "VIEWER_DISCONNECTED"))
            return
        key = (target, command)
        if key in self.pending:
            # Responses have no ID in v1, so a peer can handle only one outstanding request per command.
            await sender.send(failure(command, "COMMAND_IN_PROGRESS"))
            return
        self.pending[key] = sender
        if not await target.send(frame) and self.pending.pop(key, None) is sender:
            await sender.send(failure(command, "VIEWER_DISCONNECTED"))

    def remove(self, peer):
        del self.peers[peer]
        waiting = []
        for key, requester in list(self.pending.items()):
            target, command = key
            if target is peer:
                del self.pending[key]
                if requester is not None:
                    waiting.append((requester, command))
            elif requester is peer:
                # Discard its eventual response rather than attributing it to a new requester.
                self.pending[key] = None
        return waiting


def valid_registration(role, session_id):
    return (
        role in ("viewer", "controller")
        and isinstance(session_id, str)
        and SESSION_ID.fullmatch(session_id) is not None
    )


def allowed_origin(origin: str) -> bool:
    match = BROWSER_ORIGIN.fullmatch(origin)
    if not match or (match["port"] and int(match["port"]) > 65535):
        return False
    if origin in {value.strip() for value in os.getenv("BRIDGE_ALLOWED_ORIGINS", "").split(",")}:
        return True
    if match["host"].lower() == "localhost":
        return True
    try:
        return ip_address(match["host"].strip("[]")).is_loopback
    except ValueError:
        return False


def create_app() -> FastAPI:
    app = FastAPI(title="Viewer bridge", version=VERSION)
    sessions: dict[str, Session] = {}

    @app.get("/healthz")
    async def health():
        return {
            "ok": True, "service": "viewer-bridge", "contract_version": VERSION,
            "protocol": PROTOCOL, "connections": sum(len(s.peers) for s in sessions.values()),
        }

    @app.websocket("/bridge")
    @app.websocket("/ws")
    async def websocket(socket: WebSocket):
        origins = socket.headers.getlist("origin")
        if origins and (len(origins) != 1 or not allowed_origin(origins[0])):
            with suppress(WebSocketDisconnect, RuntimeError):
                await socket.close(code=1008)
            return
        query = socket.query_params
        role, session_id = query.get("role"), query.get("session")
        has_registration = role is not None or session_id is not None
        if not has_registration:
            await socket.accept()
            try:
                async with asyncio.timeout(5):
                    hello = await receive(socket)
                if isinstance(hello, dict) and set(hello) <= {"type", "role", "session"} and hello.get("type", "hello") == "hello":
                    role, session_id = hello.get("role"), hello.get("session")
            except WebSocketDisconnect:
                return
            except (ValueError, RecursionError, TimeoutError):
                LOG.debug("Invalid or missing viewer bridge hello")
        if not valid_registration(role, session_id) or any(len(query.getlist(k)) > 1 for k in ("role", "session")):
            with suppress(WebSocketDisconnect, RuntimeError):
                if has_registration:
                    await socket.accept()
                await socket.send_json(failure("getViewportState", "INVALID_PARAMS"))
                await socket.close(code=1008)
            return

        peer = Peer(socket, role)
        session = sessions.setdefault(session_id, Session())
        session.peers[peer] = None
        try:
            if has_registration:
                await socket.accept()
            while True:
                try:
                    frame = await receive(socket)
                    await session.route(peer, frame)
                except (ValueError, RecursionError):
                    await peer.send(failure("getViewportState", "INVALID_PARAMS"))
        except WebSocketDisconnect:
            LOG.debug("Viewer bridge peer disconnected")
        finally:
            waiting = session.remove(peer)
            if not session.peers:
                del sessions[session_id]
            for requester, command in waiting:
                await requester.send(failure(command, "VIEWER_DISCONNECTED"))

    return app


app = create_app()
