import base64
import hmac
import re
from typing import Any

REPLAY_HMAC_DOMAIN_KEY = b"hilum-v2-public-synthetic-replay-hmac-domain-v1"
_UUID = re.compile(r"(?i)\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b")
_TIMESTAMP = re.compile(r"\b\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)\b")
_TRACE_KEY = re.compile(r"\btr:[0-9a-f]{32}:[^\s\",}]+")
_DYNAMIC_SR_REF = re.compile(r"\bServiceRequest/(?:\d+|syn-[0-9a-f]{48})(?:/_history/\d+)?\b")
_VOLATILE_JSON_STR = re.compile(r'("(?:nonce|jws|kid)"\s*:\s*")([^"]*)(")')
_VOLATILE_JSON_SEQ = re.compile(r'("sequence"\s*:\s*)\d+')
_VOLATILE_KEYS = {"nonce", "jws", "kid", "sequence"}


def deterministic_replay_nonce(label: str) -> str:
    digest = hmac.digest(REPLAY_HMAC_DOMAIN_KEY, label.encode(), "sha256")
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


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
