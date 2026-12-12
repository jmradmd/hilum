import os
import pwd
import re
import secrets
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo


def _pg_version_key(path: Path) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", str(path)))


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _find_pg_bins(
    env: Mapping[str, str] | None = None,
    candidate_dirs: Sequence[Path] | None = None,
) -> tuple[Path, Path, Path]:
    """Locate (pg_bin_dir, initdb, pg_ctl) portably across macOS and Linux."""
    effective_env = os.environ if env is None else env
    override = (effective_env.get("PG_BIN_DIR") or "").strip()
    if override:
        override_dir = Path(override)
        initdb = override_dir / "initdb"
        pg_ctl = override_dir / "pg_ctl"
        if _is_executable(initdb) and _is_executable(pg_ctl):
            return override_dir, initdb, pg_ctl
        raise RuntimeError(
            f"PG_BIN_DIR={override!r} does not contain executable initdb and pg_ctl"
        )

    search_path = effective_env.get("PATH")
    dirs: list[Path] = []
    if candidate_dirs is not None:
        dirs.extend(candidate_dirs)
    else:
        for tool in ("initdb", "pg_ctl"):
            found = shutil.which(tool, path=search_path)
            if found:
                dirs.append(Path(found).parent)
        dirs.extend([Path("/opt/homebrew/bin"), Path("/usr/local/bin")])
        for base, pattern in (
            (Path("/opt/homebrew/opt"), "postgresql*/bin"),
            (Path("/usr/local/opt"), "postgresql*/bin"),
            (Path("/usr/lib/postgresql"), "*/bin"),
        ):
            if base.is_dir():
                matches = sorted(base.glob(pattern), key=_pg_version_key, reverse=True)
                dirs.extend(matches)

    seen: set[Path] = set()
    for directory in dirs:
        if directory in seen:
            continue
        seen.add(directory)
        initdb = directory / "initdb"
        pg_ctl = directory / "pg_ctl"
        if _is_executable(initdb) and _is_executable(pg_ctl):
            return directory, initdb, pg_ctl

    if candidate_dirs is None:
        initdb_path = shutil.which("initdb", path=search_path)
        pg_ctl_path = shutil.which("pg_ctl", path=search_path)
        if initdb_path and pg_ctl_path:
            initdb_bin = Path(initdb_path)
            pg_ctl_bin = Path(pg_ctl_path)
            return initdb_bin.parent, initdb_bin, pg_ctl_bin

    raise RuntimeError(
        "PostgreSQL binaries (initdb, pg_ctl) not found; install PostgreSQL "
        "or set PG_BIN_DIR to the directory containing initdb and pg_ctl"
    )


def _pg_temp_base() -> str:
    # A short, private socket path also fits Darwin and Linux sockaddr_un limits.
    if Path("/private/tmp").is_dir():
        return "/private/tmp"
    if Path("/tmp").is_dir():
        return "/tmp"
    return tempfile.gettempdir()


def _pg_run_identity(root: Path) -> tuple[int | None, int | None]:
    if getattr(os, "geteuid", lambda: 1)() != 0:
        return None, None
    for username in ("postgres", "nobody"):
        try:
            entry = pwd.getpwnam(username)
            os.chown(root, entry.pw_uid, entry.pw_gid)
            os.chmod(root, 0o700)
            return entry.pw_uid, entry.pw_gid
        except KeyError:
            continue
    raise RuntimeError(
        "Cannot run PostgreSQL initdb as root without a non-root 'postgres' or 'nobody' user"
    )


def _build_pg_env(pg_bin_dir: Path, pg_ctl: Path, root: Path, orthanc_password: str) -> dict[str, str]:
    path_parts: list[str] = []
    psql = shutil.which("psql")
    for entry in (
        str(pg_bin_dir),
        str(pg_ctl.parent),
        str(Path(psql).parent) if psql else None,
        "/usr/bin",
        "/bin",
    ):
        if entry and entry not in path_parts:
            path_parts.append(entry)
    return {
        "PATH": os.pathsep.join(path_parts),
        "PGHOST": str(root),
        "PGPORT": "5432",
        "POSTGRES_USER": "fixture_admin",
        "ORTHANC_DB_PASSWORD": orthanc_password,
    }


