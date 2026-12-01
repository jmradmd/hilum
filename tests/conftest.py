"""Offline contracts and run-isolated staging fixtures for Hilum."""
import fcntl
import json
import os
import re
import socket
import tempfile
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx
import psycopg
import pytest
import yaml
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parents[1]


def pytest_configure(config):
    for marker in ("live: requires running staging services",
                   "postgres: requires running PostgreSQL", "slow: long-running check"):
        config.addinivalue_line("markers", marker)


def settings(root):
    values = {}
    path = root / ".env"
    if path.is_file():
        for line in path.read_text().splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key):
                values[key] = value.strip().strip("\"'")
    return {**values, **os.environ}


@pytest.fixture(scope="session")
def repo_root():
    return ROOT


@pytest.fixture(scope="session")
def core_library(repo_root):
    return yaml.safe_load((repo_root / "config/question-library/core.v1.yaml").read_text())


@pytest.fixture(scope="session")
def institution(repo_root):
    return yaml.safe_load((repo_root / "config/institution.yaml").read_text())


@pytest.fixture(scope="session")
def hero(repo_root):
    return yaml.safe_load((repo_root / "config/scenarios/hero.dvt-pe.yaml").read_text())


@pytest.fixture(scope="session")
def protocol_v1_dir(repo_root):
    return repo_root / "hilum/protocol/v1"


@pytest.fixture(scope="session")
def schema_validator(protocol_v1_dir):
    schemas = {path.name: json.loads(path.read_text()) for path in protocol_v1_dir.glob("*.schema.json")}
    registry = Registry().with_resources((s["$id"], Resource.from_contents(s)) for s in schemas.values())
    return lambda name: Draft202012Validator(schemas[name], registry=registry,
                                               format_checker=Draft202012Validator.FORMAT_CHECKER)


@pytest.fixture(scope="session")
def test_env(repo_root):
    return settings(repo_root)


@pytest.fixture(scope="session")
def service_urls(test_env):
    endpoints = {
        "relay": ("RELAY_URL", 8100), "radiologist": ("RAD_AGENT_URL", 8110),
        "provider": ("PROV_AGENT_URL", 8120), "bridge": ("BRIDGE_URL", 8130),
        "patient": ("PATIENT_GATEWAY_URL", 8140), "asr": ("ASR_URL", 8150),
        "navigator": ("NAVIGATOR_URL", 8160), "adapters": ("ADAPTERS_URL", 8170),
        "orthanc": ("ORTHANC_URL", 8042), "fhir": ("WINTEHR_FHIR_BASE", 8888),
        "viewer": ("VIEWER_URL", 3000), "clinician": ("CLINICIAN_URL", 3100),
        "patient_app": ("PATIENT_URL", 3200),
    }
    urls = {}
    for name, (variable, port) in endpoints.items():
        suffix = "/fhir" if name == "fhir" else ""
        urls[name] = (test_env.get(variable) or f"http://127.0.0.1:{port}{suffix}").rstrip("/")
    return urls


def _unavailable(message):
    if os.getenv("HILUM_REQUIRE_LIVE") == "1":
        pytest.fail(message)
    pytest.skip(message)


def require_live_service(url):
    """Probe transport only. A reachable application returning an error must fail its test."""
    endpoint = urlsplit(url)
    port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
    try:
        with socket.create_connection((endpoint.hostname, port), timeout=2):
            return url
    except OSError as exc:
        _unavailable(f"Staging service unavailable at {endpoint.hostname}:{port} ({type(exc).__name__})")


@pytest.fixture
def service(service_urls):
    return lambda name: require_live_service(service_urls[name])


@pytest.fixture
def client():
    with httpx.Client(timeout=15, trust_env=False) as session:
        yield session


def worker_db_name(worker, run_id):
    if worker == "master":
        worker = "gw0"
    if not re.fullmatch(r"gw[0-9]{1,6}", worker) or not re.fullmatch(r"[a-z0-9]{1,32}", run_id):
        raise ValueError("Invalid worker or run identifier")
    return f"hilum_w{worker[2:]}_{run_id}"


def build_clone_sql(database, template):
    match = re.fullmatch(r"hilum_w[0-9]{1,6}_([a-z0-9]{1,32})", database)
    if not match or template != f"hilum_tpl_{match[1]}":
        raise ValueError("Clone and template must belong to the same run")
    return f"CREATE DATABASE {database} TEMPLATE {template} OWNER hilum"


def build_terminate_sql(database):
    if not re.fullmatch(r"hilum_(tpl|w[0-9]{1,6})_[a-z0-9]{1,32}", database):
        raise ValueError("Expected a disposable Hilum database")
    return ("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()", (database,))


