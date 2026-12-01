import importlib.util
import os
import secrets
import shutil
import subprocess
import sys

import psycopg
import pytest
import yaml

from tests.conftest import build_clone_sql, build_terminate_sql, worker_db_name


def test_parallel_database_names_and_sql():
    run = "abc123"
    template = "hilum_tpl_abc123"
    assert worker_db_name("master", run) == worker_db_name("gw0", run)
    workers = {worker_db_name(f"gw{i}", run) for i in range(12)}
    assert len(workers) == 12 and worker_db_name("gw0", "other") not in workers
    assert build_clone_sql("hilum_w10_abc123", template) == (
        "CREATE DATABASE hilum_w10_abc123 TEMPLATE hilum_tpl_abc123 OWNER hilum")
    sql, params = build_terminate_sql(template)
    assert "pg_terminate_backend(pid)" in sql and "datname = %s" in sql
    assert "pid <> pg_backend_pid()" in sql and params == (template,)


@pytest.mark.parametrize("worker,run", [("gw-1", "abc"), ("gw1", ""), ("gw0", "x"*64), ("other", "abc")])
def test_invalid_db_names(worker, run):
    with pytest.raises(ValueError):
        worker_db_name(worker, run)


def test_db_sql_restricted_to_this_run():
    for target in ("postgres", "hilum", "hilum_tpl_bad-name"):
        with pytest.raises(ValueError):
            build_terminate_sql(target)
    with pytest.raises(ValueError):
        build_clone_sql("hilum_w1_test", "hilum_tpl_other")


@pytest.mark.postgres
@pytest.mark.parametrize("iteration", range(2))
def test_real_clones_start_empty_and_use_hilum(postgres_url, iteration):
    with psycopg.connect(postgres_url) as conn:
        role, name, superuser, createdb = conn.execute(
            "SELECT current_user, current_database(), rolsuper, rolcreatedb FROM pg_roles WHERE rolname=current_user"
        ).fetchone()
        assert role == "hilum" and name.startswith("hilum_w")
        assert not superuser and not createdb
        conn.execute("CREATE TABLE clone_isolation_probe (iteration integer)")
        conn.execute("INSERT INTO clone_isolation_probe VALUES (%s)", (iteration,))
        assert conn.execute("SELECT iteration FROM clone_isolation_probe").fetchone() == (iteration,)


