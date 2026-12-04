"""Compose sandbox thread participants from config/roles/arsenal/*.yaml."""

import json
import os
import re
from pathlib import Path
from typing import Literal
from uuid import uuid4

import yaml
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

ROOT = Path(__file__).resolve().parents[3]
ARSENAL_DIR = ROOT / "config/roles/arsenal"
REGISTRY = {
    entry["role"]: entry for entry in json.loads((ROOT / "hilum/protocol/v1/roles.json").read_text())["roles"]
}

# Maps YAML family directory names to canonical API family keys and frozen roles.json wire roles.
FAMILY_BINDINGS: dict[str, tuple[str, tuple[str, ...]]] = {
    "radiologist": ("radiologist", ("radiologist",)),
    "md-do": ("ordering_provider", ("ordering_provider", "covering_provider")),
    "np-pa": ("np_pa", ("ordering_provider", "covering_provider")),
    "rad-tech": ("technologist", ("technologist",)),
    "scheduler": ("scheduler", ("care_navigator",)),
    "navigator": ("care_navigator", ("care_navigator",)),
    "patient": ("patient", ("patient", "patient_proxy")),
}
SUB_HARNESS_SLUGS: dict[tuple[str, str], str] = {("np-pa", "pcp"): "primary_care"}
WIRE_ROLE_ALIASES = {"covering_provider": "ordering_provider", "patient_proxy": "patient"}
FAMILY_ALIASES = {
    **WIRE_ROLE_ALIASES,
    "md-do": "ordering_provider",
    "md_do": "ordering_provider",
    "np-pa": "np_pa",
    "rad-tech": "technologist",
    "rad_tech": "technologist",
    "navigator": "care_navigator",
}
SERVICE_IDS = {
    "radiologist": "radiologist-agent",
    "ordering_provider": "provider-agent",
    "care_navigator": "navigator-agent",
    "technologist": "technologist-agent",
}
_EXTRA_FIELDS = (
    "discloses_result",
    "guidelines",
    "protocol_examples",
    "screening_checks",
    "status_updates",
    "scope_of_practice",
    "accountability",
    "ehr_access",
    "reading_level",
    "proxy",
    "safety",
)


def _capabilities(doc: dict) -> list[str]:
    tools = set(doc.get("allowed_tools") or ())
    caps: list[str] = []
    if doc.get("protocoling_builtin"):
        caps.append("protocoling")
    if doc.get("family") == "scheduler" and any(t.startswith("schedule.") for t in tools):
        caps.append("scheduling")
    if any(t.startswith("barrier.") for t in tools):
        caps.append("barrier_resolution")
    if "followup.accept_handoff" in tools:
        caps.append("handoff")
    if "companion.chat_state_gated" in tools:
        caps.append("state_gated_companion")
    if "emergency_checkin.start" in tools:
        caps.append("emergency_screen")
    return caps


def _canonical_sub_slug(yaml_family: str, raw_sub: str) -> str:
    return SUB_HARNESS_SLUGS.get((yaml_family, raw_sub), raw_sub.replace("-", "_"))


def _entry_from_yaml(doc: dict, wire_roles: tuple[str, ...]) -> dict:
    role = REGISTRY[wire_roles[0]]
    may_ack = bool(doc["may_acknowledge"])
    if may_ack != bool(role["may_acknowledge"]):
        raise ValueError(f"YAML may_acknowledge mismatch with roles.json for {doc.get('role_id')}")
    entry = {
        "role_id": doc["role_id"],
        "display_name": doc["display_name"],
        "version": str(doc["version"]),
        "protocoling_builtin": bool(doc["protocoling_builtin"]),
        "built_in_capabilities": _capabilities(doc),
        "may_acknowledge": may_ack,
        "agent_actor_allowed": bool(role["agent_actor_allowed"]),
        "allowed_tools": list(doc.get("allowed_tools") or ()),
        "forbidden_tools": list(doc.get("forbidden_tools") or ()),
        "escalation_targets": list(doc.get("escalation_targets") or ()),
        "human_gates": list(doc.get("human_gates") or ()),
        "example_scenarios": list(doc.get("example_scenarios") or ()),
    }
    for key in _EXTRA_FIELDS:
        if key in doc:
            entry[key] = doc[key]
    return entry


