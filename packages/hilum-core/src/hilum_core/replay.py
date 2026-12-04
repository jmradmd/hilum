"""Read pinned, pixel-free synthetic exchanges without a live LLM runtime."""
import hashlib
import os
import re
import stat
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from .jcs import loads_strict, subject_hash


class ReplayMissError(ValueError):
    pass


_UUID = re.compile(r"(?i)\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b")
_TIMESTAMP = re.compile(r"\b\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)\b")
_TRACE_KEY = re.compile(r"\btr:[0-9a-f]{32}:[^\s\",}]+")
_DYNAMIC_SR_REF = re.compile(r"\bServiceRequest/(?:\d+|syn-[0-9a-f]{48})(?:/_history/\d+)?\b")
_VOLATILE_JSON_STR = re.compile(r'("(?:nonce|jws|kid)"\s*:\s*")([^"]*)(")')
_VOLATILE_JSON_SEQ = re.compile(r'("sequence"\s*:\s*)\d+')
_VOLATILE_KEYS = {"nonce", "jws", "kid", "sequence"}


def scrub_volatile_fields(value: Any) -> Any:
    if isinstance(value, str):
        out = _UUID.sub("<UUID>", value)
        out = _TIMESTAMP.sub("<ISO_TS>", out)
        out = _TRACE_KEY.sub("<TRACE_KEY>", out)
        out = _DYNAMIC_SR_REF.sub("ServiceRequest/<DYNAMIC_SR>", out)
        out = _VOLATILE_JSON_STR.sub(r"\1<VOLATILE>\3", out)
        out = _VOLATILE_JSON_SEQ.sub(r"\1<SEQ>", out)
        return out
    if isinstance(value, list):
        return [scrub_volatile_fields(v) for v in value]
    if isinstance(value, dict):
        return {
            k: ("<SEQ>" if k == "sequence" else "<VOLATILE>") if k in _VOLATILE_KEYS else scrub_volatile_fields(v)
            for k, v in value.items()
        }
    return value


def request_sha256(request) -> str:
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
    return subject_hash({"cassette_name": request.cassette_name, "messages": messages,
                       "tools": [asdict(t) for t in request.tools]})


_PIXEL_KEYS = frozenset({"data_b64", "inlinebinary", "7fe00010", "bulkdatauri", "pixel_data", "image_b64"})
_PIXEL_STR = re.compile(
    r'''(?i:(?<![\w])["']?(?:data_b64|InlineBinary|7FE00010|BulkDataURI|pixel_data|image_b64)["']?\s*:'''
    r"|data:image/[^;,\s]+|data:application/dicom\b)"
    r"|(?<![A-Za-z0-9+/])(?:iVBORw0KGgo|/9j/[A-Za-z0-9+/]{3,}|UklGR|Qk[0-3]|R0lGOD|RElDT[Q-Za-f]"
    r"|A{160,}(?:RElDT[Q-Za-f]|BESUNN))"
)


def _assert_pixel_free(value):
    if isinstance(value, str):
        if _PIXEL_STR.search(value):
            raise ValueError("pixel payload is forbidden in replay cassettes")
    elif isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str) and k.lower() in _PIXEL_KEYS:
                raise ValueError("pixel payload is forbidden in replay cassettes")
            _assert_pixel_free(k)
            _assert_pixel_free(v)
    elif isinstance(value, list):
        for item in value:
            _assert_pixel_free(item)


def _read_regular_file(path):
    """Read through directory handles so a path swap cannot introduce a symlink."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:-1]:
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        with os.fdopen(os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("replay assets must be regular files")
            return stream.read()
    finally:
        os.close(fd)


# Keep strict asset checks in parity with the standalone acute installation.
class _StrictReplayBundle:
    def __init__(self, directory, expected_manifest_sha256, allowed_fixtures):
        self.directory = directory.absolute()
        if ".." in self.directory.parts:
            raise ReplayMissError("replay directory must not contain parent traversal")
        if not isinstance(expected_manifest_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_manifest_sha256):
            raise ReplayMissError("strict replay requires an external manifest SHA-256")
        if not isinstance(allowed_fixtures, frozenset) or not all(isinstance(name, str) for name in allowed_fixtures):
            raise ReplayMissError("strict replay requires a fixture allowlist")
        self._expected_manifest_sha256 = expected_manifest_sha256
        self._allowed_fixtures = allowed_fixtures
        self._manifest()

    def _manifest(self):
        if os.getenv("TBPREP_SYNTHETIC_ONLY") != "1":
            raise ReplayMissError("strict replay requires TBPREP_SYNTHETIC_ONLY=1")
        try:
            raw = _read_regular_file(self.directory / "manifest.json")
            if hashlib.sha256(raw).hexdigest() != self._expected_manifest_sha256:
                raise ValueError("manifest digest mismatch")
            manifest = loads_strict(raw)
            _assert_pixel_free(manifest)
            if not isinstance(manifest["cassettes"], list):
                raise ValueError("invalid cassette list")
            return manifest
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ReplayMissError("strict replay manifest is missing or invalid") from exc

    def read(self, name, digest):
        manifest = self._manifest()
        if not isinstance(name, str) or name not in self._allowed_fixtures:
            raise ReplayMissError("replay fixture is not allowed")
        if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,95}", name):
            raise ReplayMissError("invalid cassette name")
        relative = Path("cassettes") / (name + ".json")
        try:
            raw = _read_regular_file(self.directory / relative)
            hashes = [row["sha256"] for row in manifest["cassettes"] if row["path"] == relative.as_posix()]
            if hashes != [hashlib.sha256(raw).hexdigest()]:
                raise ValueError("cassette manifest hash mismatch")
            cassette = loads_strict(raw)
            _assert_pixel_free(cassette)
            if cassette["cassette_name"] != name:
                raise ValueError("cassette name mismatch")
            entry = cassette["exchanges"][digest]
            if entry["request_sha256"] != digest or not isinstance(entry["response"], dict):
                raise ValueError("invalid cassette exchange")
            return {**entry["response"], "from_replay": True}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ReplayMissError("strict replay cassette is missing or invalid") from exc

    def refuse_recording(self, response):
        _assert_pixel_free(asdict(response) if is_dataclass(response) else response)
        raise ReplayMissError("strict replay recording is disabled")


class StrictReplayStore:
    """Read-only replay returning JSON-compatible response dictionaries."""

    def __init__(self, replay_dir, *, expected_manifest_sha256: str, allowed_fixtures: frozenset[str]):
        self._bundle = _StrictReplayBundle(Path(replay_dir), expected_manifest_sha256, allowed_fixtures)

    def replay(self, request):
        return self._bundle.read(request.cassette_name, request_sha256(request))

    def record(self, request, response):
        self._bundle.refuse_recording(response)
