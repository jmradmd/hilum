import json
import re
from datetime import datetime
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from .contracts import load_v12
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
VERSION_V120 = "1.2.0"
SUPPORTED_CONTRACT_VERSIONS = (VERSION, VERSION_V120)
TB_THREAD_KIND = "tb_case_appearance"
TB_GATES = ("review_attestation", "identity_confirmation", "agenda_publication")

SCHEMAS_V12 = {name: load_v12(name + ".schema") for name in SCHEMAS}
REGISTRY_V12 = Registry().with_resources((s["$id"], Resource.from_contents(s)) for s in SCHEMAS_V12.values())
VALIDATORS_V12 = {
    name: Draft202012Validator(schema, registry=REGISTRY_V12, format_checker=FORMATS)
    for name, schema in SCHEMAS_V12.items()
}
VALIDATORS_V12["deadline_policy"] = VALIDATORS_V12["common"].evolve(
    schema={"$ref": SCHEMAS_V12["common"]["$id"] + "#/$defs/deadline_policy"}
)
ROLES_V12 = load_v12("roles")
MATRIX_V12 = load_v12("authz-matrix")
TB_ROLES = {r["role"] for r in ROLES_V12["roles"]} - {r["role"] for r in ROLES["roles"]}


def validate(name, obj, version=VERSION):
    if version not in SUPPORTED_CONTRACT_VERSIONS:
        raise RelayError(422, "SCHEMA_INVALID", "Unsupported contract version")
    validators = VALIDATORS if version == VERSION else VALIDATORS_V12
    error = next(validators[name].iter_errors(obj), None)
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
