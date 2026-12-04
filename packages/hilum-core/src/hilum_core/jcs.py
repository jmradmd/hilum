"""RFC 8785 canonical UTF-8 over the interoperable I-JSON domain."""
import hashlib
import json
import math
from typing import Any


def _number(value: float) -> str:
    if not math.isfinite(value):
        raise ValueError("non-finite JCS number")
    if value == 0:
        return "0"
    # CPython repr supplies the shortest round-trippable binary64 significand.
    mantissa, _, exponent = repr(abs(value)).partition("e")
    whole, _, fraction = mantissa.partition(".")
    digits = (whole + fraction).rstrip("0")
    point = len(whole) + int(exponent or 0)
    leading = len(digits) - len(digits.lstrip("0"))
    digits = digits[leading:]
    point -= leading
    if -6 < point <= 0:
        result = "0." + "0" * -point + digits
    elif 0 < point <= 21:
        result = digits[:point].ljust(point, "0")
        if point < len(digits):
            result += "." + digits[point:]
    else:
        result = digits[0] + ("." + digits[1:] if len(digits) > 1 else "")
        result += f"e{point - 1:+d}"
    return ("-" if value < 0 else "") + result


def _serialize(value: Any) -> str:
    if value is None or isinstance(value, (str, bool)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, int):
        if abs(value) > 2**53 - 1:
            raise ValueError("integer outside interoperable range")
        return str(value)
    if isinstance(value, float):
        return _number(value)
    if isinstance(value, list):
        return "[" + ",".join(map(_serialize, value)) + "]"
    if isinstance(value, dict):
        if not all(isinstance(k, str) for k in value):
            raise TypeError("JCS requires string object keys")
        keys = sorted(value, key=lambda k: k.encode("utf-16be"))
        return "{" + ",".join(_serialize(k) + ":" + _serialize(value[k]) for k in keys) + "}"
    raise TypeError("value is not JSON")


def canonicalize(value: Any) -> bytes:
    return _serialize(value).encode("utf-8")


def subject_hash(value: Any) -> str:
    return hashlib.sha256(canonicalize(value)).hexdigest()


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON key")
        value[key] = item
    return value


def _reject_constant(_):
    raise ValueError("non-finite JSON number")


def loads_strict(raw: str | bytes):
    """Parse UTF-8 JSON and enforce the same input domain as canonicalize."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    value = json.loads(raw, object_pairs_hook=_pairs, parse_constant=_reject_constant)
    canonicalize(value)
    return value
