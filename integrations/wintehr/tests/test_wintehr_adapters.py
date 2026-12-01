# SPDX-License-Identifier: Apache-2.0
"""Offline Spec-TDD tests for Adapters Gateway (:8170), SMART PKCE, CDS Hooks 2.0, and WintEHR CLI."""

import ast
import base64
import hashlib
import json
import sqlite3
import sys
import types
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import APIRouter

from integrations.adapters import app as adapters_app_mod
from integrations.adapters import cds_smart
from integrations.wintehr import cli as wintehr_cli
from integrations.wintehr import client as wintehr_client
from integrations.wintehr.services import SERVICES

FORBIDDEN_LLM_IMPORTS = {"openai", "anthropic", "google", "google_genai", "ollama", "litellm", "hilum.llm"}


@pytest.fixture
def gateway_app(monkeypatch):
    monkeypatch.delenv("HILUM_DB_URL", raising=False)
    monkeypatch.delenv("ADAPTERS_SMART_STATE_DSN", raising=False)
    monkeypatch.setenv("WINTEHR_FHIR_BASE", "http://wintehr.local:8888/fhir")
    monkeypatch.setenv("WINTEHR_API_BASE", "http://wintehr.local:8000")
    monkeypatch.setenv("SMART_REDIRECT_URI", "http://localhost:8170/smart/callback")
    return adapters_app_mod.create_app()