def _admin_options(env):
    return dict(host=env.get("POSTGRES_HOST", "127.0.0.1"), port=int(env.get("POSTGRES_PORT", 5532)),
                user=env.get("POSTGRES_USER", "openpacs"), password=env.get("POSTGRES_PASSWORD"),
                dbname="postgres", connect_timeout=3, autocommit=True)


def _drop(admin, database):
    admin.execute(*build_terminate_sql(database))
    admin.execute(f"DROP DATABASE IF EXISTS {database} WITH (FORCE)")


def _shared_run(config):
    if hasattr(config, "workerinput"):
        return Path(config.workerinput["hilum_state"])
    if not hasattr(config, "_hilum_state"):
        temp = tempfile.TemporaryDirectory(prefix="hilum-pytest-")
        state = Path(temp.name) / uuid4().hex
        state.mkdir()
        config._hilum_state = state
        config.add_cleanup(temp.cleanup)

        def cleanup():
            # The controller outlives every worker. Also recover clones left by a worker exit.
            databases = sorted(state.glob("hilum_w*")) + sorted(state.glob("hilum_tpl_*"))
            if databases:
                with psycopg.connect(**_admin_options(settings(ROOT))) as admin:
                    for marker in databases:
                        _drop(admin, marker.name)

        config.add_cleanup(cleanup)
    return config._hilum_state


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node):
    node.workerinput["hilum_state"] = str(_shared_run(node.config))


def _apply_schema(conn, root):
    # Never run cluster bootstrap or Orthanc SQL against a clone.
    for directory in (root / "hilum/relay", root / "deploy/postgres"):
        for path in [directory / "schema.sql", *sorted((directory / "migrations").glob("*.sql"))]:
            if path.is_file():
                conn.execute(path.read_text())


@pytest.fixture(scope="session")
def postgres_admin(test_env):
    options = _admin_options(test_env)
    try:
        with socket.create_connection((options["host"], options["port"]), timeout=2):
            pass
    except OSError as exc:
        _unavailable(f"Local PostgreSQL is unreachable ({type(exc).__name__})")
    # Bad credentials, a missing role or a broken migration are configuration failures.
    with psycopg.connect(**options) as admin:
        yield admin