def load_script(repo_root, name):
    spec = importlib.util.spec_from_file_location(name, repo_root / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def policy_check(repo_root):
    checker = load_script(repo_root, "check_allowed_paths")
    policy = yaml.safe_load((repo_root / "ownership.yaml").read_text())

    def check(branch, path, *, actor=None, old="000000", new="100644", allowed=None):
        return checker.validate_changes([checker.Change(path, old, new)], policy, branch, actor, allowed)
    return check


@pytest.mark.parametrize("path,allowed", [
    ("tests/pytest/new.py", True), ("data/replay/wav/test.wav", True),
    ("hilum/sdk/change.py", False), ("scripts/siim_reseed.py", False)])
def test_worktree_ownership(policy_check, path, allowed):
    errors = policy_check("wt/w0b-e2e-replay", path)
    assert bool(errors) is not allowed


@pytest.mark.parametrize("path,allowed", [
    ("integrations/adapters/optional/example.py", True), ("integrations/adapters/app.py", False),
    ("scripts/check_allowed_paths.py", False), (".github/workflows/check.yml", False),
    ("ownership.yaml", False), ("docs/pitch/outside-issue.md", False)])
def test_external_slice(policy_check, path, allowed):
    within_issue = ["integrations/adapters/", "scripts/", ".github/", "ownership.yaml"]
    errors = policy_check("ext/demo/wp-123-adapter", path, allowed=within_issue)
    assert bool(errors) is not allowed


@pytest.mark.parametrize("old,new", [("100644", "120000"), ("120000", "000000"),
                                     ("100644", "160000"), ("160000", "000000")])
def test_symlinks_and_submodules(policy_check, old, new):
    assert policy_check("wt/w0b-e2e-replay", "tests/fixture", old=old, new=new)


@pytest.mark.parametrize("branch,path", [("wt/w0b-e2e-replay", "tests/pytest/test_case.py"),
                                         ("wt/w0b-relay", "hilum/relay/app.py")])
def test_claude_bans_in_otherwise_owned_slice(policy_check, branch, path):
    assert not policy_check(branch, path)
    assert policy_check(branch, path, actor="claude")


def test_actor_cli_uses_trusted_policy(repo_root, tmp_path):
    # Compare tree objects directly. No commits or changes to the shared worktree.
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()
    git("init", "-q")
    shutil.copyfile(repo_root / "ownership.yaml", tmp_path / "ownership.yaml")
    git("add", "ownership.yaml")
    base = git("write-tree")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_example.py").write_text("def test_example():\n    assert 1 == 1\n")
    git("add", "tests")
    head = git("write-tree")
    args = [sys.executable, "-B", str(repo_root / "scripts/check_allowed_paths.py"), "--base", base,
            "--head", head, "--branch", "wt/w0b-e2e-replay", "--trusted-ref", base]
    subprocess.run(args, cwd=tmp_path, check=True)
    denied = subprocess.run([*args, "--actor", "claude"], cwd=tmp_path, capture_output=True, text=True)
    assert denied.returncode == 1 and "tests/test_example.py" in denied.stderr


@pytest.mark.parametrize("source,rule", [
    ("def work():\n    pass\n", "stub-function"),
    ("def work():\n    raise NotImplementedError\n", "stub-function"),
    ("try:\n    run()\nexcept:\n    pass\n", "silent-except"),
    ("# WAVE0A_STUB\ndef work():\n    pass\n", None)])
def test_anti_stub(repo_root, source, rule):
    checker = load_script(repo_root, "check_anti_stub")
    errors = checker.scan_python_source(source, path="hilum/example.py")
    if rule is None:
        assert errors == []
    else:
        assert any(rule in error for error in errors)


def test_env_backfills_without_rotating_or_printing_secrets(repo_root, tmp_path):
    original = {key: secrets.token_hex(16) for key in ("POSTGRES_PASSWORD", "ORTHANC_DB_PASSWORD",
                                                        "ORTHANC_ADMIN_PASSWORD")}
    envfile = tmp_path / ".env"
    envfile.write_text("".join(f"{k}={v}\n" for k, v in original.items()))
    shutil.copyfile(repo_root / ".env.example", tmp_path / ".env.example")
    args = [sys.executable, "-B", str(repo_root / "scripts/gen_env.py"), "--root", str(tmp_path),
            "--config-dir", str(tmp_path / "empty-config")]
    # Keep host credentials completely outside the temporary test configuration.
    env = {"PATH": os.defpath, "HOME": str(tmp_path)}
    def generate():
        result = subprocess.run(args, env=env, capture_output=True, text=True, check=True)
        return result.stdout + result.stderr
    output = generate()
    updated = envfile.read_bytes()
    values = dict(line.split("=", 1) for line in updated.decode().splitlines()
                  if line and not line.startswith("#") and "=" in line)
    assert all(values[k] == v for k, v in original.items())
    assert values["HILUM_DB_PASSWORD"] and envfile.stat().st_mode & 0o077 == 0
    assert values["OPENPACS_PHI_EGRESS_ALLOW"] == "ollama,vllm,mlx"
    assert values["LLM_SERVICE_TIER"] == "priority"
    assert values["PATIENT_BIND"] == "127.0.0.1"
    output += generate()
    assert envfile.read_bytes() == updated
    assert not any(value in output for value in [*original.values(), values["HILUM_DB_PASSWORD"]])

    # Presence of claude-api.env must NEVER implicitly widen OPENPACS_PHI_EGRESS_ALLOW.
    cfg_dir = tmp_path / "cfg-with-claude"
    cfg_dir.mkdir()
    (cfg_dir / "claude-api.env").write_text("")
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    shutil.copyfile(repo_root / ".env.example", fresh / ".env.example")
    subprocess.run(
        [sys.executable, "-B", str(repo_root / "scripts/gen_env.py"), "--root", str(fresh), "--config-dir", str(cfg_dir)],
        env=env, capture_output=True, text=True, check=True,
    )
    fresh_vals = dict(line.split("=", 1) for line in (fresh / ".env").read_text().splitlines()
                      if line and not line.startswith("#") and "=" in line)
    assert fresh_vals["OPENPACS_PHI_EGRESS_ALLOW"] == "ollama,vllm,mlx"
    assert fresh_vals["LLM_SERVICE_TIER"] == "priority"


def test_seed_sample_blank_env_and_fetch_assets_fallback(repo_root, monkeypatch):
    monkeypatch.syspath_prepend(str(repo_root / "scripts"))
    seed_mod = load_script(repo_root, "seed_sample")
    assert seed_mod.get_cfg({"WINTEHR_FHIR_BASE": ""}, "WINTEHR_FHIR_BASE", "http://127.0.0.1:8888/fhir") == "http://127.0.0.1:8888/fhir"
    env = {"PATH": os.defpath, "HOME": "/tmp"}
    res = subprocess.run(
        [sys.executable, "-B", str(repo_root / "scripts/fetch_assets.py"), "--skip-whisper"],
        env=env, capture_output=True, text=True, check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "DICOM:" in res.stdout


def test_worker_template_lifecycle_offline(tmp_path, monkeypatch):
    """Exercise two worker sessions, schema ordering and both teardown paths without a server."""
    from contextlib import contextmanager
    from types import SimpleNamespace
    from urllib.parse import unquote, urlsplit

    from tests import conftest as harness

    run = "test123"
    state = tmp_path / run
    state.mkdir()
    template = "hilum_tpl_test123"
    source = tmp_path / "hilum/relay"
    (source / "migrations").mkdir(parents=True)
    (source / "schema.sql").write_text("base schema")
    (source / "migrations/002.sql").write_text("second migration")
    (source / "migrations/001.sql").write_text("first migration")
    calls = []

    class Connection:
        def __init__(self, database):
            self.database = database

        def execute(self, statement, parameters=()):
            calls.append((self.database, statement, parameters))

    @contextmanager
    def connect(**options):
        assert options["user"] == "hilum" and options["dbname"] == template
        assert options["autocommit"] is False
        yield Connection(template)
        calls.append((template, "closed", ()))

    monkeypatch.setattr(harness.psycopg, "connect", connect)
    env = {"HILUM_DB_PASSWORD": "local:/@ test"}
    admin = Connection("postgres")
    assert harness._admin_options(env)["autocommit"] is True
    workers = [SimpleNamespace(workerinput={"workerid": f"gw{i}", "hilum_state": str(state)}) for i in range(2)]
    for worker in workers:
        assert harness.postgres_template.__wrapped__(worker, admin, env, tmp_path) == template
    assert [statement for db, statement, _ in calls if db == template] == [
        "base schema", "first migration", "second migration", "closed"]
    assert calls[-1] == ("postgres", *build_terminate_sql(template))
    clones = [harness.postgres_url.__wrapped__(w, env, admin, template) for w in workers]
    for i, clone in enumerate(clones):
        url = urlsplit(next(clone))
        assert url.username == "hilum" and unquote(url.password) == env["HILUM_DB_PASSWORD"]
        assert url.path == f"/hilum_w{i}_{run}"
        assert calls[-1] == ("postgres", build_clone_sql(url.path[1:], template), ())
    for i, clone in enumerate(clones):
        clone.close()
        name = f"hilum_w{i}_{run}"
        assert calls[-2:] == [("postgres", *build_terminate_sql(name)),
                              ("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)", ())]
        assert not (state / name).exists()
