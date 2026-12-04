"""Arsenal YAML policy enforcement for standalone harnesses."""
import asyncio
import logging
from dataclasses import dataclass
from hashlib import sha256
from inspect import isawaitable
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator
from referencing import Registry

LOG = logging.getLogger(__name__)


def _read_policy(path):
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ValueError("cannot read arsenal policy") from exc


def _parse_policy(raw):
    try:
        return yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ValueError("invalid arsenal policy YAML") from exc


@dataclass(frozen=True)
class ArsenalToolPolicy:
    allowed_tools: frozenset[str]
    forbidden_tools: frozenset[str]
    role_id: str | None = None

    @classmethod
    def from_arsenal(cls, role_or_path, *, arsenal_dir=None, expected_sha256=None):
        if isinstance(role_or_path, Path):
            raw = _read_policy(role_or_path)
            if expected_sha256 is not None and sha256(raw).hexdigest() != expected_sha256:
                raise ValueError("arsenal policy digest mismatch")
            doc = _parse_policy(raw)
        elif isinstance(role_or_path, str):
            directory = Path(arsenal_dir) if arsenal_dir is not None else Path(__file__).parent / "roles/tumor_board"
            matches = []
            for path in sorted(directory.rglob("*.yaml")):
                if path.name == "index.yaml":
                    continue
                raw = _read_policy(path)
                if expected_sha256 is not None and sha256(raw).hexdigest() != expected_sha256:
                    continue
                candidate = _parse_policy(raw)
                if isinstance(candidate, dict) and candidate.get("role_id") == role_or_path:
                    matches.append(candidate)
            if not matches and expected_sha256 is not None:
                raise ValueError("arsenal policy digest mismatch")
            if len(matches) != 1:
                raise ValueError("missing or ambiguous arsenal role")
            doc = matches[0]
        elif isinstance(role_or_path, dict):
            if expected_sha256 is not None:
                raise ValueError("arsenal policy digest requires file bytes")
            doc = role_or_path
        else:
            raise ValueError("expected an arsenal role ID, YAML path, or policy dict")

        if not isinstance(doc, dict):
            raise ValueError("arsenal policy must be a mapping")
        role_id = doc.get("role_id")
        if role_id is not None and not isinstance(role_id, str):
            raise ValueError("arsenal policy role_id must be a string")
        for name in ("allowed_tools", "forbidden_tools"):
            tools = doc.get(name)
            if not isinstance(tools, list) or not all(isinstance(tool, str) for tool in tools):
                raise ValueError(f"arsenal policy requires {name} as a list of strings")
        return cls(frozenset(doc["allowed_tools"]), frozenset(doc["forbidden_tools"]), role_id)

    def denial_reason(self, name):
        if name in self.forbidden_tools:
            return "FORBIDDEN_TOOL"
        if name not in self.allowed_tools:
            return "NOT_IN_ALLOWED_TOOLS"
        return None


class ArsenalToolRegistry:
    """Register structural tool specs and dispatch async handlers."""
    def __init__(self, policy: ArsenalToolPolicy, *, audit_hook=None):
        self.policy = policy
        self._tools = {}
        self._audit_hook = audit_hook
        self._audit_tasks = set()
        self.denial_audit_log = []

    @classmethod
    def from_arsenal(cls, role_or_path, *, arsenal_dir=None, audit_hook=None, expected_sha256=None):
        policy = ArsenalToolPolicy.from_arsenal(role_or_path, arsenal_dir=arsenal_dir, expected_sha256=expected_sha256)
        return cls(policy, audit_hook=audit_hook)

    @property
    def role_id(self):
        return self.policy.role_id

    def _record_denial(self, name, reason, stage):
        event = {"event": "tool_denied", "role_id": self.role_id, "tool_name": name, "reason": reason, "stage": stage}
        self.denial_audit_log.append(event)
        if self._audit_hook is not None:
            try:
                return self._audit_hook(event.copy())
            except Exception as exc:
                LOG.warning("Tool denial audit hook failed (%s)", type(exc).__name__)

    @staticmethod
    async def _await_audit(pending):
        try:
            await pending
        except Exception as exc:
            LOG.warning("Tool denial audit hook failed (%s)", type(exc).__name__)

    def register(self, spec, handler, *, peer=False):
        if reason := self.policy.denial_reason(spec.name):
            pending = self._record_denial(spec.name, reason, "register")
            if isawaitable(pending):
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    asyncio.run(self._await_audit(pending))
                else:
                    task = loop.create_task(self._await_audit(pending))
                    self._audit_tasks.add(task)
                    task.add_done_callback(self._audit_tasks.discard)
            raise PermissionError(f"Tool not permitted by arsenal policy: {spec.name}")
        if spec.name in self._tools or spec.name == "grounding_gate":
            raise ValueError("reserved/duplicate tool")
        Draft202012Validator.check_schema(spec.parameters)
        self._tools[spec.name] = spec, handler, peer

    @property
    def specs(self):
        return [spec for spec, _, _ in self._tools.values()]

    def is_peer(self, name):
        return name in self._tools and self._tools[name][2]

    async def call(self, call, peer_permitted=True):
        reason = self.policy.denial_reason(call.name)
        if reason is None:
            entry = self._tools.get(call.name)
            if entry is None:
                reason = "UNREGISTERED_TOOL"
            elif entry[2] and not peer_permitted:
                reason = "PEER_NOT_PERMITTED"
        if reason is not None:
            pending = self._record_denial(call.name, reason, "call")
            if isawaitable(pending):
                await self._await_audit(pending)
            return {"error": "TOOL_NOT_PERMITTED"}
        spec, handler, _ = entry
        if not Draft202012Validator(spec.parameters, registry=Registry()).is_valid(call.arguments):
            return {"error": "INVALID_TOOL_ARGUMENTS"}
        return await handler(call.arguments)
