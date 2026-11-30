#!/usr/bin/env python3
"""Probe the local staging stack. Run on the integration host after Compose is ready.

Set WIRING_THREAD_ID and WIRING_BEARER_TOKEN together to exercise authorized trace
streams. Without them the probe checks trace authorization and nginx buffering.
"""
import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import socket
import struct
import sys
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
TIMEOUT = 5
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class ProbeError(Exception):
    """A staging endpoint failed its wiring contract."""


class Reply(NamedTuple):
    status: int
    headers: dict
    body: bytes


def require(condition, message):
    if not condition:
        raise ProbeError(message)


def request(port, path, *, method="GET", headers=None, body=None, stream=False):
    conn = http.client.HTTPConnection(HOST, port, timeout=TIMEOUT)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        res = conn.getresponse()
        return Reply(res.status, {k.lower(): v for k, v in res.getheaders()},
                     b"" if stream else res.read(1024 * 1024))
    finally:
        conn.close()


def endpoint(port, path, kind="health", status=200):
    res = request(port, path)
    require(res.status == status, f"HTTP {res.status}, expected {status}")
    if status != 200:
        return
    mime = res.headers.get("content-type", "").split(";")[0].strip().lower()
    if kind == "html":
        require(mime == "text/html" and res.body.strip(), "expected an HTML application")
    elif kind == "js":
        require("javascript" in mime and res.body.strip(), "expected a JavaScript asset")
    elif kind in ("audit", "jwks", "dicom", "mode"):
        value = json.loads(res.body)
        if kind == "audit":
            require(isinstance(value, dict) and value.get("ok") is True, "audit chain failed")
        elif kind == "jwks":
            require(isinstance(value, dict) and isinstance(value.get("keys"), list), "invalid JWKS")
        elif kind == "dicom":
            require(isinstance(value, list), "expected DICOMweb study list")
        else:
            require(isinstance(value, dict), "expected demo mode object")
    else:
        require(mime != "text/html" and res.body.strip(), "expected upstream health response")


def extension():
    res = request(3000, "/openpacs-ext/")
    require(res.status in (200, 403, 404), f"extension directory returned HTTP {res.status}")
    # nginx may forbid directory indexes. Fetch an actual mounted bundle as proof.
    dist = ROOT / "openpacs/viewer/dist"
    asset = next(iter(sorted(dist.rglob("*.js"))), None)
    require(asset is not None, "missing built extension bundle in openpacs/viewer/dist")
    endpoint(3000, "/openpacs-ext/" + quote(asset.relative_to(dist).as_posix()), "js")


def patient_proxy():
    res = request(3200, "/healthz")
    if res.status == 200 and "text/html" not in res.headers.get("content-type", "") and res.body.strip():
        return
    path = "/p/v1/link/wiring-probe-invalid"
    res = request(3200, path)
    direct = request(8140, path)
    require(res.status == direct.status and res.status in (200, 401, 403, 404, 410, 422)
            and "json" in res.headers.get("content-type", "") and res.body == direct.body,
            "patient proxy did not return the gateway response")
    require(json.loads(res.body) != {"detail": "Not Found"}, "patient link route missing")


def proxy_parity(front_port, back_port, path, statuses=(200, 401, 403)):
    res = request(front_port, path)
    direct = request(back_port, path)
    require(res.status == direct.status and res.status in statuses
            and "json" in res.headers.get("content-type", ""),
            f"proxy HTTP {res.status} != upstream HTTP {direct.status}")
    return f"HTTP {res.status}"


def profile_gate(profile):
    # An empty object exercises request validation without advancing a real clock.
    res = request(8100, "/v1/test/advance-clock", method="POST", body=b"{}",
                  headers={"Content-Type": "application/json"})
    expected = (200, 400, 401, 403, 422) if profile == "test" else (404,)
    require(res.status in expected, f"HTTP {res.status} for {profile} profile")


def buffering_disabled(config, path):
    if not config.is_file():
        return False
    source = re.sub(r"#[^\n]*", "", config.read_text())
    source = re.sub(r"\$\{(\w+)\}", r"$\1", source)
    # Prefer the longest matching prefix (or an exact nginx location).
    matches = []
    for exact, prefix, directives in re.findall(
        r"\blocation\s+(?:(=|\^~)\s+)?(/[^\s{]*)\s*\{([^{}]*)}", source
    ):
        if (path == prefix if exact == "=" else path.startswith(prefix)):
            matches.append((exact == "=", len(prefix), directives))
    if not matches:
        return False
    return bool(re.search(r"\bproxy_buffering\s+off\s*;", max(matches)[2]))


def trace_proxy(port, prefix, config, thread, token):
    path = f"/{prefix}/v1/threads/{quote(thread, safe='')}/traces"
    headers = {"Accept": "text/event-stream"}
    if token:
        headers["Authorization"] = "Bearer " + token
    res = request(port, path + "?stream=1", headers=headers, stream=True)
    if token:
        require(res.status == 200 and "text/event-stream" in res.headers.get("content-type", ""),
                f"expected SSE stream, got HTTP {res.status}")
    else:
        require(res.status in (401, 403), f"expected trace authorization denial, got HTTP {res.status}")
    if res.headers.get("x-accel-buffering", "").lower() == "no":
        return "X-Accel-Buffering: no"
    require(buffering_disabled(config, path), "no unbuffered header or matching nginx directive")
    return f"proxy_buffering off in {config.relative_to(ROOT)}"


