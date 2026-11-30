"""RFC 8785 canonical JSON for the IEEE-754 binary64 data model."""

import json
import math
from typing import Any


def _number(value: int | float) -> str:
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError("JCS numbers must be finite binary64 values") from exc
    if not math.isfinite(number):
        raise ValueError("JCS numbers must be finite binary64 values")
    if number == 0:
        return "0"

    # Python and ECMAScript select the shortest round-tripping significand,
    # nearest to the binary64 value with ties to even. Their notation differs.
    sign = "-" if number < 0 else ""
    mantissa, _, exponent_text = repr(abs(number)).partition("e")
    whole, _, fraction = mantissa.partition(".")
    digits = whole + fraction
    leading_zeroes = len(digits) - len(digits.lstrip("0"))
    position = len(whole) + int(exponent_text or "0") - leading_zeroes
    digits = digits.lstrip("0").rstrip("0")

    if 0 < position <= 21:
        return (sign + digits[:position] + "." + digits[position:]
                if position < len(digits) else sign + digits.ljust(position, "0"))
    if -5 <= position <= 0:
        return sign + "0." + "0" * -position + digits
    fraction = "." + digits[1:] if len(digits) > 1 else ""
    return f"{sign}{digits[0]}{fraction}e{position - 1:+d}"


def _string(value: str) -> str:
    value.encode("utf-8")  # Reject lone surrogates.
    return json.dumps(value, ensure_ascii=False)


def canonicalize(obj: Any) -> str:
    """Serialize JSON data to canonical Unicode text."""
    if obj is None:
        return "null"
    if isinstance(obj, bool):
        return "true" if obj else "false"
    if isinstance(obj, str):
        return _string(obj)
    if isinstance(obj, (int, float)):
        return _number(obj)
    if isinstance(obj, list):
        return "[" + ",".join(map(canonicalize, obj)) + "]"
    if isinstance(obj, dict):
        if any(not isinstance(key, str) for key in obj):
            raise TypeError("JCS object keys must be strings")
        keys = sorted(obj, key=lambda k: k.encode("utf-16-be"))
        return "{" + ",".join(_string(key) + ":" + canonicalize(obj[key]) for key in keys) + "}"
    raise TypeError(f"Unsupported JCS value: {type(obj).__name__}")


def canonicalize_bytes(obj: Any) -> bytes:
    """Serialize JSON data to canonical UTF-8 bytes."""
    return canonicalize(obj).encode("utf-8")