@pytest.fixture(scope="session")
def postgres_template(pytestconfig, postgres_admin, test_env, repo_root):
    state = _shared_run(pytestconfig)
    name = f"hilum_tpl_{state.name}"
    marker = state / name
    with (state / "init.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ready = state / "template.ready"
        if not ready.exists():
            if marker.exists():
                # A worker exited during schema initialization while holding the lock.
                _drop(postgres_admin, name)
            postgres_admin.execute(f"CREATE DATABASE {name} OWNER hilum")
            marker.touch()
            try:
                options = _admin_options(test_env)
                options.update(dbname=name, user="hilum", password=test_env["HILUM_DB_PASSWORD"],
                               autocommit=False)
                with psycopg.connect(**options) as conn:
                    _apply_schema(conn, repo_root)
                postgres_admin.execute(f"ALTER DATABASE {name} ALLOW_CONNECTIONS false")
                postgres_admin.execute(*build_terminate_sql(name))
                ready.touch()
            except BaseException:
                _drop(postgres_admin, name)
                marker.unlink(missing_ok=True)
                raise
    return name


@pytest.fixture
def postgres_url(pytestconfig, test_env, postgres_admin, postgres_template):
    """A new database for each test, also isolated from other workers and runs."""
    state = _shared_run(pytestconfig)
    worker = getattr(pytestconfig, "workerinput", {}).get("workerid", "master")
    name = worker_db_name(worker, state.name)
    postgres_admin.execute(build_clone_sql(name, postgres_template))
    try:
        (state / name).touch()
        opts = _admin_options(test_env)
        host = opts["host"]
        if ":" in host:
            host = f"[{host}]"
        password = quote(test_env["HILUM_DB_PASSWORD"], safe="")
        yield f"postgresql://hilum:{password}@{host}:{opts['port']}/{name}"
    finally:
        _drop(postgres_admin, name)
        (state / name).unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _postgres_marker(request):
    if request.node.get_closest_marker("postgres"):
        request.getfixturevalue("postgres_url")


def json_response(response, status=200):
    assert response.status_code == status
    return response.json()


@pytest.fixture
def patient_party():
    # Consent binds a party to one thread. A fresh identity isolates DOB and lockout state.
    return f"pytest-patient-{uuid4().hex}"


@pytest.fixture
def auth(client, service, test_env, patient_party):
    identities = {
        "radiologist": ("demo-radiologist", "radiologist", "Dr. Chen", "MD"),
        "provider": ("demo-provider", "ordering_provider", "Dr. Elena Rostova", "MD"),
        "navigator": ("demo-navigator", "care_navigator", "Pat Morgan", None),
        "technologist": ("demo-technologist", "technologist", "Alex Rivera", None),
        "patient": (patient_party, "patient", None, None),
        "admin": ("pytest-directory-admin", "admin", None, None),
    }

    def headers(role):
        token = None if role == "patient" else test_env.get(f"E2E_{role.upper()}_TOKEN")
        if not token:
            default, clinical_role, display, credential = identities[role]
            participant = patient_party if role == "patient" else test_env.get(f"E2E_{role.upper()}_PARTY", default)
            login = {"role": clinical_role, "participant_id": participant}
            if display:
                login["actor_display"] = display
            if credential:
                login["actor_credential"] = credential
            token = json_response(client.post(service("relay") + "/v1/dev/login", json=login))["token"]
        return {"Authorization": "Bearer " + token}

    return headers


@pytest.fixture
def create_thread(client, auth, service, hero, test_env, patient_party):
    """Create synthetic threads with explicit clinical, agent and patient participants."""
    parties = [("radiologist", "human", "RADIOLOGIST", "demo-radiologist"),
               ("ordering_provider", "human", "PROVIDER", "demo-provider"),
               ("radiologist", "agent", "RAD_AGENT", "radiologist-agent"),
               ("ordering_provider", "agent", "PROVIDER_AGENT", "provider-agent")]
    participants = [{"role": role, "actor_type": actor,
                     "participant_id": test_env.get(f"E2E_{key}_PARTY", party)}
                    for role, actor, key, party in parties]

    participants.append({"role": "patient", "actor_type": "human", "participant_id": patient_party})

    def create(extra=()):
        request = {"scenario_id": hero["id"], "accession": hero["accession"], "category": 2,
                   "patient_ref": "Patient/syn-patient-casea", "participants": [*participants, *extra]}
        thread = json_response(client.post(service("relay") + "/v1/threads", json=request,
                                           headers=auth("radiologist")), 201)
        return thread["thread_id"]
    return create


@pytest.fixture
def thread_id(create_thread):
    return create_thread()


@pytest.fixture
def action(client, service, auth):
    def post(thread_id, role, name, **fields):
        return client.post(service("relay") + "/v1/human/actions", headers=auth(role),
                           json={"thread_id": thread_id, "action": name, **fields})
    return post


@pytest.fixture
def messages(client, service, auth):
    def backlog(thread_id):
        data = json_response(client.get(f"{service('relay')}/v1/threads/{thread_id}/messages",
                                        headers=auth("provider")))
        rows = data if isinstance(data, list) else data["messages"]
        return [row.get("envelope", row) for row in rows]
    return backlog


@pytest.fixture
def finding_body(repo_root, hero):
    bundle = json.loads((repo_root / "data/seed/case-a-fhir.json").read_text())
    study = next(e["resource"] for e in bundle["entry"] if e["resource"]["id"] == "syn-img-a001")
    uid = next(i["value"].removeprefix("urn:oid:") for i in study["identifier"]
               if i["system"] == "urn:dicom:uid")
    return {"category": 2, "accession": hero["accession"], "summary": hero["finding"],
            "study_instance_uid": uid}


@pytest.fixture
def sent_finding(thread_id, action, finding_body, messages):
    json_response(action(thread_id, "radiologist", "post", type="finding",
                         visibility={"scope": "clinical_only"}, body=finding_body), 202)
    finding, = [m for m in messages(thread_id) if m["type"] == "finding"]
    assert finding["sender"]["actor_type"] == "human"
    assert finding["body"]["category"] == 2
    return finding


@pytest.fixture
def expect_clinician_text(repo_root, service):
    """Use the staging suite's installed Chromium to check the hydrated clinical canvas."""
    import subprocess

    def expect_text(query, labels):
        url = service("clinician") + "/?" + query
        script = """
const { chromium } = require('@playwright/test');
(async () => {
    const [url, labels] = process.argv.slice(1);
    const browser = await chromium.launch();
    try {
        const page = await browser.newPage();
        const response = await page.goto(url);
        if (response.status() !== 200) throw Error('Clinician route returned ' + response.status());
        for (const label of JSON.parse(labels)) {
            await page.getByText(label, { exact: false }).first().waitFor({ state: 'visible' });
        }
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        subprocess.run(["node", "-e", script, url, json.dumps(labels)], cwd=repo_root / "tests/e2e",
                       check=True, timeout=90)
    return expect_text


@pytest.fixture
def staging_db(service, test_env):
    service("relay")
    # Observe the very database serving HTTP requests. A disposable clone cannot witness a live commit.
    kwargs = {} if test_env.get("HILUM_DB_URL") else {
        "host": test_env.get("POSTGRES_HOST", "127.0.0.1"), "port": test_env.get("POSTGRES_PORT", 5532),
        "dbname": "hilum", "user": "hilum", "password": test_env["HILUM_DB_PASSWORD"]}
    with psycopg.connect(test_env.get("HILUM_DB_URL", ""), **kwargs, autocommit=True, connect_timeout=3) as db:
        yield db