def ws_auth(port, path):
    """RFC 6455 upgrade followed by a masked invalid auth frame (no dependencies)."""
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    upgrade = (f"GET {path} HTTP/1.1\r\nHost: {HOST}:{port}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
    with socket.create_connection((HOST, port), timeout=TIMEOUT) as sock, sock.makefile("rb") as buf:
        sock.sendall(upgrade.encode("ascii"))
        require(buf.readline(256).split()[1:2] == [b"101"], "WebSocket upgrade did not return 101")
        headers = http.client.parse_headers(buf)
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        require(headers.get("Sec-WebSocket-Accept") == accept
                and headers.get("Upgrade", "").lower() == "websocket"
                and "upgrade" in [t.strip().lower() for t in headers.get("Connection", "").split(",")],
                "invalid WebSocket upgrade headers")
        data = b'{"type":"auth","token":"invalid-wiring-probe"}'
        mask = os.urandom(4)
        sock.sendall(bytes([0x81, 0x80 | len(data)]) + mask
                     + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
        sock.settimeout(11)
        for _ in range(3):
            frame = buf.read(2)
            require(len(frame) == 2 and not frame[1] & 0x80, "invalid or missing server frame")
            opcode, size = frame[0] & 15, frame[1] & 127
            require(size != 127, "oversized WebSocket frame")
            if size == 126:
                size, = struct.unpack("!H", buf.read(2))
            require(size < 4096, "unexpected WebSocket frame size")
            body = buf.read(size)
            if opcode == 8:
                require(len(body) >= 2 and int.from_bytes(body[:2], "big") in (1008, 4001, 4003, 4401, 4403),
                        "expected an authentication policy close")
                return "101, invalid credential rejected"
            require(opcode == 1 and re.search(rb"unauthenticated|unauthori[sz]ed|forbidden|invalid.token|auth.{0,12}(fail|error|required)|bad.token",
                                              body, re.I), "unexpected data before authentication")
        raise ProbeError("WebSocket remained open after invalid credential")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("demo", "test", "prod"), default="demo")
    parser.add_argument("--wave", choices=("0b", "1", "2"), default="0b")
    args = parser.parse_args()
    failures = 0

    def check(label, function, *params):
        nonlocal failures
        try:
            detail = function(*params)
            print(f"PASS {label}" + (f" ({detail})" if detail else ""))
        except (OSError, ProbeError, ValueError, http.client.HTTPException, struct.error) as exc:
            print(f"FAIL {label}: {exc}", file=sys.stderr)
            failures += 1

    for path, kind in [("/healthz", "health"), ("/readyz", "health"), ("/v1/jwks", "jwks"),
                       ("/v1/audit/verify", "audit"), ("/v1/demo/mode", "mode")]:
        status = 404 if kind == "mode" and args.profile != "demo" else 200
        check(f":8100{path}", endpoint, 8100, path, kind, status)
    check(":8100/v1/test/advance-clock", profile_gate, args.profile)
    # Wave 0b has only the relay spine; later waves exercise the public proxy too.
    for port in ([8100] if args.wave == "0b" else [8100, 3000]):
        for path in ("/v1/ws", "/v1/ws/role"):
            check(f":{port}{path}", ws_auth, port, path)
    if args.wave != "0b":
        for port, path, kind in [
            (3000, "/", "html"), (3000, "/app-config.js", "js"), (3000, "/dicom-web/studies", "dicom"),
            (3000, "/v1/jwks", "jwks"), (3000, "/asr/healthz", "health"),
            (3100, "/", "html"), (3100, "/v1/jwks", "jwks"),
            (3200, "/", "html"),
        ]:
            check(f":{port}{path}", endpoint, port, path, kind)
        check(":3000/r/v1/models", proxy_parity, 3000, 8110, "/r/v1/models", (200,))
        check(":3100/pr/v1/inbox", proxy_parity, 3100, 8120, "/pr/v1/inbox", (200, 401, 403))
        check(":3000/openpacs-ext/", extension)
        check(":3200 patient proxy", patient_proxy)
        for port in (8110, 8120, 8140, 8150):
            check(f":{port}/healthz", endpoint, port, "/healthz")
        thread = os.environ.get("WIRING_THREAD_ID")
        token = os.environ.get("WIRING_BEARER_TOKEN")
        if bool(thread) != bool(token):
            parser.error("set both WIRING_THREAD_ID and WIRING_BEARER_TOKEN")
        for port, prefix, config in [(3000, "r", "openpacs/viewer/nginx.conf"),
                                     (3100, "pr", "apps/clinician/nginx.conf")]:
            check(f":{port}/{prefix}/ traces " + ("SSE" if token else "authorization"),
                  trace_proxy, port, prefix, ROOT / config,
                  thread or "00000000-0000-0000-0000-000000000000", token)
    if args.wave == "2":
        for port in (8160, 8170):
            check(f":{port}/healthz", endpoint, port, "/healthz")
    return bool(failures)


if __name__ == "__main__":
    sys.exit(main())
