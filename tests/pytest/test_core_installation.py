"""Offline packaging, container coverage, and portable Postgres fixture checks for hilum-core."""

import importlib.util
import os
import shutil
import site
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CORE_PKG = ROOT / "packages" / "hilum-core"
CORE_SRC = CORE_PKG / "src"


def _install_hilum_core_offline(target: Path) -> None:
    """Build and install hilum-core into target strictly offline using a real PEP 517 installer."""
    target.mkdir(parents=True, exist_ok=True)
    # Build from an isolated copy so setuptools never leaves build/ or *.egg-info/ inside the repo.
    build_src = target.parent / "hilum-core-src"
    shutil.copytree(
        CORE_PKG,
        build_src,
        ignore=shutil.ignore_patterns("build", "*.egg-info", "__pycache__", ".pytest_cache"),
    )
    if importlib.util.find_spec("pip") and importlib.util.find_spec("setuptools"):
        cmd = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-index",
            "--no-deps",
            "--no-build-isolation",
            "--disable-pip-version-check",
            "--target",
            str(target),
            str(build_src),
        ]
    elif (uv_bin := shutil.which("uv")):
        cmd = [
            uv_bin,
            "pip",
            "install",
            "--offline",
            "--no-deps",
            "--python",
            sys.executable,
            "--target",
            str(target),
            str(build_src),
        ]
    else:
        raise AssertionError("Offline wheel installer (pip+setuptools or uv) is required for packaging verification")
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def _site_packages_paths() -> list[str]:
    paths: list[str] = []
    for entry in (*site.getsitepackages(), site.getusersitepackages()):
        if entry and Path(entry).is_dir() and entry not in paths:
            paths.append(entry)
    return paths


def test_hilum_core_pyproject_and_package_data_complete():
    core_meta = tomllib.loads((CORE_PKG / "pyproject.toml").read_text(encoding="utf-8"))
    root_meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    project = core_meta["project"]
    assert project["name"] == "hilum-core"
    assert project["version"] == "1.2.0"
    assert project["requires-python"] == ">=3.12"
    assert set(project["dependencies"]) == {
        "cryptography>=43.0",
        "jsonschema>=4.23",
        "pyyaml>=6.0.2",
        "referencing>=0.35",
    }
    assert "referencing>=0.35" in root_meta["project"]["dependencies"]

    src_pkg = CORE_SRC / "hilum_core"
    patterns = core_meta["tool"]["setuptools"]["package-data"]["hilum_core"]
    matched = {p.resolve() for pattern in patterns for p in src_pkg.glob(pattern) if p.is_file()}
    non_python = {
        p.resolve()
        for p in src_pkg.rglob("*")
        if p.is_file() and p.suffix != ".py" and "__pycache__" not in p.parts
    }
    assert non_python, "Expected packaged data assets under packages/hilum-core/src/hilum_core"
    assert non_python <= matched, f"Unpackaged data files: {sorted(non_python - matched)}"


def test_hilum_core_installs_and_imports_without_src_pythonpath(tmp_path):
    target = tmp_path / "site"
    _install_hilum_core_offline(target)

    clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    extra_paths = [str(target), str(ROOT), *_site_packages_paths()]

    verify_imports = """
import json
import sys
from importlib.resources import files
from pathlib import Path

target = Path(sys.argv[1]).resolve()
core_src = Path(sys.argv[2]).resolve()
for entry in reversed(sys.argv[3:]):
    sys.path.insert(0, entry)

assert all(Path(p).resolve() != core_src for p in sys.path if p), sys.path

import hilum_core
from hilum_core.grounding import verify_v1_v9
from hilum_core.jcs import canonicalize, subject_hash
from hilum.agents.tumor_board import CoordinatorHarness, RadiologistHarness, SubmitterHarness
from hilum.sdk.py.outbox import OpaqueOutbox

installed_file = Path(hilum_core.__file__).resolve()
assert installed_file.is_relative_to(target), f"Expected install under {target}, got {installed_file}"
assert not installed_file.is_relative_to(core_src), f"Leaked source path: {installed_file}"

res = files("hilum_core")
vectors = json.loads(res.joinpath("vectors/jcs_vectors.json").read_text(encoding="utf-8"))
assert vectors["positive"]
assert res.joinpath("schemas/v1_2/roles.json").is_file()
assert res.joinpath("roles/tumor_board/index.yaml").is_file()

for cls in (CoordinatorHarness, RadiologistHarness, SubmitterHarness):
    harness = cls()
    assert harness.registry.role_id == cls.role_id
assert callable(verify_v1_v9)
assert callable(canonicalize) and callable(subject_hash)
assert OpaqueOutbox is not None
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", verify_imports, str(target), str(CORE_SRC), *extra_paths],
        env=clean_env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    verify_lazy = """
