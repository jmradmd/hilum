import json
import re
from datetime import datetime
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from .errors import RelayError

ROOT = Path(__file__).resolve().parents[2]
PROTOCOL = ROOT / "hilum/protocol/v1"


def load(name):
    return json.loads((PROTOCOL / (name + ".json")).read_text())


SCHEMAS = {
    name: load(name + ".schema") for name in ("common", "roles", "thread", "thread-message", "audit-event")
}
REGISTRY = Registry().with_resources((s["$id"], Resource.from_contents(s)) for s in SCHEMAS.values())
FORMATS = FormatChecker()


@FORMATS.checks("date-time", raises=ValueError)
def timestamp(value):
    if not isinstance(value, str):
        return True
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
        value,
    ):
        return False
    datetime.fromisoformat(value.upper())
    return True


VALIDATORS = {
    name: Draft202012Validator(schema, registry=REGISTRY, format_checker=FORMATS)
    for name, schema in SCHEMAS.items()
}
ROLES = load("roles")
MATRIX = load("authz-matrix")
LOOP = load("loop-transitions")
LIBRARY = yaml.safe_load((ROOT / "config/question-library/core.v1.yaml").read_text())
VERSION = "1.1.0"


def validate(name, obj):
    error = next(VALIDATORS[name].iter_errors(obj), None)
    if error:
        if (
            name == "thread-message"
            and isinstance(obj, dict)
            and obj.get("type") in {"patient_instruction", "question"}
            and list(error.absolute_path) == ["body", "discloses_result"]
        ):
            raise RelayError(422, "LIBRARY_MISMATCH", "Result disclosure is forbidden for this item")
        path = ".".join(map(str, error.absolute_path))
        raise RelayError(422, "SCHEMA_INVALID", f"{name} {path}: {error.validator} constraint failed")
