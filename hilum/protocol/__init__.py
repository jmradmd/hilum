"""Local, version-pinned contract resources for Hilum consumers."""

import json
import math
from decimal import Decimal
from importlib.resources import files


def load_contract(filename: str) -> dict:
    """Load a named v1 JSON resource without network or working-directory dependencies."""
    if not filename.endswith(".json") or "/" in filename or "\\" in filename:
        raise ValueError("Expected a v1 JSON filename")
    return json.loads(files(__package__).joinpath("v1", filename).read_text(encoding="utf-8"))


def _number(value: float) -> str:
    """Use binary64 shortest-roundtrip digits and ECMAScript exponent thresholds."""
    if not math.isfinite(value):
        raise ValueError("Non-finite JSON number")
    if value == 0:
        return "0"
    decimal = Decimal(repr(value))
    if -6 <= decimal.adjusted() < 21:
        whole, dot, fraction = format(decimal, "f").partition(".")
        fraction = fraction.rstrip("0")
        return whole + (dot + fraction if fraction else "")
    mantissa, exponent = format(decimal, "e").split("e")
    return mantissa.removesuffix(".0") + "e" + format(int(exponent), "+d")


def _canonical(value: object) -> str:
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("JSON object keys must be strings")
        keys = sorted(value, key=lambda key: key.encode("utf-16be"))
        return "{" + ",".join(_canonical(k) + ":" + _canonical(value[k]) for k in keys) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(_canonical, value)) + "]"
    if isinstance(value, float):
        return _number(value)
    if isinstance(value, int) and abs(value) > 2**53 - 1:
        raise ValueError("Supply binary64 or a string for integers outside the interoperable range")
    if value is None or isinstance(value, (bool, int, str)):
        return json.dumps(value, ensure_ascii=False)
    raise TypeError(f"Unsupported JSON type: {type(value).__name__}")


def jcs_bytes(value: object) -> bytes:
    """RFC 8785 reference serialization for parsed I-JSON values."""
    return _canonical(value).encode("utf-8")
