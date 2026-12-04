"""Multi-turn synthetic exchanges grouped by cassette name.

manifest.json lists cassette paths and byte hashes alongside other replay assets.
"""
import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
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


_PIXEL_KEYS = frozenset({"data_b64", "inlinebinary", "7fe00010", "bulkdatauri", "pixel_data", "image_b64"})
_PIXEL_STR = re.compile(
    r'''(?i:(?<![\w])["']?(?:data_b64|InlineBinary|7FE00010|BulkDataURI|pixel_data|image_b64)["']?\s*:'''
    r"|data:image/[^;,\s]+|data:application/dicom\b)"
    r"|(?<![A-Za-z0-9+/])(?:iVBORw0KGgo|/9j/[A-Za-z0-9+/]{3,}|UklGR|Qk[0-3]|R0lGOD|RElDT[Q-Za-f]"
    r"|A{160,}(?:RElDT[Q-Za-f]|BESUNN))"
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
            if isinstance(k, str) and k.lower() in _PIXEL_KEYS:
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


def _strict_json(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(_):
        raise ValueError("non-finite JSON number")

    result = json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=reject_constant)
    canonicalize(result)
    return result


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


# Keep strict asset checks in parity with hilum-core without requiring its wheel.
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
            manifest = _strict_json(raw)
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
            cassette = _strict_json(raw)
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


def replay_response(response: dict) -> LLMResponse:
    """Restore a typed response from an acute or standalone cassette."""
    try:
        return LLMResponse(**{
            **response,
            "tool_calls": [ToolCall(**call) for call in response["tool_calls"]],
            "from_replay": True,
        })
    except (KeyError, TypeError) as exc:
        raise ValueError("invalid replay response") from exc


class ReplayStore:
    def __init__(self, replay_dir=None, *, strict: bool = False,
                 expected_manifest_sha256: str | None = None,
                 allowed_fixtures: frozenset[str] | None = None):
        self.directory = Path(replay_dir or Path(__file__).resolve().parents[2] / "data/replay")
        self.manifest = self.directory / "manifest.json"
        self._strict_bundle = (
            _StrictReplayBundle(self.directory, expected_manifest_sha256, allowed_fixtures) if strict else None
        )

    def _path(self, request):
        if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,95}", request.cassette_name):
            raise ValueError("invalid cassette name")
        return Path("cassettes") / (request.cassette_name + ".json")

    def _manifest(self):
        manifest = json.loads(self.manifest.read_bytes())
        _assert_pixel_free(manifest)
        if not isinstance(manifest.get("cassettes"), list):
            raise ReplayMissError("invalid replay manifest")
        return manifest

    def _entries(self, path, manifest):
        data = (self.directory / path).read_bytes()
        if manifest is not None:
            hashes = [r["sha256"] for r in manifest["cassettes"] if r["path"] == str(path)]
            if hashes != [hashlib.sha256(data).hexdigest()]:
                raise ReplayMissError("cassette manifest hash mismatch")
        cassette = json.loads(data)
        _assert_pixel_free(cassette)
        return cassette["exchanges"]

    def replay(self, request: LLMRequest) -> LLMResponse:
        digest = request_sha256(request)
        if self._strict_bundle is not None:
            response = self._strict_bundle.read(request.cassette_name, digest)
            try:
                return replay_response(response)
            except ValueError as exc:
                raise ReplayMissError("invalid strict replay response") from exc
        path = self._path(request)
        try:
            with _locked(self.directory, fcntl.LOCK_SH):
                manifest = self._manifest() if self.manifest.exists() else None
                entries = self._entries(path, manifest)
            if entries[digest]["request_sha256"] != digest:
                raise ReplayMissError("cassette request hash mismatch")
            return replay_response(entries[digest]["response"])
        except (FileNotFoundError, ValueError, TypeError, KeyError) as exc:
            raise ReplayMissError(f"unavailable replay exchange {digest}") from exc

    def record(self, request: LLMRequest, response: LLMResponse):
        if self._strict_bundle is not None:
            self._strict_bundle.refuse_recording(response)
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