def load_arsenal(arsenal_dir: Path | None = None) -> tuple[dict[str, dict], dict[str, dict], str]:
    base = arsenal_dir or ARSENAL_DIR
    index = yaml.safe_load((base / "index.yaml").read_text(encoding="utf-8"))
    families: dict[str, dict] = {}
    harnesses: dict[str, dict] = {}
    for fam_entry in index["families"]:
        yaml_family = fam_entry["family"]
        if yaml_family not in FAMILY_BINDINGS:
            raise ValueError(f"Unmapped arsenal family in index.yaml: {yaml_family}")
        api_family, wire_roles = FAMILY_BINDINGS[yaml_family]
        family_doc = None
        sub_harnesses: dict[str, dict] = {}
        sub_aliases: dict[str, str] = {}
        for rel_path in fam_entry["files"]:
            doc = yaml.safe_load((base / rel_path).read_text(encoding="utf-8"))
            if "chest_rad_protocoling" in json.dumps(doc).lower():
                raise ValueError(f"Forbidden standalone protocoling role in {rel_path}")
            harnesses[doc["role_id"]] = doc
            if doc.get("sub_harness") is None:
                family_doc = doc
            else:
                raw_sub = str(doc["sub_harness"])
                slug = _canonical_sub_slug(yaml_family, raw_sub)
                sub_entry = _entry_from_yaml(doc, wire_roles)
                sub_entry["yaml_sub_harness"] = raw_sub
                sub_harnesses[slug] = sub_entry
                if raw_sub != slug:
                    sub_aliases[raw_sub] = slug
        if family_doc is None:
            raise ValueError(f"Missing _family.yaml definition for {yaml_family}")
        spec = _entry_from_yaml(family_doc, wire_roles)
        spec.update(
            family_id=api_family,
            yaml_family=yaml_family,
            wire_roles=list(wire_roles),
            credentials=list(family_doc.get("accountable_credentials") or ()),
            sub_harnesses=sub_harnesses,
        )
        if sub_aliases:
            spec["sub_harness_aliases"] = sub_aliases
        families[api_family] = spec
    return families, harnesses, str(index.get("arsenal_version", "1.0.0"))


FAMILIES, HARNESSES, ARSENAL_VERSION = load_arsenal()
PARENTS = WIRE_ROLE_ALIASES


class Harness(BaseModel):
    model_config = ConfigDict(extra="forbid")
    family: str
    sub_harness: str | None = None
    wire_role: str | None = None
    actor_type: Literal["human", "agent"] = "human"
    participant_id: str | None = Field(default=None, min_length=1, max_length=128)
    credential: str | None = None


class Sandbox(BaseModel):
    model_config = ConfigDict(extra="forbid")
    roles: list[Harness | str] = Field(min_length=1, max_length=64)
    sub_harnesses: dict[str, str] = Field(default_factory=dict)
    create_on_relay: bool = Field(
        default=False, validation_alias=AliasChoices("create_on_relay", "create_relay_thread")
    )
    patient_ref: str = Field(default="Patient/syn-patient-casea", min_length=1, max_length=128)
    accession: str = Field(default="SYN-ACC-A001", min_length=1, max_length=128)
    scenario_id: str = Field(default="hero.dvt-pe", min_length=1, max_length=128)
    category: Literal[1, 2, 3] = 3


def _resolve_sub_harness(harness: dict, raw_sub: str | None) -> str | None:
    if raw_sub is None:
        return None
    if raw_sub in harness["sub_harnesses"]:
        return raw_sub
    aliases = harness.get("sub_harness_aliases") or {}
    if raw_sub in aliases:
        return aliases[raw_sub]
    normalized = raw_sub.replace("-", "_")
    if normalized in harness["sub_harnesses"]:
        return normalized
    raise ValueError(f"Unknown {harness['family_id']} sub-harness")


