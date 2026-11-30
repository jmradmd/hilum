import ast
from pathlib import Path


def test_production_imports():
    root = Path(__file__).resolve().parents[1]
    banned = {
        "openai",
        "anthropic",
        "google",
        "genai",
        "ollama",
        "httpx",
        "aiohttp",
        "requests",
        "urllib.request",
        "hilum.llm",
    }
    for path in root.rglob("*.py"):
        if "tests" in path.relative_to(root).parts:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                prefix = node.module or ""
                names = [prefix, *(f"{prefix}.{alias.name}" for alias in node.names)]
                if node.level >= 2:
                    names.extend(f"hilum.{alias.name}" for alias in node.names)
                    names.append("hilum." + prefix)
            else:
                continue
            assert not any(name == mod or name.startswith(mod + ".") for name in names for mod in banned), (
                path
            )


def test_clean_interpreter_imports():
    import subprocess
    import sys

    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            """
import importlib
import pkgutil
import sys
from hilum import relay

for module in pkgutil.iter_modules(relay.__path__, relay.__name__ + '.'):
    if not module.ispkg:
        importlib.import_module(module.name)
banned = {'openai', 'anthropic', 'google', 'genai', 'ollama', 'httpx', 'aiohttp',
          'requests', 'urllib.request', 'hilum.llm'}
assert not banned.intersection(sys.modules), sorted(banned.intersection(sys.modules))
""",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
