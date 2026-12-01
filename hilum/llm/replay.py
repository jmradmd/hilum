"""Multi-turn synthetic exchanges grouped by cassette name.

manifest.json lists cassette paths and byte hashes alongside other replay assets.
"""
import fcntl
import hashlib
import json
import os
import re
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile

from .jcs import canonicalize, sha256_jcs
from .types import LLMRequest, LLMResponse, ReplayMissError, ToolCall
from .untrusted import scrub_volatile_fields


def request_sha256(request: LLMRequest) -> str:
    messages = []
    for m in request.messages:
        row = {"role": m.role, "content": scrub_volatile_fields(m.content)}
        if m.tool_calls:
            row["tool_calls"] = [
                {"id": c.id, "name": c.name, "arguments": scrub_volatile_fields(c.arguments)}
                for c in m.tool_calls
            ]
        if m.tool_call_id is not None:
            row["tool_call_id"] = m.tool_call_id
        if m.name is not None:
            row["name"] = m.name
        if m.images:
            # Descriptor only: pixels never enter the hash, and image-free rows keep
            # the exact pre-vision shape so existing cassette digests are unchanged.
            row["images"] = [scrub_volatile_fields(img.descriptor) for img in m.images]
        messages.append(row)
    return sha256_jcs({"cassette_name": request.cassette_name, "messages": messages,
                       "tools": [asdict(t) for t in request.tools]})


_PIXEL_STR = re.compile(
    r"(?i)(?:[\"']?data_b64[\"']?\s*:|data:image/(?:png|jpeg|jpg|webp|gif|bmp);base64,|iVBORw0KGgo|/9j/4AAQ)"
)


def strip_pixel_payloads(value):
    """Return a copy of JSON-like data with every `data_b64` field removed."""
    if isinstance(value, dict):
        return {k: strip_pixel_payloads(v) for k, v in value.items() if k != "data_b64"}
    if isinstance(value, list):
        return [strip_pixel_payloads(v) for v in value]
    return value


def _assert_pixel_free(value):
    if isinstance(value, str):
        if _PIXEL_STR.search(value):
            raise ValueError("pixel payload is forbidden in replay cassettes")
    elif isinstance(value, dict):
        for k, v in value.items():
            if k == "data_b64":
                raise ValueError("pixel payload is forbidden in replay cassettes")
            _assert_pixel_free(k)
            _assert_pixel_free(v)
    elif isinstance(value, list):
        for item in value:
            _assert_pixel_free(item)


def _publish(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.chmod(f.name, 0o644)
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


@contextmanager
def _locked(directory, mode):
    # Directory locks also work on a read-only cassette bundle.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, mode)
        yield
    finally:
        os.close(fd)


class ReplayStore:
    def __init__(self, replay_dir=None):
        self.directory = Path(replay_dir or Path(__file__).resolve().parents[2] / "data/replay")
        self.manifest = self.directory / "manifest.json"

    def _path(self, request):
        if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,95}", request.cassette_name):
            raise ValueError("invalid cassette name")
        return Path("cassettes") / (request.cassette_name + ".json")

    def _manifest(self):
        manifest = json.loads(self.manifest.read_bytes())
        if not isinstance(manifest.get("cassettes"), list):
            raise ReplayMissError("invalid replay manifest")
        return manifest

    def _entries(self, path, manifest):
        data = (self.directory / path).read_bytes()
        if manifest is not None:
            hashes = [r["sha256"] for r in manifest["cassettes"] if r["path"] == str(path)]
            if hashes != [hashlib.sha256(data).hexdigest()]:
                raise ReplayMissError("cassette manifest hash mismatch")
        return json.loads(data)["exchanges"]

    def replay(self, request: LLMRequest) -> LLMResponse:
        digest = request_sha256(request)
        path = self._path(request)
        try:
            with _locked(self.directory, fcntl.LOCK_SH):
                manifest = self._manifest() if self.manifest.exists() else None
                entries = self._entries(path, manifest)
            if entries[digest]["request_sha256"] != digest:
                raise ReplayMissError("cassette request hash mismatch")
            response = entries[digest]["response"]
            response["tool_calls"] = [ToolCall(**call) for call in response["tool_calls"]]
            response["from_replay"] = True
            return LLMResponse(**response)
        except (FileNotFoundError, ValueError, TypeError, KeyError) as exc:
            raise ReplayMissError(f"unavailable replay exchange {digest}") from exc

    def record(self, request: LLMRequest, response: LLMResponse):
        if os.getenv("APP_PROFILE", "demo") not in {"demo", "test"}:
            raise ValueError("synthetic recording requires demo or test profile")
        sanitized = strip_pixel_payloads(asdict(response))
        _assert_pixel_free(sanitized)
        digest, path = request_sha256(request), self._path(request)
        target = self.directory / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with _locked(self.directory, fcntl.LOCK_EX):
            manifest = self._manifest() if self.manifest.exists() else {"version": "1.0.0", "cassettes": []}
            rows = manifest["cassettes"]
            row = next((r for r in rows if r["path"] == str(path)), None)
            # A killed writer may have installed the new bytes just before the
            # manifest rename. Recover only bytes pinned by the old manifest.
            previous = target.with_suffix(".previous")
            expected = row.get("sha256") if row else None
            if previous.exists():
                backup = previous.read_bytes()
                if expected and hashlib.sha256(backup).hexdigest() == expected:
                    os.replace(previous, target)
                elif expected is None and not backup:
                    target.unlink(missing_ok=True)
                    previous.unlink()
                else:
                    self._entries(path, manifest)
                    previous.unlink()
            entries = self._entries(path, manifest if self.manifest.exists() else None) if target.exists() else {}
            if row and row.get("sha256") and not target.exists():
                raise ReplayMissError("missing previously recorded cassette")
            if digest in entries:
                return
            entries[digest] = {"request_sha256": digest, "response": sanitized}
            data = canonicalize({"cassette_name": request.cassette_name, "exchanges": entries})
            if row is None:
                row = {"path": str(path)}
                rows.append(row)
            row.update(sha256=hashlib.sha256(data).hexdigest(), status="recorded")
            _publish(previous, target.read_bytes() if target.exists() else b"")
            try:
                _publish(target, data)
                _publish(self.manifest, canonicalize(manifest))
            except OSError:
                if previous.stat().st_size:
                    os.replace(previous, target)
                else:
                    target.unlink(missing_ok=True)
                raise
            finally:
                previous.unlink(missing_ok=True)
