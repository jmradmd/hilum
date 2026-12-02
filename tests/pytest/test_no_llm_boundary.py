"""The deterministic relay and patient gateway can be checked without a stack."""
import ast
import base64
import hashlib
import importlib.util
import json
import re
import shlex
import subprocess
import sys
import tomllib

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from jsonschema import Draft202012Validator
import pytest
import yaml

LLM = {"openai", "anthropic", "google", "google_genai", "ollama", "litellm", "hilum.llm"}
HTTP = {"httpx", "requests", "aiohttp", "urllib3", "urllib.request", "http.client"}


def matches(module, forbidden):
    return any(module == root or module.startswith(root + ".") for root in forbidden)


def imported_modules(path, repo_root):
    package = ".".join(path.relative_to(repo_root).parts[:-1])
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        if isinstance(node, ast.ImportFrom):
            source = "." * node.level + (node.module or "")
            source = importlib.util.resolve_name(source, package)
            yield node.lineno, source
            for alias in node.names:
                yield node.lineno, f"{source}.{alias.name}"


def test_every_boundary_import(repo_root):
    relay = repo_root / "hilum/relay"
    files = sorted(relay.rglob("*.py"))
    assert relay / "__init__.py" in files
    gateway = repo_root / "hilum/agents/patient/gateway.py"
    assert gateway.is_file(), "Missing hilum/agents/patient/gateway.py"
    files.append(gateway)
    violations = []
    for path in files:
        forbidden = LLM | HTTP
        if path.is_relative_to(relay / "tests"):
            forbidden = forbidden - {"httpx", "requests"}
        for line, name in imported_modules(path, repo_root):
            if matches(name, forbidden):
                violations.append(f"{path.relative_to(repo_root)}:{line} imports {name}")
    assert not violations, "\n".join(violations)


@pytest.mark.parametrize("module", ["hilum.relay", "hilum.agents.patient.gateway"])
def test_importing_relay_in_clean_interpreter(repo_root, module):
    command = (f"import sys,json; before=set(sys.modules); import {module}; "
               "print(json.dumps(sorted(set(sys.modules)-before)))")
    result = subprocess.run([sys.executable, "-B", "-c", command], cwd=repo_root,
                            text=True, capture_output=True, check=True)
    assert not [m for m in json.loads(result.stdout) if matches(m, LLM | HTTP)]


SDK_DIST = re.compile(r"(?<![a-z0-9_-])(?:openai|anthropic|google(?:[-_](?:genai|generativeai))?|"
                      r"ollama|litellm|hilum[.]llm)(?![a-z0-9_-])", re.I)


def requirement_lines(path, seen):
    path = path.resolve()
    if path in seen:
        return
    seen.add(path)
    for raw in path.read_text().splitlines():
        line = raw.partition("#")[0].strip()
        if line.startswith(("-r", "--requirement ")):
            include = line.removeprefix("--requirement ").removeprefix("-r").strip()
            yield from requirement_lines(path.parent / include, seen)
        else:
            yield line


@pytest.mark.parametrize("name", ["relay", "patient-gateway"])
def test_gateway_image_dependencies(repo_root, name):
    compose = yaml.load((repo_root / "docker-compose.v2.yml").read_text(), Loader=yaml.BaseLoader)
    build = compose["services"][name]["build"]
    context = repo_root / build["context"]
    dockerfile = context / build["dockerfile"]
    stages = {}
    dependencies = {}
    copies = {}
    stage = None
    for line in dockerfile.read_text().replace("\\\n", " ").splitlines():
        words = line.strip().split()
        if not words or words[0].startswith("#"):
            continue
        instruction = words[0].upper()
        if instruction == "FROM":
            base = next(w for w in words[1:] if not w.startswith("--")).lower()
            stage = words[-1].lower() if words[-2].upper() == "AS" else str(len(stages))
            stages[stage] = []
            dependencies[stage] = [base] if base in stages and base != stage else []
        elif instruction == "COPY":
            for word in words:
                if word.startswith("--from=") and word[7:].lower() in stages:
                    dependencies[stage].append(word[7:].lower())
            if len(words) == 3:
                copies[words[-1].rstrip("/").split("/")[-1]] = words[1]
        elif instruction == "RUN":
            stages[stage].append(line)
    targets = [build.get("target", stage)]
    checked = set()
    while targets:
        target = targets.pop()
        if target in checked:
            continue
        checked.add(target)
        targets.extend(dependencies[target])
        for command in stages[target]:
            if not re.search(r"\b(?:install|sync|wheel)\b", command):
                continue
            assert not SDK_DIST.search(command), command
            for word in shlex.split(command):
                if word.endswith(".txt") and ("requirements" in word or "-r" in command):
                    filename = word.removeprefix("-r")
                    basename = filename.split("/")[-1]
                    candidates = [context / copies.get(basename, filename.lstrip("./")),
                                  dockerfile.parent / basename]
                    requirement = next((p for p in candidates if p.is_file()), None)
                    assert requirement, f"Cannot resolve dependency file {filename}"
                    for dependency in requirement_lines(requirement, set()):
                        assert not SDK_DIST.search(dependency), dependency
            if re.search(r"(?:\s\.|\buv sync\b)(?:\s|$)", command):
                deps = tomllib.loads((repo_root / "pyproject.toml").read_text())["project"]["dependencies"]
                assert not any(SDK_DIST.search(dep) for dep in deps)


