"""Shared contracts for the standalone tumor board harnesses."""

import re
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.resources import as_file, files
from inspect import isawaitable
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from hilum_core import grounding
from hilum_core.egress import EgressDeniedError, check_destination_allowed
from hilum_core.jcs import loads_strict
from hilum_core.tool_policy import ArsenalToolRegistry as CoreArsenalToolRegistry

TEXT = {"type": "string"}
BOOLEAN = {"type": "boolean"}
IDENTIFIER = {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"}
SHA256 = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
DATE = {"type": "string", "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"}
TZID = {"type": "string", "minLength": 1, "maxLength": 128}
TIMESTAMP = {
    "type": "string",
    "pattern": (r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
                r"(?:\.[0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$"),
}
OFFSET = {"type": "string", "pattern": r"^-P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$"}
IDENTIFIED = frozenset({"matched", "confirmed"})
RESOLVED_EPISODES = frozenset({"single", "confirmed"})
VERDICT_MODE = "unconfirmed_episode_verdict"
IDENTITY_GUARD = {
    "identity_status": IDENTIFIER, "identity_revoked": BOOLEAN, "case_withdrawn": BOOLEAN,
}
PRE_MODEL_CONTEXT = {
    "schema": None, "required_checks": frozenset(), "verbatim_spans": (), "verified_texts": (),
    "verified_text": None, "pre_gate_verified_text": None, "signed_text": None, "verbatim_mode": True,
}


def closed(properties, *, required=None):
    return {"type": "object", "properties": properties, "additionalProperties": False,
            "required": list(properties if required is None else required)}


def array(items, **constraints):
    return {"type": "array", "items": items, **constraints}


def abstain():
    return {"status": "abstained", "origin": "model"}


def _has_relevance_hint(value):
    if isinstance(value, Mapping):
        return ("relevance_hint" in value
                or any(_has_relevance_hint(item) for item in value.values()))
    return isinstance(value, (list, tuple)) and any(_has_relevance_hint(item) for item in value)


class ArsenalToolRegistry(CoreArsenalToolRegistry):
    """Load policies from the packaged, internal tumor board family."""

    @classmethod
    def from_yaml(cls, role_id, *, audit_hook=None):
        if role_id not in {"tb_submitter", "tb_coordinator", "tb_radiologist"}:
            raise ValueError("unknown tumor board role")
        resource = files("hilum_core").joinpath("roles", "tumor_board", f"{role_id}.yaml")
        with as_file(resource) as policy_path:
            registry = cls.from_arsenal(policy_path, audit_hook=audit_hook)
        if registry.role_id != role_id:
            raise ValueError("tumor board policy role mismatch")
        return registry

    async def call(self, call, peer_permitted=True):
        if (self.policy.denial_reason(call.name) is None
                and _has_relevance_hint(call.arguments)):
            return {"error": "INVALID_TOOL_ARGUMENTS"}
        return await super().call(call, peer_permitted)


class Harness:
    def __init__(self, tools, *, audit_hook=None):
        self.registry = ArsenalToolRegistry.from_yaml(self.role_id, audit_hook=audit_hook)
        if self.registry.policy.allowed_tools != tools.keys():
            raise ValueError("tumor board policy does not match registered tools")
        for name, (schema, handler) in tools.items():
            self.registry.register(SimpleNamespace(name=name, description=name, parameters=schema), handler)

    async def call_tool(self, name, arguments):
        return await self.registry.call(SimpleNamespace(name=name, arguments=arguments))


def tool(schema, function):
    async def handler(arguments):
        return function(**arguments)
    return schema, handler


class ModelHarness(Harness):
    """Bind one explicit provider, destination endpoint, and sync or async transport.

    ``transport`` is invoked as ``transport(endpoint_url, request)`` and must dispatch
    exclusively to the supplied ``endpoint_url`` (e.g., via ``hilum.llm.egress.post_checked``).
    Because ``hilum-core`` has no HTTP client dependency, ``mtls_verified`` reflects the
    caller's or transport's attested TLS verification state and never overrides a transport
    whose ``mtls_verified`` attribute is ``False``.
    """

    def __init__(
        self, tools, *, llm_enabled=False, provider=None, endpoint_url=None,
        transport=None, mtls_verified=False, audit_hook=None,
    ):
        if type(llm_enabled) is not bool:
            raise TypeError("llm_enabled must be a boolean")
        if type(mtls_verified) is not bool:
            raise TypeError("mtls_verified must be a boolean")
        if llm_enabled and (
            not isinstance(provider, str) or not provider.strip()
            or not isinstance(endpoint_url, str) or not endpoint_url.strip()
            or not callable(transport)
        ):
            raise ValueError("enabled LLM slot requires an explicit provider, endpoint_url, and transport")
        self._model = (provider, endpoint_url, transport, mtls_verified) if llm_enabled else None
        super().__init__(tools, audit_hook=audit_hook)

    @property
    def llm_enabled(self):
        return self._model is not None

    def _model_context(self, context, *, mode):
        if self._model is None:
            raise PermissionError("tumor board LLM slot is disabled")
        if not isinstance(context, grounding.V1V9Context):
            raise PermissionError("tumor board LLM slot requires authoritative case context")
        snapshot = deepcopy(context)
        if not isinstance(snapshot.episode_status, str) or not snapshot.episode_status:
            raise PermissionError("tumor board LLM slot requires an episode status")
        if mode == VERDICT_MODE and snapshot.episode_status in RESOLVED_EPISODES:
            raise PermissionError("episode verdict requires an unconfirmed episode")
        base = replace(snapshot, **(PRE_MODEL_CONTEXT | {"schema": closed({}), "slot_mode": mode}))
        if not grounding.verify_v1_v9({}, base, required_checks={"V1", "V2", "V3"}).ok:
            raise PermissionError("tumor board LLM slot requires a verified identity, episode and subject")
        return base

    async def _complete(self, request):
        provider, endpoint_url, transport, mtls_verified = self._model
        transport_vars = getattr(transport, "__dict__", {})
        if "endpoint_url" in transport_vars or isinstance(getattr(type(transport), "endpoint_url", None), property):
            transport_url = getattr(transport, "endpoint_url", None)
            if transport_url is not None and str(transport_url) != endpoint_url:
                raise EgressDeniedError(f"LLM egress denied for {provider}: transport endpoint mismatch")
        transport_mtls = getattr(transport, "mtls_verified", None)
        if isinstance(transport_mtls, bool):
            effective_mtls = mtls_verified and transport_mtls
        else:
            effective_mtls = mtls_verified
        check_destination_allowed(provider, endpoint_url, mtls_verified=effective_mtls)
        response = transport(endpoint_url, request)
        if isawaitable(response):
            response = await response
        if isinstance(response, (str, bytes)):
            try:
                return loads_strict(response)
            except (ValueError, RecursionError):
                return None
        return deepcopy(response)


def verify_model(response, context, schema, *, required_checks, spans=()):
    return grounding.verify_v1_v9(
        response, replace(context, schema=schema, verbatim_spans=tuple(spans), verbatim_mode=True),
        required_checks=required_checks,
    ).ok


def parse_timestamp(value):
    if not re.fullmatch(TIMESTAMP["pattern"], value):
        raise ValueError("expected an RFC3339 timestamp")
    return datetime.fromisoformat(value.upper())


def utc_iso(value):
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _wall_time_utc(wall, zone):
    # PR-5 selects fold=0 in an overlap and the first valid instant in a gap.
    def roundtrip(candidate):
        utc = candidate.replace(tzinfo=zone, fold=0).astimezone(UTC)
        return utc, utc.astimezone(zone).replace(tzinfo=None)

    utc, local = roundtrip(wall)
    if wall == local:
        return utc
    lo, hi = wall, local
    while hi - lo > timedelta(microseconds=1):
        mid = lo + (hi - lo) // 2
        if roundtrip(mid)[1] == mid:
            hi = mid
        else:
            lo = mid
    return roundtrip(hi)[0]


def compute_deadline_at(anchor_at, tzid, offset):
    """Apply PR-5 calendar days in local time and elapsed units in UTC."""
    zone = ZoneInfo(tzid)
    anchor = parse_timestamp(anchor_at)
    local = anchor.astimezone(zone)
    if not anchor_at.upper().endswith("Z") and anchor.utcoffset() != local.utcoffset():
        raise ValueError("deadline anchor offset disagrees with its time zone")
    match = re.fullmatch(OFFSET["pattern"], offset)
    if not match:
        raise ValueError("expected a negative ISO8601 deadline offset")
    days, hours, minutes, seconds = (int(value or 0) for value in match.groups())
    if not any((days, hours, minutes, seconds)):
        raise ValueError("deadline offset must be nonzero")
    base = (_wall_time_utc(local.replace(tzinfo=None) - timedelta(days=days), zone)
            if days else anchor.astimezone(UTC))
    return base - timedelta(hours=hours, minutes=minutes, seconds=seconds)
