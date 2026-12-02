#!/usr/bin/env python3
"""Scan implementation paths for unfinished code and check installed HTTP contracts."""
import argparse
import ast
import importlib
import importlib.util
import io
import json
import re
import sys
import tokenize
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROUTES = {
    "relay": {
        "/.well-known/agent-card.json": ("GET",),
        "/ext/openpacs/v1/threads/{thread_id}/acknowledgment-identity/{ack_id}": ("GET",),
        "/healthz": ("GET",),
        "/readyz": ("GET",),
        "/v1/a2a": ("POST",),
        "/v1/audit/export": ("GET",),
        "/v1/audit/verify": ("GET",),
        "/v1/consents/{party_id}": ("GET", "PUT"),
        "/v1/consents/{party_id}/revoke": ("POST",),
        "/v1/demo/chaos": ("GET", "POST"),
        "/v1/demo/mode": ("GET",),
        "/v1/demo/near-misses": ("GET", "POST"),
        "/v1/demo/time-warp": ("POST",),
        "/v1/demo/time-warp/{thread_id}": ("GET",),
        "/v1/dev/login": ("POST",),
        "/v1/directory/agents": ("GET", "POST"),
        "/v1/enrollments": ("POST",),
        "/v1/enrollments/session": ("POST",),
        "/v1/human/actions": ("POST",),
        "/v1/jwks": ("GET",),
        "/v1/test/advance-clock": ("POST",),
        "/v1/threads": ("GET", "POST"),
        "/v1/threads/{id}": ("GET",),
        "/v1/threads/{id}/messages": ("GET", "POST"),
    },
    "radiologist": {
        "/healthz": ("GET",),
        "/r/v1/chart-qa": ("POST",),
        "/r/v1/demo/llm-chaos": ("POST",),
        "/r/v1/demo/scenario-variant": ("POST",),
        "/r/v1/findings/draft": ("POST",),
        "/r/v1/hanging/interpret": ("POST",),
        "/r/v1/models": ("GET",),
        "/r/v1/models/select": ("POST",),
        "/r/v1/pacs-agent/turn": ("POST",),
        "/r/v1/reports/{study_uid}/export": ("POST",),
        "/r/v1/threads/{id}/traces": ("GET",),
        "/r/v1/threads/{thread_id}/communication-summary": ("POST",),
        "/r/v1/threads/{thread_id}/forgotten-doc-check": ("POST",),
        "/r/v1/threads/{thread_id}/proactive-check": ("POST",),
        "/r/v1/workspace/skills": ("GET", "POST"),
    },
    "provider": {
        "/healthz": ("GET",),
        "/pr/v1/a2a/chart-qa": ("POST",),
        "/pr/v1/demo/scenario-variant": ("POST",),
        "/pr/v1/inbox": ("GET",),
        "/pr/v1/threads/{id}/ask": ("POST",),
        "/pr/v1/threads/{id}/consult-radiology": ("POST",),
        "/pr/v1/threads/{id}/context": ("GET",),
        "/pr/v1/threads/{id}/draft-orders": ("POST",),
        "/pr/v1/threads/{id}/incidental-review": ("POST",),
        "/pr/v1/threads/{id}/orders/activate": ("POST",),
        "/pr/v1/threads/{id}/referrer-response": ("POST",),
        "/pr/v1/threads/{id}/request-scheduling": ("POST",),
        "/pr/v1/threads/{id}/traces": ("GET",),
    },
    "patient": {
        "/healthz": ("GET",),
        "/p/v1/demo/active-checkin": ("POST",),
        "/p/v1/link/{token}": ("GET",),
        "/p/v1/link/{token}/answer": ("POST",),
        "/p/v1/link/{token}/companion": ("POST",),
        "/p/v1/link/{token}/verify-dob": ("POST",),
    },
    "navigator": {
        "/healthz": ("GET",),
        "/n/v1/threads/{tid}/schedule-readiness": ("POST",),
        "/n/v1/threads/{tid}/tech-location-check": ("POST",),
        "/n/v1/threads/{tid}/traces": ("GET",),
        "/n/v1/threads/{tid}/unreachable-step": ("POST",),
        "/nav/v1/arsenal/roles": ("GET",),
        "/nav/v1/arsenal/spawn-sandbox": ("POST",),
        "/nav/v1/queue": ("GET",),
        "/nav/v1/threads/{id}/advocate": ("POST",),
        "/nav/v1/threads/{id}/handoff-accept": ("POST",),
        "/nav/v1/threads/{id}/status": ("POST",),
    },
}
HTTP_VERBS = {"get", "post", "put", "delete", "patch"}
JS_SUFFIXES = {".ts", ".tsx", ".js", ".mjs"}
IGNORED = {"tests", "node_modules", ".git", ".venv", "__pycache__", "dist", ".cache"}
TEST_IGNORED = IGNORED - {"tests"}


def is_test_path(path):
    return "tests" in Path(path).parts


def excluded(path, include_tests=False):
    parts = Path(path).parts
    blocked = TEST_IGNORED if include_tests else IGNORED
    return (bool(blocked.intersection(parts)) or ("data", "replay") in zip(parts, parts[1:])
            or str(path).endswith((".pyi", ".d.ts")))