import sys
for entry in reversed(sys.argv[1:]):
    sys.path.insert(0, entry)
import hilum.llm
import hilum.agents.runner
loaded = [name for name in sys.modules if name == "hilum_core" or name.startswith("hilum_core.")]
assert loaded == [], f"hilum_core must remain lazily imported, loaded={loaded}"
"""
    lazy_proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", verify_lazy, *extra_paths],
        env=clean_env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert lazy_proc.returncode == 0, lazy_proc.stdout + lazy_proc.stderr


def test_agent_dockerfiles_install_hilum_core_and_preserve_boundaries():
    for agent in ("provider", "radiologist", "navigator"):
        dockerfile = (ROOT / "hilum" / "agents" / agent / "Dockerfile").read_text(encoding="utf-8")
        assert "referencing>=0.35" in dockerfile, f"{agent} Dockerfile missing referencing>=0.35"
        assert "COPY packages/hilum-core /tmp/hilum-core" in dockerfile, f"{agent} Dockerfile missing hilum-core copy"
        assert (
            "pip install --no-cache-dir --no-deps /tmp/hilum-core && rm -rf /tmp/hilum-core" in dockerfile
        ), f"{agent} Dockerfile missing hilum-core install"
        assert "COPY hilum/agents/tumor_board" in dockerfile, f"{agent} Dockerfile missing tumor_board copy"

    for isolated in (ROOT / "hilum/relay/Dockerfile", ROOT / "hilum/agents/patient/Dockerfile"):
        content = isolated.read_text(encoding="utf-8")
        assert "hilum-core" not in content and "hilum_core" not in content, (
            f"{isolated.relative_to(ROOT)} must not install hilum-core"
        )


def test_ci_and_makefile_cover_hilum_core_and_postgres():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    steps = ci["jobs"]["verify"]["steps"]
    runs = "\n".join(step.get("run", "") for step in steps if isinstance(step, dict))
    assert "./packages/hilum-core" in runs
    assert "scripts/check_anti_stub.py --paths hilum openpacs apps integrations scripts config tests packages" in runs
    assert "postgresql" in runs and "initdb" in runs

    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "scripts/check_anti_stub.py --paths hilum openpacs apps integrations scripts config tests packages" in makefile


def test_portable_postgres_discovery(tmp_path):
    from hilum.relay.tests.conftest import _build_pg_env, _find_pg_bins, _pg_version_key

    def make_pg_dir(rel: str) -> Path:
        bin_dir = tmp_path / rel
        bin_dir.mkdir(parents=True)
        for name in ("initdb", "pg_ctl", "psql"):
            exe = bin_dir / name
            exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            exe.chmod(stat.S_IRWXU)
        return bin_dir

    v9 = make_pg_dir("usr/lib/postgresql/9/bin")
    v15 = make_pg_dir("usr/lib/postgresql/15/bin")
    v17 = make_pg_dir("usr/lib/postgresql/17/bin")
    override = make_pg_dir("custom/pg/bin")

    ordered = sorted([v9, v15, v17], key=_pg_version_key, reverse=True)
    assert ordered == [v17, v15, v9]

    chosen_dir, initdb, pg_ctl = _find_pg_bins(env={}, candidate_dirs=ordered)
    assert chosen_dir == v17
    assert initdb == v17 / "initdb"
    assert pg_ctl == v17 / "pg_ctl"

    ov_dir, ov_initdb, ov_pg_ctl = _find_pg_bins(env={"PG_BIN_DIR": str(override)}, candidate_dirs=[])
    assert (ov_dir, ov_initdb, ov_pg_ctl) == (override, override / "initdb", override / "pg_ctl")

    with pytest.raises(RuntimeError, match="PG_BIN_DIR"):
        _find_pg_bins(env={"PG_BIN_DIR": str(tmp_path / "missing")}, candidate_dirs=ordered)

    with pytest.raises(RuntimeError, match="PostgreSQL binaries"):
        _find_pg_bins(env={}, candidate_dirs=[tmp_path / "nope"])

    pg_env = _build_pg_env(v17, v17 / "pg_ctl", tmp_path, "secret-token")
    path_entries = pg_env["PATH"].split(os.pathsep)
    assert path_entries[0] == str(v17)
    assert "/usr/bin" in path_entries and "/bin" in path_entries
