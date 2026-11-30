"""RFC 8785 serialization of I-JSON values, over the binary64 number domain."""

import json
import math
from hashlib import sha256


def _number(value):
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError("Number exceeds binary64 range") from exc
    if not math.isfinite(number):
        raise ValueError("Non-finite number")
    if number == 0:
        return "0"
    # Python repr and ECMAScript select the closest shortest round-trip decimal,
    # ties to even. Their placement of the decimal point and exponent differs.
    mantissa, _, exponent = repr(abs(number)).partition("e")
    whole, _, fraction = mantissa.partition(".")
    digits = whole + fraction
    point = len(whole) + int(exponent or 0)
    point -= len(digits) - len(digits.lstrip("0"))
    digits = digits.strip("0")
    if 0 < point <= 21:
        result = digits[:point].ljust(point, "0")
        if point < len(digits):
            result += "." + digits[point:]
    elif -6 < point <= 0:
        result = "0." + "0" * -point + digits
    else:
        result = digits[0]
        if len(digits) > 1:
            result += "." + digits[1:]
        result += f"e{point - 1:+d}"
    return ("-" if number < 0 else "") + result


def _render(value):
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("Object keys must be strings")
        keys = sorted(value, key=lambda k: k.encode("utf-16-be"))
        return "{" + ",".join(_render(k) + ":" + _render(value[k]) for k in keys) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(_render, value)) + "]"
    if value is None or isinstance(value, (str, bool)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (int, float)):
        return _number(value)
    raise ValueError("Unsupported JSON value")


def canonicalize(value) -> bytes:
    return _render(value).encode("utf-8")


def subject_hash(obj) -> str:
    return sha256(canonicalize(obj)).hexdigest()