async def test_health_and_healthz_fast_and_contract(gateway_app):
    transport = httpx.ASGITransport(app=gateway_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        for path in ("/health", "/healthz"):
            start = perf_counter()
            resp = await http.get(path)
            elapsed_ms = (perf_counter() - start) * 1000
            assert resp.status_code == 200
            assert elapsed_ms < 100, f"{path} took {elapsed_ms:.1f} ms"
            data = resp.json()
            assert data["ok"] is True
            assert data["service"] == "adapters-gateway"
            assert data["contract_version"] == "1.1.0"
            assert isinstance(data["optional_routers"], list)


async def test_cds_discovery_lists_both_hooks(gateway_app):
    transport = httpx.ASGITransport(app=gateway_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        resp = await http.get("/cds-services")
        assert resp.status_code == 200
        services = resp.json()["services"]
        by_id = {svc["id"]: svc for svc in services}
        assert set(by_id) == {"hilum-patient-view", "hilum-order-sign"}
        assert by_id["hilum-patient-view"]["hook"] == "patient-view"
        assert by_id["hilum-order-sign"]["hook"] == "order-sign"
        assert "patient" in by_id["hilum-patient-view"]["prefetch"]
        assert "allergies" in by_id["hilum-order-sign"]["prefetch"]


async def test_cds_patient_view_and_order_sign_fast_200_and_summary_clamped(gateway_app, monkeypatch):
    # Simulate DB returning a very long Category 1 finding summary (> 200 chars).
    long_summary = "Acute right lower-extremity deep vein thrombosis with " + ("extensive propagation " * 12)

    async def fake_threads(patient):
        assert patient == "syn-patient-casea"
        return [
            {
                "thread_id": str(uuid4()),
                "accession": "SYN-ACC-A001",
                "category": 1,
                "summary": long_summary,
                "study_uid": "2.25.106828933299230927860245623211830043018",
            }
        ], True

    monkeypatch.setattr(cds_smart, "_threads", fake_threads)
    transport = httpx.ASGITransport(app=gateway_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        t0 = perf_counter()
        pv = await http.post(
            "/cds-services/hilum-patient-view",
            json={
                "hook": "patient-view",
                "hookInstance": str(uuid4()),
                "context": {"patientId": "Patient/syn-patient-casea", "userId": "Practitioner/syn-prac-rostova"},
            },
        )
        assert pv.status_code == 200
        assert (perf_counter() - t0) < 2.0
        pv_body = pv.json()
        counts = wintehr_client.check_cards(pv_body)
        assert counts["card_count"] == 1
        assert counts["max_summary_chars"] <= 140
        assert pv_body["cards"][0]["indicator"] == "critical"
        assert pv_body["cards"][0]["summary"].endswith("...")

        t1 = perf_counter()
        os_resp = await http.post(
            "/cds-services/hilum-order-sign",
            json={
                "hook": "order-sign",
                "hookInstance": str(uuid4()),
                "context": {
                    "patientId": "syn-patient-casea",
                    "userId": "Practitioner/syn-prac-rostova",
                    "draftOrders": {
                        "resourceType": "Bundle",
                        "type": "collection",
                        "entry": [{"resource": wintehr_client.synthetic_order()}],
                    },
                },
            },
        )
        assert os_resp.status_code == 200
        assert (perf_counter() - t1) < 2.0
        os_body = os_resp.json()
        os_counts = wintehr_client.check_cards(os_body)
        assert os_counts["max_summary_chars"] <= 140
        details = " ".join(card["detail"].lower() for card in os_body["cards"])
        assert "iodinated contrast" in details
        assert "egfr" in details or "glomerular" in details
        assert "enoxaparin" in details


async def test_cds_graceful_200_on_empty_unknown_and_db_unavailable(gateway_app):
    transport = httpx.ASGITransport(app=gateway_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        empty = await http.post("/cds-services/hilum-patient-view", json={"context": {}})
        assert empty.status_code == 200
        assert empty.json() == {"cards": []}

        unknown = await http.post(
            "/cds-services/hilum-patient-view",
            json={"context": {"patientId": "no-such-patient"}},
        )
        assert unknown.status_code == 200
        body = unknown.json()
        assert wintehr_client.check_cards(body)["max_summary_chars"] <= 140
        assert any("unavailable" in c["summary"].lower() for c in body["cards"])

        no_drafts = await http.post(
            "/cds-services/hilum-order-sign",
            json={"context": {"patientId": "syn-patient-casea"}},
        )
        assert no_drafts.status_code == 200
        assert no_drafts.json() == {"cards": []}


@pytest.mark.parametrize(("path_hook", "body_hook"), [("order-sign", "patient-view"), ("patient-view", "order-sign")])
async def test_cds_rejects_misrouted_hooks_before_lookup(gateway_app, monkeypatch, path_hook, body_hook):
    lookup = AsyncMock(return_value=([], True))
    monkeypatch.setattr(cds_smart, "_threads", lookup)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway_app), base_url="http://test") as http:
        response = await http.post(f"/cds-services/hilum-{path_hook}", json={
            "hook": body_hook, "context": {"patientId": wintehr_client.PATIENT,
                                           "draftOrders": wintehr_client.synthetic_order()}})
    assert response.status_code == 400
    lookup.assert_not_awaited()


RELATIVE = f"Patient/{wintehr_client.PATIENT}"
TRUSTED = f"http://wintehr.local:8888/fhir/{RELATIVE}"
FOREIGN = f"https://other.invalid/fhir/{RELATIVE}"


@pytest.mark.parametrize(("draft_ref", "allergy_ref", "count"), [
    (RELATIVE, RELATIVE, 1), (TRUSTED, RELATIVE, 1), (RELATIVE, TRUSTED, 1),
    (None, RELATIVE, 0), ("Patient/syn-other", RELATIVE, 0), (RELATIVE, "Patient/syn-other", 0),
    (FOREIGN, RELATIVE, 0), (RELATIVE, FOREIGN, 0),
])
async def test_order_and_prefetch_share_trusted_patient_binding(gateway_app, monkeypatch, draft_ref, allergy_ref, count):
    monkeypatch.setattr(cds_smart, "_threads", AsyncMock(return_value=([], True)))
    order = wintehr_client.synthetic_order()
    if draft_ref is None:
        order["patient"] = order.pop("subject")  # Not a substitute for the draft's subject.
    else:
        order["subject"]["reference"] = draft_ref
    allergy = {"resourceType": "AllergyIntolerance", "patient": {"reference": allergy_ref},
               "code": {"text": "Iodinated contrast media"}}
    empty = {"resourceType": "Bundle", "entry": []}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway_app), base_url="http://test") as http:
        response = await http.post("/cds-services/hilum-order-sign", json={
            "hook": "order-sign", "fhirServer": "https://other.invalid/fhir",
            "context": {"patientId": wintehr_client.PATIENT, "draftOrders": order},
            "prefetch": {"allergies": allergy, "medications": empty, "observations": empty}})
    assert response.status_code == 200
    cards = response.json()["cards"]
    assert len(cards) == count
    assert all("iodinated contrast" in card["detail"].lower() for card in cards)