def noop(node):
    return isinstance(node, ast.Pass) or (isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant) and node.value.value is Ellipsis)


def scan_python_source(source, path="<source>", check_skips=False):
    """Return file:line:rule diagnostics without importing the source."""
    test_file = is_test_path(path)
    if test_file and not check_skips:
        return []
    if excluded(path, include_tests=check_skips):
        return []
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        return [f"{path}:{exc.lineno}: syntax-error: {exc.msg}"]
    comments = {t.start[0]: t.string for t in tokenize.generate_tokens(io.StringIO(source).readline)
                if t.type == tokenize.COMMENT}
    stub_lines = {n for n, s in comments.items() if re.match(r"#\s*WAVE0A_STUB\b", s)}
    first_code = min((n.lineno for n in tree.body), default=1)
    if any(n < first_code and source.splitlines()[n-1].startswith("#") for n in stub_lines):
        return []

    imports = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if isinstance(node, ast.ImportFrom):
                    imports[alias.asname or alias.name] = f"{node.module}.{alias.name}"
                elif alias.asname:
                    imports[alias.asname] = alias.name

    def name(node):
        if isinstance(node, ast.Name):
            return imports.get(node.id, node.id)
        if isinstance(node, (ast.Call, ast.Subscript)):
            return name(node.func if isinstance(node, ast.Call) else node.value)
        if isinstance(node, ast.Attribute):
            return f"{name(node.value)}.{node.attr}"
        return ""

    def placeholder(node):
        return noop(node) or (isinstance(node, ast.Raise) and
                              name(node.exc).split(".")[-1] == "NotImplementedError")

    errors = []
    lines = source.splitlines()

    def visit(node, protocol=False):
        line = getattr(node, "lineno", 0)
        if line in stub_lines:
            return
        rule = None
        if test_file:
            if check_skips and isinstance(node, (ast.Name, ast.Attribute)):
                if name(node) in ("pytest.mark.skip", "pytest.mark.xfail"):
                    rule = "pytest-skip"
        else:
            if isinstance(node, ast.ClassDef):
                protocol = any(name(b).split(".")[-1] == "Protocol" for b in node.bases)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if line - 1 in stub_lines and lines[line-2].lstrip().startswith("#"):
                    return
                body = node.body[1:] if ast.get_docstring(node, clean=False) is not None else node.body
                abstract = any(name(d).split(".")[-1] == "abstractmethod" for d in node.decorator_list)
                if (not abstract and not protocol and all(placeholder(stmt) for stmt in body)
                        and not any(s.lineno in stub_lines for s in body)):
                    rule = "stub-function"
                protocol = False
            elif isinstance(node, ast.ExceptHandler) and all(noop(stmt) for stmt in node.body):
                marked = any("DETERMINISTIC_FALLBACK" in comments.get(n, "")
                             for n in [line, *(s.lineno for s in node.body)])
                if not marked and not any(s.lineno in stub_lines for s in node.body):
                    rule = "silent-except"
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    target = (f"{node.module}.{alias.name}" if isinstance(node, ast.ImportFrom)
                              else alias.name)
                    if (target == "unittest.mock" or target.startswith("unittest.mock.")
                            or target in ("pytest.monkeypatch", "_pytest.monkeypatch", "pytest.MonkeyPatch")
                            or target.startswith(("pytest.monkeypatch.", "_pytest.monkeypatch."))
                            or target.split(".")[-1] in ("MagicMock", "AsyncMock")):
                        rule = "mock-import"
            elif check_skips and isinstance(node, (ast.Name, ast.Attribute)):
                if name(node) in ("pytest.mark.skip", "pytest.mark.xfail"):
                    rule = "pytest-skip"
        if rule:
            errors.append(f"{path}:{line}: {rule}")
        for child in ast.iter_child_nodes(node):
            visit(child, protocol)

    visit(tree)
    return errors


# Mask comments and strings while preserving offsets for multi-line JS diagnostics.
JS_TOKEN = re.compile(r"""//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`""")
JS_FAILURE = re.compile(r"\bcatch\s*(?:\([^)]*\)\s*)?\{\s*\}|\bthrow\s+new\s+Error\s*\(\s*~\s*\)")