@pytest.fixture(scope="session")
def postgres():
    pg_bin_dir, initdb_bin, pg_ctl_bin = _find_pg_bins()
    root = Path(tempfile.mkdtemp(prefix="hpg-", dir=_pg_temp_base()))
    data = root / "data"
    pg_ctl = [str(pg_ctl_bin), "-D", str(data)]
    run_user, run_group = _pg_run_identity(root)
    try:
        initialized = subprocess.run(
            [
                str(initdb_bin),
                "-D",
                str(data),
                "-U",
                "fixture_admin",
                "--encoding=UTF8",
                "--no-locale",
                "-A",
                "trust",
            ],
            capture_output=True,
            text=True,
            user=run_user,
            group=run_group,
        )
        if initialized.returncode:
            raise RuntimeError(initialized.stderr or initialized.stdout)
        started = subprocess.run(
            [
                *pg_ctl,
                "-l",
                str(root / "pg.log"),
                "-o",
                f"-k {root} -h '' -p 5432 -c unix_socket_permissions=0700",
                "-w",
                "start",
            ],
            capture_output=True,
            user=run_user,
            group=run_group,
        )
        if started.returncode:
            pg_log = root / "pg.log"
            detail = pg_log.read_text() if pg_log.exists() else started.stderr.decode(errors="replace")
            raise RuntimeError(detail)
        admin = make_conninfo(host=str(root), port=5432, user="fixture_admin", dbname="postgres")
        with psycopg.connect(admin) as c:
            assert c.execute("SHOW listen_addresses").fetchone() == ("",)
        script = Path(__file__).resolve().parents[3] / "deploy/postgres/init-databases.sh"
        env = _build_pg_env(pg_bin_dir, pg_ctl_bin, root, secrets.token_hex(24))
        subprocess.run([str(script)], env=env, check=True, capture_output=True, user=run_user, group=run_group)
        with psycopg.connect(admin) as c:
            assert c.execute(
                "SELECT datname FROM pg_database WHERE datname IN ('orthanc','hilum')"
            ).fetchall() == [("orthanc",)]
        env["HILUM_DB_PASSWORD"] = secrets.token_hex(24)
        for _ in range(2):
            subprocess.run([str(script)], env=env, check=True, capture_output=True, user=run_user, group=run_group)
        with psycopg.connect(admin) as c:
            assert c.execute(
                "SELECT rolsuper,rolcreatedb,rolcreaterole FROM pg_roles WHERE rolname='hilum'"
            ).fetchone() == (False, False, False)
        yield make_conninfo(admin, dbname="hilum", user="hilum"), make_conninfo(admin, dbname="hilum")
    finally:
        if (data / "postmaster.pid").exists():
            subprocess.run(
                [*pg_ctl, "-m", "fast", "-w", "stop"],
                check=True,
                capture_output=True,
                user=run_user,
                group=run_group,
            )
        shutil.rmtree(root)


@pytest.fixture
def database(postgres):
    schema = "case_" + uuid4().hex
    with psycopg.connect(postgres[1]) as c:
        c.execute(sql.SQL("CREATE SCHEMA {} AUTHORIZATION hilum").format(sql.Identifier(schema)))
    try:
        yield tuple(make_conninfo(dsn, options=f"-c search_path={schema}") for dsn in postgres)
    finally:
        with psycopg.connect(postgres[1]) as c:
            c.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def client(database, monkeypatch):
    monkeypatch.setenv("APP_PROFILE", "test")
    monkeypatch.setenv("HILUM_DB_URL", database[0])
    monkeypatch.delenv("RELAY_SIGNING_SEED_HEX", raising=False)
    from hilum.relay.app import app

    with TestClient(app) as client:
        yield client
