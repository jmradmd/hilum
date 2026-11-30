# SPDX-License-Identifier: Apache-2.0
"""Offline Spec-TDD tests for Adapters Gateway (:8170), SMART PKCE, CDS Hooks 2.0, and WintEHR CLI."""

import ast
import base64
import hashlib
import json
import sys
import types
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from fastapi import APIRouter

from integrations.adapters import app as adapters_app_mod
from integrations.adapters import cds_smart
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
    assert "auto_disabled=FALSE" in wintehr_client.RESET_SQL
    assert "auto_disabled_at=NULL" in wintehr_client.RESET_SQL
    assert "consecutive_failures=0" in wintehr_client.RESET_SQL
    assert "status='active'" in wintehr_client.RESET_SQL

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


async def test_wintehr_verify_and_evidence_writer(gateway_app, tmp_path):
    stored = {}
    app_transport = httpx.ASGITransport(app=gateway_app)

    async def router_handler(request: httpx.Request):
        if request.url.host == "hapi.local":
            if request.url.path == "/fhir/metadata":
                return httpx.Response(200, json={"resourceType": "CapabilityStatement", "fhirVersion": "4.0.1"})
            if request.url.path.startswith("/fhir/ServiceRequest/"):
                if request.method == "PUT":
                    stored[request.url.path] = json.loads(request.content)
                    return httpx.Response(200, json=stored[request.url.path])
                if request.method == "GET" and request.url.path in stored:
                    return httpx.Response(200, json=stored[request.url.path])
            return httpx.Response(404)
        return await app_transport.handle_async_request(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(router_handler)) as http:
        report = await wintehr_client.verify(http, "http://hapi.local/fhir", "http://adapters.local:8170")
    assert report["ok"] is True
    assert len(report["checks"]) == 6
    assert all(c["ok"] for c in report["checks"])

    json_out = tmp_path / "evidence.json"
    md_out = tmp_path / "evidence.md"
    wintehr_client.write_evidence(report, json_out)
    wintehr_client.write_evidence(report, md_out)
    assert json.loads(json_out.read_text())["ok"] is True
    md_text = md_out.read_text()
    assert "# WintEHR verification" in md_text
    assert "hilum-order-sign" in md_text
