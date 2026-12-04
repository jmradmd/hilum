"""Reproducible static and clean-interpreter import boundary checks."""
import ast
import importlib.util
import json
import subprocess
import sys
from pathlib import Path


def _matches(name, banned):
    return any(name == root or name.startswith(root + ".") for root in banned)


def _package(path, source_root):
    if source_root is not None:
        return ".".join(path.parent.relative_to(source_root).parts)
    components = []
    parent = path.parent
    while (parent / "__init__.py").is_file():
        components.append(parent.name)
        parent = parent.parent
    return ".".join(reversed(components))


def check_ast_imports(root_paths, banned_modules, *, source_root=None, excluded_parts=()):
    """Return (path, line, module) for forbidden imports, including relative imports."""
    banned = frozenset(banned_modules)
    source_root = Path(source_root).absolute() if source_root is not None else None
    violations = []
    for root in map(Path, root_paths):
        if not root.exists():
            raise FileNotFoundError(root)
        paths = sorted(root.rglob("*.py")) if root.is_dir() else [root]
        for path in paths:
            if set(excluded_parts).intersection(path.parts):
                continue
            package = _package(path.absolute(), source_root)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    prefix = importlib.util.resolve_name("." * node.level + (node.module or ""), package)
                    names = [prefix, *(f"{prefix}.{alias.name}" for alias in node.names)]
                else:
                    continue
                violations.extend((path, node.lineno, name) for name in names if _matches(name, banned))
    return violations


def check_clean_subprocess_imports(module_names, banned_modules, *, python_paths=(), cwd=None, timeout=30):
    """Return forbidden modules loaded during the requested imports.

    Isolate Python from caller PYTHONPATH and user-site configuration. Import
    errors and timeouts propagate so a broken boundary check cannot pass.
    """
    script = """
import importlib, json, sys
modules, paths = json.loads(sys.argv[1])
sys.path[:0] = paths
before = set(sys.modules)
for name in modules:
    importlib.import_module(name)
print(json.dumps(sorted(set(sys.modules) - before)))
"""
    args = json.dumps([list(module_names), [str(Path(path).absolute()) for path in python_paths]])
    result = subprocess.run([sys.executable, "-I", "-B", "-c", script, args], cwd=cwd,
                            capture_output=True, text=True, timeout=timeout, check=True)
    banned = frozenset(banned_modules)
    return [name for name in json.loads(result.stdout.splitlines()[-1]) if _matches(name, banned)]
