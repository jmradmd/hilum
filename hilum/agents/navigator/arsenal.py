"""Compose synthetic thread participants without extending the frozen role registry."""

import json
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

ROOT = Path(__file__).resolve().parents[3]
REGISTRY = {
    entry["role"]: entry for entry in json.loads((ROOT / "hilum/protocol/v1/roles.json").read_text())["roles"]
}


def _family(wire, specialties=(), *, capabilities=(), credentials=()):
    role = REGISTRY[wire[0]]
    common = dict(
        built_in_capabilities=list(capabilities),
        may_acknowledge=role["may_acknowledge"],
        agent_actor_allowed=role["agent_actor_allowed"],
    )
    return {
        **common,
        "wire_roles": list(wire),
        "credentials": list(credentials),
        "sub_harnesses": {name: dict(common) for name in specialties},
    }


FAMILIES = {
    "radiologist": _family(
        ("radiologist",),
        ("abdominal", "chest", "neuro", "msk", "ir", "breast"),
        capabilities=("protocoling",),
    ),
    "ordering_provider": _family(
        ("ordering_provider", "covering_provider"),
        ("ed", "hospitalist", "ortho", "oncology", "pcp"),
        credentials=("MD", "DO"),
    ),
    "np_pa": _family(
        ("ordering_provider", "covering_provider"),
        ("ed", "ortho", "hospitalist", "oncology", "primary_care"),
        credentials=("NP", "PA"),
    ),
    "technologist": _family(("technologist",), ("ct", "us", "mri", "xray_fluoro")),
    "scheduler": _family(("care_navigator",), capabilities=("scheduling",)),
    "care_navigator": _family(("care_navigator",), capabilities=("barrier_resolution", "handoff")),
    "patient": _family(
        ("patient", "patient_proxy"), capabilities=("state_gated_companion", "emergency_screen")
    ),
}
PARENTS = {"covering_provider": "ordering_provider", "patient_proxy": "patient"}
SERVICE_IDS = {
    "radiologist": "radiologist-agent",
    "ordering_provider": "provider-agent",
    "care_navigator": "navigator-agent",
}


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
    patient_ref: str = Field(default="Patient/syn-patient-casea", pattern=r"^Patient/syn-[A-Za-z0-9.-]+$")
    accession: str = Field(default="SYN-ACC-A001", pattern=r"^SYN-[A-Za-z0-9.-]+$")
    scenario_id: str = Field(default="hero.dvt-pe", min_length=1, max_length=128)
    category: Literal[1, 2, 3] = 3


async def spawn_sandbox(request: Sandbox, relay=None):
    participants, bindings, ids = [], [], set()
    for raw in request.roles:
        if isinstance(raw, str):
            spec = Harness(family=raw, sub_harness=request.sub_harnesses.get(raw))
        else:
            spec = raw
        family = PARENTS.get(spec.family, spec.family)
        if family not in FAMILIES:
            raise ValueError(f"Unknown harness family: {spec.family}")
        harness = FAMILIES[family]
        if spec.sub_harness is not None and spec.sub_harness not in harness["sub_harnesses"]:
            raise ValueError(f"Unknown {family} sub-harness")
        role = spec.wire_role or (spec.family if spec.family in PARENTS else harness["wire_roles"][0])
        if (
            role not in harness["wire_roles"]
            or (spec.family in PARENTS and role != spec.family)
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
                "built_in_capabilities": harness["built_in_capabilities"],
                "may_acknowledge": spec.actor_type == "human" and harness["may_acknowledge"],
            }
        )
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