@pytest.mark.parametrize(("code", "display", "expect_contrast"), [
    # Code-first contrast orderset LOINCs (including code-only without display text).
    ("79077-4", None, True),
    ("24556-3", None, True),
    ("24557-1", None, True),
    ("24557-1", "MR abdomen without and with IV contrast, adrenal protocol", True),
    ("36950-4", None, True),
    # Code-first non-contrast orderset LOINCs with actual "without IV contrast" wording.
    ("30668-8", "MR abdomen without IV contrast, chemical-shift adrenal protocol", False),
    ("36953-8", "CT abdomen without IV contrast, 12-month adrenal follow-up", False),
    ("58740-2", "MRCP abdomen without IV contrast, 6-month pancreatic cyst follow-up", False),
    ("30668-8", None, False),
    # Text-only fallback (no LOINC): IV/intravenous negation vs mixed without-and-with phases.
    (None, "MR abdomen without IV contrast", False),
    (None, "CT abdomen without intravenous contrast", False),
    (None, "CT abdomen non-contrast", False),
    (None, "CT abdomen without and with IV contrast", True),
    (None, "MR abdomen with and without intravenous contrast", True),
])
async def test_cds_order_sign_code_first_loinc_and_iv_negation(
    gateway_app, monkeypatch, code, display, expect_contrast
):
    monkeypatch.setattr(cds_smart, "_threads", AsyncMock(return_value=([], True)))
    concept = {}
    if code is not None:
        concept["coding"] = [{"system": "http://loinc.org", "code": code}]
    if display is not None:
        concept["text"] = display
    order = {
        "resourceType": "ServiceRequest",
        "status": "draft",
        "intent": "proposal",
        "subject": {"reference": "Patient/syn-patient-casec"},
        "code": concept,
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway_app), base_url="http://test") as http:
        response = await http.post("/cds-services/hilum-order-sign", json={
            "hook": "order-sign",
            "context": {"patientId": "syn-patient-casec", "draftOrders": order},
        })
    assert response.status_code == 200
    cards = response.json()["cards"]
    details = " ".join(card["detail"].lower() for card in cards)
    if expect_contrast:
        assert "iohexol" in details and ("egfr" in details or "glomerular" in details)
    else:
        assert cards == []


def test_cds_smart_has_zero_llm_imports():
    for rel in ("integrations/adapters/app.py", "integrations/adapters/cds_smart.py", "integrations/wintehr/smart.py"):
        path = Path(cds_smart.ROOT) / rel
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in FORBIDDEN_LLM_IMPORTS
                    assert not alias.name.startswith("hilum.llm")
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in FORBIDDEN_LLM_IMPORTS
                assert not node.module.startswith("hilum.llm")