def scan_js_source(source, path="<source>"):
    if excluded(path):
        return []
    stub_lines = set()
    fallback_lines = set()
    literals = {}
    def mask(match):
        value = match.group()
        line = source.count("\n", 0, match.start()) + 1
        if value.startswith("/"):
            if re.match(r"/[/*]\s*#?\s*WAVE0A_STUB\b", value):
                stub_lines.add(line)
            if "DETERMINISTIC_FALLBACK" in value:
                fallback_lines.add(line)
            return re.sub(r"[^\n]", " ", value)
        literals[match.start()] = value[1:-1]
        return "~" + re.sub(r"[^\n]", " ", value[1:])

    masked = JS_TOKEN.sub(mask, source)
    if stub_lines and min(stub_lines) < 1 + masked.count("\n", 0, len(masked)-len(masked.lstrip())):
        return []
    # A marker on a function declaration covers its balanced body.
    depth = 0
    marked_depth = None
    original_lines = source.splitlines()
    for line, code in enumerate(masked.splitlines(), 1):
        previous_marker = (line > 1 and line - 1 in stub_lines and
                           original_lines[line - 2].lstrip().startswith(("//", "/*")))
        if (line in stub_lines or previous_marker) and re.search(r"(?:\)|=>)\s*\{", code):
            marked_depth = depth
        if marked_depth is not None:
            stub_lines.add(line)
        depth += code.count("{") - code.count("}")
        if marked_depth is not None and depth <= marked_depth:
            marked_depth = None
    errors = []
    for match in JS_FAILURE.finditer(masked):
        line = source.count("\n", 0, match.start()) + 1
        end = source.count("\n", 0, match.end()) + 1
        span = range(line, end + 1)
        if stub_lines.intersection(span):
            continue
        if match.group().startswith("catch"):
            if fallback_lines.intersection(span):
                continue
            rule = "silent-catch"
        else:
            literal = literals[masked.index("~", match.start(), match.end())]
            if literal.lower() != "not implemented":
                continue
            rule = "not-implemented"
        errors.append(f"{path}:{line}: {rule}")
    return errors


def check_openapi_routes(service, paths):
    """Compare a service's OpenAPI paths and HTTP methods to its contract, ignoring parameter names."""
    def normalize(path):
        return re.sub(r"\{[^{}\/]+\}", "{}", path)

    errors = []
    if isinstance(paths, dict):
        actual = {
            normalize(p): {k.upper() for k in ops if isinstance(k, str) and k.lower() in HTTP_VERBS}
            if isinstance(ops, dict) else None
            for p, ops in paths.items()
        }
    else:
        actual = {normalize(p): None for p in paths}

    for expected_path, expected_verbs in ROUTES[service].items():
        norm = normalize(expected_path)
        if norm not in actual:
            errors.append(f"{service}: missing OpenAPI route {expected_path}")
            continue
        verbs = actual[norm]
        if verbs is not None:
            for verb in expected_verbs:
                if verb not in verbs:
                    errors.append(f"{service}: route {expected_path} missing HTTP {verb} (got {sorted(verbs)})")
    return errors


def scan_openapi():
    errors, checked = [], []
    sys.path.insert(0, str(ROOT))
    try:
        for service in ROUTES:
            module = ("hilum.relay" if service == "relay" else f"hilum.agents.{service}") + ".app"
            try:
                if importlib.util.find_spec(module) is None:
                    continue
                app = importlib.import_module(module).app
                errors.extend(check_openapi_routes(service, app.openapi()["paths"]))
                checked.append(service)
            except Exception as exc:
                errors.append(f"{module}: OpenAPI generation failed ({type(exc).__name__}: {exc})")
    finally:
        sys.path.pop(0)
    return errors, checked


def source_files(path, check_skips=False):
    if path.is_symlink() or excluded(path, include_tests=check_skips):
        return
    if path.is_dir():
        for child in sorted(path.iterdir()):
            yield from source_files(child, check_skips=check_skips)
    elif path.is_file():
        if is_test_path(path):
            if check_skips and path.suffix == ".py":
                yield path
        elif path.suffix in JS_SUFFIXES | {".py"}:
            yield path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--branch")
    scope.add_argument("--paths", nargs="+")
    parser.add_argument("--wave", choices=("1", "2"))
    parser.add_argument("--check-openapi", action="store_true")
    parser.add_argument("--check-skips", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    exclusions = []
    if args.branch:
        lanes = yaml.safe_load((ROOT / "ownership.yaml").read_text())["worktrees"]
        if args.branch not in lanes:
            parser.error("unknown worktree")
        lane = lanes[args.branch]
        wave = re.match(r"wt/w([12])-", args.branch)
        if args.wave and (not wave or wave[1] != args.wave):
            parser.error("--wave does not match branch")
        paths = [ROOT / p for p in lane["owned_paths"]]
        exclusions = [ROOT / p for p in lane.get("excluded_paths", [])]
    else:
        tokens = [tok.strip() for raw in args.paths for tok in raw.split(",")]
        paths = [Path(s) for s in tokens if s]
        if not paths or any(not s for s in tokens) or any(not p.exists() for p in paths):
            parser.error("expected existing paths")
    files = sorted({p for root in paths for p in source_files(root, check_skips=args.check_skips)
                    if not any(p == x or x in p.parents for x in exclusions)})
    errors = []
    for path in files:
        source = path.read_text(encoding="utf-8")
        if path.suffix == ".py":
            errors.extend(scan_python_source(source, path, args.check_skips))
        else:
            errors.extend(scan_js_source(source, path))
    apps = []
    if args.check_openapi:
        route_errors, apps = scan_openapi()
        errors.extend(route_errors)
    if args.json:
        print(json.dumps({"scanned": len(files), "openapi_checked": apps, "violations": errors}))
    else:
        for error in errors:
            print(error)
        print(f"{len(files)} files, {len(apps)} OpenAPI apps, {len(errors)} violations")
    return bool(errors)


if __name__ == "__main__":
    sys.exit(main())