def _require_synthetic_ids(profile: str | None, caller: dict | None, auth_method: str | None) -> bool:
    return (
        (profile or "").strip().lower() in {"", "demo"}
        or caller is None
        or auth_method not in ("oidc", "smart_pkce")
    )


async def spawn_sandbox(request: Sandbox, relay=None, *, caller: dict | None = None,
                        auth_method: str | None = None):
    if _require_synthetic_ids(os.getenv("APP_PROFILE"), caller, auth_method):
        if not re.fullmatch(r"^Patient/syn-[A-Za-z0-9.-]+$", request.patient_ref):
            raise ValueError("Synthetic patient reference required")
        if not re.fullmatch(r"^SYN-[A-Za-z0-9.-]+$", request.accession):
            raise ValueError("Synthetic accession required")

    participants, bindings, ids = [], [], set()
    for raw in request.roles:
        if isinstance(raw, str):
            spec = Harness(family=raw, sub_harness=request.sub_harnesses.get(raw))
        else:
            spec = raw
        family = FAMILY_ALIASES.get(spec.family, spec.family)
        if family not in FAMILIES:
            raise ValueError(f"Unknown harness family: {spec.family}")
        harness = FAMILIES[family]
        sub_slug = _resolve_sub_harness(harness, spec.sub_harness)
        selected = harness["sub_harnesses"][sub_slug] if sub_slug is not None else harness
        role = spec.wire_role or (spec.family if spec.family in WIRE_ROLE_ALIASES else harness["wire_roles"][0])
        if (
            role not in harness["wire_roles"]
            or (spec.family in WIRE_ROLE_ALIASES and role != spec.family)
            or not REGISTRY[role][spec.actor_type + "_actor_allowed"]
        ):
            raise ValueError(f"Invalid protocol role or actor for {family}")
        if spec.credential is not None and spec.credential not in harness["credentials"]:
            raise ValueError(f"Invalid credential for {family}")
        default_id = SERVICE_IDS.get(role) if spec.actor_type == "agent" else None
        pid = spec.participant_id or (
            default_id if default_id and default_id not in ids else f"{family}-{uuid4().hex[:12]}"
        )
        if pid in ids:
            raise ValueError("Participant IDs must be unique")
        participant = dict(participant_id=pid, role=role, actor_type=spec.actor_type)
        ids.add(pid)
        participants.append(participant)
        bindings.append(
            {
                **spec.model_dump(),
                **participant,
                "family": family,
                "sub_harness": sub_slug,
                "role_id": selected["role_id"],
                "protocoling_builtin": selected["protocoling_builtin"],
                "built_in_capabilities": selected["built_in_capabilities"],
                "may_acknowledge": spec.actor_type == "human" and selected["may_acknowledge"],
            }
        )
    if request.create_on_relay and caller and caller.get("participant_id") not in ids:
        c_role = caller.get("role")
        c_type = caller.get("actor_type")
        if c_role in REGISTRY and REGISTRY[c_role].get(f"{c_type}_actor_allowed"):
            participants.append(
                dict(participant_id=caller["participant_id"], role=c_role, actor_type=c_type)
            )
            ids.add(caller["participant_id"])
    thread = dict(
        thread_id=str(uuid4()),
        participants=participants,
        discloses_result=False,
        **request.model_dump(include={"accession", "patient_ref", "scenario_id", "category"}),
    )
    if request.create_on_relay:
        if relay is None:
            raise ValueError("Authenticated relay session required")
        thread = await relay.create_thread(thread)
    sandbox_id = thread["thread_id"]
    return {
        "ok": True,
        "sandbox_id": sandbox_id,
        "thread_id": thread["thread_id"],
        "thread": thread,
        "participants": participants,
        "harnesses": bindings,
        "bindings": bindings,
        "scenario_id": request.scenario_id,
        "category": request.category,
        "relay_backed": request.create_on_relay,
    }