async def test_smart_pkce_s256_launch_callback_and_replay_rejection(gateway_app):
    seen_token_forms = []

    def smart_handler(request: httpx.Request):
        if request.url.path.endswith("/.well-known/smart-configuration"):
            return httpx.Response(
                200,
                json={
                    "authorization_endpoint": "http://wintehr.local:8000/oauth/authorize",
                    "token_endpoint": "http://wintehr.local:8000/oauth/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if request.url.path == "/oauth/token":
            form = dict(parse_qs(request.content.decode("utf-8"), keep_blank_values=True))
            seen_token_forms.append({k: v[0] for k, v in form.items()})
            return httpx.Response(
                200,
                json={
                    "access_token": "demo",
                    "token_type": "Bearer",
                    "scope": "launch patient/Patient.r",
                    "patient": "syn-patient-casea",
                },
            )
        if request.url.path == "/fhir/Patient/syn-patient-casea":
            assert request.headers["authorization"] == "Bearer demo"
            return httpx.Response(200, json={"resourceType": "Patient", "id": "syn-patient-casea"})
        return httpx.Response(404)

    gateway_app.state.smart_transport = httpx.MockTransport(smart_handler)
    transport = httpx.ASGITransport(app=gateway_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8170") as http:
        bad_iss = await http.get("/smart/launch", params={"iss": "https://evil.example/fhir", "launch": "xyz"})
        assert bad_iss.status_code == 400

        launch_resp = await http.get(
            "/smart/launch",
            params={
                "iss": "http://wintehr.local:8888/fhir",
                "launch": "launch-token-123",
                "format": "json",
            },
        )
        assert launch_resp.status_code == 200
        assert launch_resp.headers["cache-control"] == "no-store"
        auth_url = launch_resp.json()["authorization_url"]
        query = {k: v[0] for k, v in parse_qs(urlsplit(auth_url).query).items()}
        assert query["response_type"] == "code"
        assert query["code_challenge_method"] == "S256"
        assert query["launch"] == "launch-token-123"
        assert query["aud"] == "http://wintehr.local:8888/fhir"
        state = query["state"]
        challenge = query["code_challenge"]
        cookie_val = launch_resp.cookies[f"smart_{state}"]

        # Callback from a different browser without the cookie fails closed with 400.
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8170") as other_browser:
            foreign = await other_browser.get("/smart/callback", params={"code": "auth-code-1", "state": state})
            assert foreign.status_code == 400

        cb = await http.get(
            "/smart/callback",
            params={"code": "auth-code-1", "state": state},
            cookies={f"smart_{state}": cookie_val},
        )
        assert cb.status_code == 200
        assert cb.headers["cache-control"] == "no-store"
        assert cb.json()["authenticated"] is True
        assert cb.json()["patient"] == "syn-patient-casea"
        assert len(seen_token_forms) == 1
        verifier = seen_token_forms[0]["code_verifier"]
        computed_challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        )
        assert computed_challenge == challenge

        # Replaying the exact callback state fails closed with 400 and never hits /oauth/token again.
        replay = await http.get(
            "/smart/callback",
            params={"code": "auth-code-1", "state": state},
            cookies={f"smart_{state}": cookie_val},
        )
        assert replay.status_code == 400
        assert len(seen_token_forms) == 1


async def test_optional_router_and_mllp_lifespan_auto_mount(monkeypatch):
    events = []
    fake_opt = types.ModuleType("integrations.adapters.optional")
    opt_router = APIRouter()

    @opt_router.get("/optional-ping")
    async def optional_ping():
        return {"ok": True}

    @asynccontextmanager
    async def mllp_lifespan(_app):
        events.append("mllp_start")
        try:
            yield
        finally:
            events.append("mllp_stop")

    fake_opt.get_routers = lambda: [opt_router]
    fake_opt.mllp_lifespan = mllp_lifespan

    fake_mira = types.ModuleType("integrations.mira")
    mira_router = APIRouter()

    @mira_router.get("/mira-ping")
    async def mira_ping():
        return {"ok": True}

    fake_mira.router = mira_router

    monkeypatch.setattr(
        adapters_app_mod,
        "_plugin",
        lambda name: {"integrations.adapters.optional": fake_opt, "integrations.mira": fake_mira}.get(name),
    )
    app = adapters_app_mod.create_app()
    async with app.router.lifespan_context(app):
        assert events == ["mllp_start"]
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            health = (await http.get("/healthz")).json()
            assert health["optional_routers"] == ["integrations.adapters.optional", "integrations.mira"]
            assert (await http.get("/optional-ping")).status_code == 200
            assert (await http.get("/mira-ping")).status_code == 200
    assert events == ["mllp_start", "mllp_stop"]


def test_wintehr_two_row_registration_sql_and_4col_reset():
    sql = wintehr_client.registration_sql()
    assert sql.count("INSERT INTO external_services.services") == 2
    assert sql.count("INSERT INTO external_services.cds_hooks") == 2
    ids = [wintehr_client.registry_id(s) for s in SERVICES]
    assert len(set(ids)) == 2
    for svc, uid in zip(SERVICES, ids):
        assert uid in sql
        assert svc["id"] in sql
        assert svc["hook"] in sql
    assert wintehr_client.GATEWAY == "http://host.docker.internal:8170"

    good_rows = [
        (wintehr_client.registry_id(s), wintehr_client.GATEWAY, s["hook"], s["id"], False, None, 0, "active")
        for s in SERVICES
    ]
    checked = wintehr_client.check_registration(good_rows)
    assert len(checked) == 2

    # Failing any of the 4 reset columns or collapsing into 1 row raises VerificationError.
    bad_rows = [
        (wintehr_client.registry_id(SERVICES[0]), wintehr_client.GATEWAY, "patient-view", "hilum-patient-view",
         True, None, 3, "disabled"),
        good_rows[1],
    ]
    with pytest.raises(wintehr_client.VerificationError):
        wintehr_client.check_registration(bad_rows)


@pytest.mark.parametrize("anomaly", [None, "missing parent", "wrong type", "extra child", "legacy child"])
async def test_registry_reset_commits_only_two_unambiguous_routes(monkeypatch, anomaly):
    ids = [wintehr_client.registry_id(s) for s in SERVICES]
    disabled = (True, "2026-01-02", 7, "disabled")
    db = sqlite3.connect(":memory:")
    db.executescript("""
        ATTACH ':memory:' AS external_services;
        CREATE TABLE external_services.services
          (id TEXT PRIMARY KEY, name TEXT, service_type TEXT, base_url TEXT,
           auto_disabled BOOLEAN, auto_disabled_at TEXT, consecutive_failures INTEGER, status TEXT);
        CREATE TABLE external_services.cds_hooks (service_id TEXT, hook_type TEXT, hook_service_id TEXT);
    """)
    with db:
        for uid, svc in zip(ids, SERVICES):
            db.execute("INSERT INTO services VALUES (?,?,?,?,?,?,?,?)",
                       (uid, svc["id"], "cds_hooks", wintehr_client.GATEWAY, *disabled))
            db.execute("INSERT INTO cds_hooks VALUES (?,?,?)", (uid, svc["hook"], svc["id"]))
        for uid, name, url in [("by-name", "Hilum archive", "http://archive"), ("by-port", "Archive", "http://x:8170")]:
            db.execute("INSERT INTO services VALUES (?,?,?,?,?,?,?,?)", (uid, name, "archive", url, *disabled))
        if anomaly == "missing parent":
            db.execute("DELETE FROM services WHERE id=?", (ids[0],))
        if anomaly == "wrong type":
            db.execute("UPDATE services SET service_type='archive' WHERE id=?", (ids[0],))
        if anomaly == "extra child":
            db.execute("INSERT INTO cds_hooks VALUES (?,?,?)", (ids[0], "order-sign", "old-sign"))
        if anomaly == "legacy child":
            db.execute("INSERT INTO services VALUES (?,?,?,?,?,?,?,?)",
                       ("legacy", "Legacy CDS", "cds_hooks", "http://old.invalid", *disabled))
            db.execute("INSERT INTO cds_hooks VALUES ('legacy','order-sign','hilum-order-sign')")

    async def execute(sql):
        cursor = db.execute(sql.replace("ILIKE", "LIKE").replace("::text", ""))
        return types.SimpleNamespace(fetchall=AsyncMock(side_effect=cursor.fetchall))

    @asynccontextmanager
    async def transaction():
        with db:
            yield types.SimpleNamespace(execute=execute)

    monkeypatch.setenv("WINTEHR_REGISTRY_DSN", "synthetic")
    monkeypatch.setattr(wintehr_cli.psycopg.AsyncConnection, "connect", AsyncMock(return_value=transaction()))
    try:
        args = types.SimpleNamespace(command="reset")
        if anomaly is None:
            assert await wintehr_cli.run(args) == 0
        else:
            match = "(?i)reset.*IDs" if anomaly in ("missing parent", "wrong type") else None
            with pytest.raises(wintehr_client.VerificationError, match=match):
                await wintehr_cli.run(args)
        for uid, *state in db.execute("SELECT id,auto_disabled,auto_disabled_at,consecutive_failures,status FROM services"):
            assert tuple(state) == ((False, None, 0, "active") if uid in ids and anomaly is None else disabled)
    finally:
        db.close()


async def test_registry_sql_preview_never_commits(capsys):
    assert await wintehr_cli.run(types.SimpleNamespace(command="sql")) == 0
    preview = capsys.readouterr().out
    assert "preview-only" in preview.lower()
    assert preview.rstrip().endswith("ROLLBACK;") and "COMMIT;" not in preview
    assert wintehr_client.RESET_SQL in preview


@pytest.mark.parametrize("defect", [None, "not stored", "crossed parent", "wrong hook id", "wrong hook type",
                                    "duplicate parent", "wrong trigger", "retired", "wrong id", "wrong type"])
async def test_publish_requires_plan_readback(defect):
    stored = {}
    seen = []

    def hapi(request):
        sid = request.url.path.removeprefix("/fhir/PlanDefinition/")
        seen.append((request.method, sid))
        if request.method == "PUT":
            stored[sid] = json.loads(request.content)
            return httpx.Response(201)
        assert request.method == "GET"
        if defect == "not stored":
            return httpx.Response(404)
        plan = stored[sid]
        plan["meta"] = {"versionId": "2"}
        ext = {e["url"].split("/")[-1]: e for e in plan["extension"]}
        if defect == "crossed parent":
            ext["external-service-id"]["valueString"] = wintehr_client.registry_id(SERVICES[1])
        elif defect in ("wrong hook id", "wrong hook type"):
            ext["hook-service-id" if defect == "wrong hook id" else "hook-type"]["valueString"] = "other"
        elif defect == "duplicate parent":
            plan["extension"].append(dict(ext["external-service-id"], valueString="other"))
        elif defect == "wrong trigger":
            plan["action"][0]["trigger"][0]["name"] = "other"
        elif defect == "retired":
            plan["status"] = "retired"
        elif defect == "wrong id":
            plan["id"] = "other"
        elif defect == "wrong type":
            plan["resourceType"] = "OperationOutcome"
        return httpx.Response(200, json=plan)

    async with httpx.AsyncClient(transport=httpx.MockTransport(hapi)) as http:
        if defect:
            with pytest.raises(wintehr_client.VerificationError):
                await wintehr_client.publish_plans(http, "http://hapi.local/fhir")
        else:
            receipts = await wintehr_client.publish_plans(http, "http://hapi.local/fhir")
            assert seen == [(method, s["id"]) for s in SERVICES for method in ("PUT", "GET")]
            assert {r["registry_id"] for r in receipts} == {wintehr_client.registry_id(s) for s in SERVICES}


@pytest.fixture
def verify_case(gateway_app, monkeypatch, capsys):
    async def run(*, rows=(), version="4.0.1", change_order_cards=None, expected_thread_id=None):
        if rows is not None:
            monkeypatch.setattr(cds_smart, "_threads", AsyncMock(return_value=(rows, True)))
        stored = {}
        gateway = httpx.ASGITransport(app=gateway_app)

        async def route(request):
            if request.url.host == "adapters.local":
                response = await gateway.handle_async_request(request)
                if change_order_cards and request.url.path.endswith("/hilum-order-sign"):
                    body = json.loads(await response.aread())
                    change_order_cards(body["cards"])
                    return httpx.Response(response.status_code, json=body)
                return response
            if request.url.path == "/fhir/metadata":
                capability = {"resourceType": "CapabilityStatement"}
                if version is not None:
                    capability["fhirVersion"] = version
                return httpx.Response(200, json=capability)
            if request.url.path.startswith("/fhir/ServiceRequest/"):
                if request.method == "PUT":
                    stored[request.url.path] = json.loads(request.content)
                    return httpx.Response(200, json=stored[request.url.path])
                if request.method == "GET" and request.url.path in stored:
                    return httpx.Response(200, json=stored[request.url.path])
            return httpx.Response(404)
        http = httpx.AsyncClient(transport=httpx.MockTransport(route))
        monkeypatch.setattr(wintehr_cli.httpx, "AsyncClient", lambda **kwargs: http)
        code = await wintehr_cli.run(types.SimpleNamespace(
            command="verify", fhir="http://hapi.local/fhir", gateway="http://adapters.local:8170",
            expected_thread_id=expected_thread_id, evidence=None))
        report = json.loads(capsys.readouterr().out)
        assert code == int(not report["ok"])
        return report
    return run


def cat1(thread):
    return {"thread_id": thread, "accession": "SYN-ACC-A001", "category": 1,
            "summary": "Synthetic finding", "study_uid": "2.25.123"}


@pytest.mark.parametrize(("state", "counts"), [("open", [1, 4]), ("empty", [1, 3]), ("unavailable", [2, 4])])
async def test_wintehr_verify_and_evidence_writer(verify_case, state, counts):
    thread = str(uuid4()) if state == "open" else None
    rows = [cat1(thread)] if thread else ([] if state == "empty" else None)
    report = await verify_case(rows=rows, expected_thread_id=thread)
    available = state != "unavailable"
    assert report["ok"] is available
    assert len(report["checks"]) == 6
    assert all(c["ok"] for c in report["checks"][:4])
    assert report["upstream_dispatch"] == "not_verified"
    direct = report["checks"][4:]
    assert [c["card_count"] for c in direct] == counts
    for check in direct:
        assert check["ok"] is available and check["lookup_available"] is available
        assert check["source"] == "direct_gateway" and check["upstream_dispatch"] == "not_verified"
        assert check["http_status"] == 200 and check["latency_ms"] < 2000
        if thread:
            assert check["expected_thread_card"] is True
    assert direct[1]["contrast_allergy"] and direct[1]["quantitative_egfr"]

    with TemporaryDirectory() as directory:
        json_out = Path(directory) / "evidence.json"
        md_out = Path(directory) / "evidence.md"
        wintehr_client.write_evidence(report, json_out)
        wintehr_client.write_evidence(report, md_out)
        assert json.loads(json_out.read_text()) == report
        md_text = md_out.read_text()
    assert "# WintEHR verification" in md_text
    assert "hilum-order-sign" in md_text and "NOT VERIFIED" in md_text
    assert "direct gateway" in md_text.lower()
    assert ("no outage reported" if available else "Live case status unavailable") in md_text


@pytest.mark.parametrize("wrong_link", [False, True])
async def test_nominated_cat1_must_match_each_hook(verify_case, wrong_link):
    thread = str(uuid4())

    def break_order(cards):
        critical = next(c for c in cards if c["indicator"] == "critical")
        if wrong_link:
            next(link for link in critical["links"] if link["label"] == "Review case")["url"] += "-other"
        else:
            cards.remove(critical)

    report = await verify_case(rows=[cat1(thread)], expected_thread_id=thread, change_order_cards=break_order)
    assert not report["ok"] and all(c["ok"] for c in report["checks"][:-1])
    order = report["checks"][-1]
    assert not order["ok"] and not order["expected_thread_card"] and order["lookup_available"]


@pytest.mark.parametrize("defect", ["no renal", "wrong value", "wrong unit", "no allergy"])
async def test_case_a_order_requires_both_evidence_cards(verify_case, defect):
    def change(cards):
        renal = next(c for c in cards if "glomerular" in c["detail"].lower())
        if defect == "no renal":
            cards.remove(renal)
        elif defect == "no allergy":
            cards.remove(next(c for c in cards if "iodinated contrast" in c["detail"].lower()))
        elif defect == "wrong value":
            renal["detail"] = renal["detail"].replace("54", "154")
        else:
            renal["detail"] = renal["detail"].replace("mL/min/1.73m2", "mL/min")

    report = await verify_case(change_order_cards=change)
    order = report["checks"][-1]
    assert not report["ok"] and not order["ok"]
    assert order["contrast_allergy"] is (defect != "no allergy")
    assert order["quantitative_egfr"] is (defect == "no allergy")


@pytest.mark.parametrize("version", [None, "5.0.0", "4.3.0"])
async def test_metadata_requires_r4_and_continues_other_checks(verify_case, version):
    report = await verify_case(version=version)
    assert not report["ok"] and not report["checks"][0]["ok"]
    assert all(c["ok"] for c in report["checks"][1:])