def test_role_capabilities(protocol_v1_dir):
    registry = json.loads((protocol_v1_dir / "roles.json").read_text())
    assert registry["contract_version"] == "1.1.0"
    roles = {r["role"]: r for r in registry["roles"]}
    patients = {r for r, rule in roles.items() if rule["side"] == "patient"}
    assert {"patient", "patient_proxy", "caregiver"} <= patients
    for role in patients:
        assert roles[role]["may_approve"] == []
    for role in patients | {"radiologist", "care_navigator"}:
        assert roles[role]["may_acknowledge"] is False
    for role in ("ordering_provider", "covering_provider"):
        assert roles[role]["may_acknowledge"] is True


def decode64(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def test_signed_and_tampered_vectors(protocol_v1_dir):
    data = json.loads((protocol_v1_dir / "test-vectors.json").read_text())
    assert data["contract_version"] == "1.1.0"
    vectors = data["vectors"]
    assert sum(v["valid"] is True for v in vectors) >= 5
    assert any(v["valid"] is False for v in vectors)
    for v in vectors:
        message = dict(v["signed_envelope"])
        signature = message.pop("signature")
        canonical = v["canonical_jcs_utf8"].encode()
        assert json.loads(canonical) == message == v["unsigned_envelope"]
        assert hashlib.sha256(canonical).hexdigest() == v["canonical_jcs_sha256"]
        header, empty, sig = signature["jws"].split(".")
        assert empty == ""
        assert json.loads(decode64(header)) == {"alg": "EdDSA", "kid": v["public_jwk"]["kid"]}
        signing_input = header.encode() + b"." + base64.urlsafe_b64encode(canonical).rstrip(b"=")
        key = Ed25519PublicKey.from_public_bytes(decode64(v["public_jwk"]["x"]))
        if v["valid"]:
            key.verify(decode64(sig), signing_input)
        else:
            assert v["expected_error"]["code"] == "BAD_SIGNATURE"
            with pytest.raises(InvalidSignature):
                key.verify(decode64(sig), signing_input)


def test_closed_wire_schemas_and_version(protocol_v1_dir):
    schemas = {p.name.split(".schema")[0]: json.loads(p.read_text())
               for p in protocol_v1_dir.glob("*.schema.json")}
    assert set(schemas) == {"common", "hanging-protocol.v2", "viewer-command", "thread",
                            "thread-message", "audit-event", "roles"}
    common = schemas["common"]["$defs"]
    assert common["contract_version"] == {"const": "1.1.0"}
    for name, schema in schemas.items():
        Draft202012Validator.check_schema(schema)
        if name == "common":
            roots = [d for d in common.values() if d.get("type") == "object"]
        elif name == "viewer-command":
            roots = [schema["$defs"][ref["$ref"].split("/")[-1]] for ref in schema["oneOf"]]
        else:
            roots = [schema]
        assert roots and all(d["type"] == "object" and d["additionalProperties"] is False for d in roots)
        if name in {"roles", "thread", "thread-message", "audit-event", "viewer-command"}:
            root = schema["$defs"]["request"] if name == "viewer-command" else schema
            version = root["properties"]["contract_version"]
            assert version in ({"$ref": "common.schema.json#/$defs/contract_version"}, {"const": "1.1.0"})
            assert "contract_version" in root["required"]
    assert schemas["hanging-protocol.v2"]["properties"]["version"] == {"const": 2}
