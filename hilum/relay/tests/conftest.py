import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4
from psycopg import sql

import pytest
import psycopg
from psycopg.conninfo import make_conninfo
from fastapi.testclient import TestClient


@pytest.fixture(scope="session")
def postgres():
    # A short, private socket path also fits Darwin's sockaddr_un length.
    root = Path(tempfile.mkdtemp(prefix="hpg-", dir="/private/tmp"))
    data = root / "data"
    pg_ctl = ["/opt/homebrew/bin/pg_ctl", "-D", str(data)]
    try:
        initialized = subprocess.run(
            [
                "/opt/homebrew/bin/initdb",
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
        )
        if initialized.returncode:
            raise RuntimeError(initialized.stderr)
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
        )
        if started.returncode:
            raise RuntimeError((root / "pg.log").read_text())
        admin = make_conninfo(host=str(root), port=5432, user="fixture_admin", dbname="postgres")
        with psycopg.connect(admin) as c:
            assert c.execute("SHOW listen_addresses").fetchone() == ("",)
        script = Path(__file__).resolve().parents[3] / "deploy/postgres/init-databases.sh"
        env = {
            "PATH": "/opt/homebrew/bin:/usr/bin:/bin",
            "PGHOST": str(root),
            "PGPORT": "5432",
            "POSTGRES_USER": "fixture_admin",
            "ORTHANC_DB_PASSWORD": secrets.token_hex(24),
        }
        subprocess.run([script], env=env, check=True, capture_output=True)
        with psycopg.connect(admin) as c:
            assert c.execute(
                "SELECT datname FROM pg_database WHERE datname IN ('orthanc','hilum')"
            ).fetchall() == [("orthanc",)]
        env["HILUM_DB_PASSWORD"] = secrets.token_hex(24)
        for _ in range(2):
            subprocess.run([script], env=env, check=True, capture_output=True)
        with psycopg.connect(admin) as c:
            assert c.execute(
                "SELECT rolsuper,rolcreatedb,rolcreaterole FROM pg_roles WHERE rolname='hilum'"
            ).fetchone() == (False, False, False)
        yield make_conninfo(admin, dbname="hilum", user="hilum"), make_conninfo(admin, dbname="hilum")
    finally:
        if (data / "postmaster.pid").exists():
            subprocess.run([*pg_ctl, "-m", "fast", "-w", "stop"], check=True, capture_output=True)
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
