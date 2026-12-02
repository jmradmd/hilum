import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml


def load_script(repo_root: Path, name: str):
    path = repo_root / "scripts" / f"{name}.py"
    if not path.is_file():
        raise FileNotFoundError(f"Missing script: {path}")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_check_anti_stub_space_and_comma_paths_and_wave0b_branch(repo_root: Path):
    script = repo_root / "scripts" / "check_anti_stub.py"
    space_res = subprocess.run(
        [sys.executable, "-B", str(script), "--paths", "hilum/llm", "openpacs/asr", "--json"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert space_res.returncode == 0, space_res.stderr
    space_payload = json.loads(space_res.stdout)
    assert space_payload["scanned"] > 0 and space_payload["violations"] == []

    comma_res = subprocess.run(
        [sys.executable, "-B", str(script), "--paths", "hilum/llm,openpacs/asr", "--json"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert comma_res.returncode == 0, comma_res.stderr
    assert json.loads(comma_res.stdout)["scanned"] == space_payload["scanned"]

    w0b_res = subprocess.run(
        [sys.executable, "-B", str(script), "--branch", "wt/w0b-llm", "--json"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert w0b_res.returncode == 0, w0b_res.stderr
    w0b_payload = json.loads(w0b_res.stdout)
    assert w0b_payload["scanned"] >= 10, f"Expected wt/w0b-llm owned files scanned, got {w0b_payload}"

    skips_res = subprocess.run(
        [sys.executable, "-B", str(script), "--paths", "tests", "--check-skips", "--json"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert skips_res.returncode == 0, skips_res.stderr
    skips_payload = json.loads(skips_res.stdout)
    assert skips_payload["scanned"] >= 10 and skips_payload["violations"] == []

    checker = load_script(repo_root, "check_anti_stub")
    skip_hits = checker.scan_python_source(
        "import pytest\n@pytest.mark.skip(reason='bad')\ndef test_s():\n    assert True\n",
        path="tests/test_sample.py",
        check_skips=True,
    )
    assert any("pytest-skip" in hit for hit in skip_hits)
    xfail_hits = checker.scan_python_source(
        "import pytest\n@pytest.mark.xfail\ndef test_x():\n    assert False\n",
        path="hilum/relay/tests/test_sample.py",
        check_skips=True,
    )
    assert any("pytest-skip" in hit for hit in xfail_hits)
    assert checker.scan_python_source(
        "from unittest.mock import MagicMock\ndef helper():\n    pass\n",
        path="tests/test_sample.py",
        check_skips=True,
    ) == []


def test_check_anti_stub_verifies_all_69_openapi_routes_and_http_methods(repo_root: Path):
    checker = load_script(repo_root, "check_anti_stub")
    total_paths = sum(len(routes) for routes in checker.ROUTES.values())
    assert total_paths == 69, f"Expected all 69 FastAPI paths across 5 services, got {total_paths}"

    errors, checked = checker.scan_openapi()
    assert checked == ["relay", "radiologist", "provider", "patient", "navigator"]
    assert errors == []

    rad_paths = {p: {m.lower(): {} for m in verbs} for p, verbs in checker.ROUTES["radiologist"].items()}
    missing_turn = dict(rad_paths)
    missing_turn.pop("/r/v1/pacs-agent/turn")
    assert any("/r/v1/pacs-agent/turn" in err for err in checker.check_openapi_routes("radiologist", missing_turn))

    wrong_verb = dict(rad_paths)
    wrong_verb["/r/v1/threads/{thread_id}/communication-summary"] = {"get": {}}
    assert any(
        "/r/v1/threads/{thread_id}/communication-summary" in err and "POST" in err
        for err in checker.check_openapi_routes("radiologist", wrong_verb)
    )


def test_seed_sample_verifies_all_four_cases_and_blocks_3a_variant_leak(repo_root: Path, monkeypatch):
    monkeypatch.syspath_prepend(str(repo_root / "scripts"))
    seed_mod = load_script(repo_root, "seed_sample")

    seen_urls: list[str] = []
    deleted_urls: list[str] = []
    stale_case_a = [
        {"resource": {"resourceType": "ServiceRequest", "id": "syn-sr-duplex", "intent": "order"}},
        {"resource": {"resourceType": "ServiceRequest", "id": "1401", "intent": "proposal"}},
        {"resource": {"resourceType": "ServiceRequest", "id": "1402", "intent": "order"}},
    ]

    def fake_fhir_request(url: str, data: bytes | None = None, *, timeout: int = 30) -> dict:
        seen_urls.append(url)
        if url.endswith("/metadata"):
            return {"resourceType": "CapabilityStatement"}
        if data is not None:
            bundle = json.loads(data.decode("utf-8"))
            return {
                "resourceType": "Bundle",
                "type": "transaction-response",
                "entry": [{"response": {"status": "200 OK"}} for _ in bundle["entry"]],
            }
        if "/ServiceRequest?subject=Patient/syn-patient-casea" in url:
            entries = list(stale_case_a)
            stale_case_a.clear()
            return {"resourceType": "Bundle", "entry": entries}
        if "/ServiceRequest?subject=Patient/syn-patient-case" in url:
            return {"resourceType": "Bundle", "entry": []}
        if url.endswith(("/DiagnosticReport/syn-dr-d-outside-onc", "/DocumentReference/syn-doc-d-outside-onc")):
            raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=io.BytesIO(b"{}"))
        parts = url.rsplit("/", 2)
        rtype, rid = parts[-2], parts[-1]
        payload = {"resourceType": rtype, "id": rid}
        if rid == "syn-medreq-enoxaparin":
            payload["status"] = "stopped"
        return payload

    def fake_fhir_delete(url: str, *, timeout: int = 15) -> bool:
        deleted_urls.append(url)
        return True

    monkeypatch.setattr(seed_mod, "fhir_request", fake_fhir_request)
    monkeypatch.setattr(seed_mod, "fhir_delete", fake_fhir_delete)
    seed_mod.seed_fhir({"WINTEHR_FHIR_BASE": "http://127.0.0.1:8888/fhir"}, require_hapi=True)
    assert [u.rsplit("/", 1)[-1] for u in deleted_urls] == ["1402", "1401"]

    for expected_suffix in (
        "/Patient/syn-patient-casea",
        "/MedicationRequest/syn-medreq-enoxaparin",
        "/Observation/syn-obs-b-patient-location",
        "/AllergyIntolerance/syn-allergy-c-contrast",
        "/PractitionerRole/syn-pr-role-d-onc",
        "/DiagnosticReport/syn-dr-d-outside-onc",
        "/DocumentReference/syn-doc-d-outside-onc",
    ):
        assert any(u.endswith(expected_suffix) for u in seen_urls), f"Missing FHIR check for {expected_suffix}"

    # If either 3A outside resource was accidentally seeded into HAPI, seed_fhir must fail closed.
    for leaked_suffix, leaked_rtype, leaked_id in (
        ("/DiagnosticReport/syn-dr-d-outside-onc", "DiagnosticReport", "syn-dr-d-outside-onc"),
        ("/DocumentReference/syn-doc-d-outside-onc", "DocumentReference", "syn-doc-d-outside-onc"),
    ):
        def leaked_fhir_request(url: str, data: bytes | None = None, *, timeout: int = 30) -> dict:
            if url.endswith(leaked_suffix):
                return {"resourceType": leaked_rtype, "id": leaked_id}
            return fake_fhir_request(url, data, timeout=timeout)

        monkeypatch.setattr(seed_mod, "fhir_request", leaked_fhir_request)
        with pytest.raises(ValueError, match=leaked_id):
            seed_mod.seed_fhir({"WINTEHR_FHIR_BASE": "http://127.0.0.1:8888/fhir"}, require_hapi=True)


def test_makefile_up_v2_never_mutates_emr_postgres_and_ci_runs_full_gates(repo_root: Path):
    makefile = (repo_root / "Makefile").read_text(encoding="utf-8")
    assert "emr-postgres" not in makefile
    assert "UPDATE external_services.services" not in makefile
    assert "-rs" in makefile
    assert "check-gates:" in makefile
    assert "preflight:" in makefile

    ci = yaml.safe_load((repo_root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    steps = ci["jobs"]["verify"]["steps"]
    run_blocks = "\n".join(s.get("run", "") for s in steps)
    assert "scripts/check_anti_stub.py --paths hilum openpacs apps integrations scripts config tests" in run_blocks
    assert "gitleaks dir ." in run_blocks
    assert "pytest -q -rs" in run_blocks
    for pkg in ("openpacs/extension", "apps/clinician", "apps/patient", "hilum/sdk/ts"):
        assert pkg in run_blocks, f"Missing CI JS/TS verification for {pkg}"
    unconditional_anti_stub = [
        s for s in steps if "scripts/check_anti_stub.py --paths" in s.get("run", "") and "if" not in s
    ]
    assert unconditional_anti_stub, "Expected unconditional check_anti_stub.py --paths step in ci.yml"


def test_preflight_stage_enforces_chaos_mode_origin_pin_threads_and_timer_freshness(
    repo_root: Path, tmp_path: Path
):
    preflight = load_script(repo_root, "preflight_stage")

    # Build a valid temporary replay dir to validate manifest hash checks deterministically.
    replay_dir = tmp_path / "replay"
    (replay_dir / "cassettes").mkdir(parents=True)
    cassette_bytes = b'{"cassette_name":"sample","exchanges":{}}\n'
    (replay_dir / "cassettes" / "sample.json").write_bytes(cassette_bytes)
    manifest = {
        "version": "1.0.0",
        "cassettes": [
            {
                "path": "cassettes/sample.json",
                "sha256": hashlib.sha256(cassette_bytes).hexdigest(),
                "status": "recorded",
            }
        ],
        "wav": [],
    }
    (replay_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    seed_manifest = json.loads((repo_root / "data" / "seed" / "manifest.json").read_text(encoding="utf-8"))
    required_uids = [s["study_instance_uid"] for s in seed_manifest["studies"]]
    fresh_iso = datetime.now(timezone.utc).isoformat()

    def make_transport(*, mode="live", chaos=False, threads=None, leak_3a=False, health_style="ok"):
        seen: list[str] = []

        def transport(method: str, url: str, headers: dict | None = None, body: bytes | None = None):
            assert "siim.org" not in url, f"Preflight must NEVER contact SIIM: {url}"
            seen.append(f"{method} {url}")
            if url.endswith("/v1/demo/chaos"):
                return 200, {"llm_chaos_offline": chaos}
            if url.endswith("/v1/demo/mode"):
                return 200, {"mode": mode}
            if url.endswith("/v1/audit/verify"):
                return 200, {"ok": True, "length": 42}
            if url.endswith("/healthz"):
                health = {"ok": True, "demo_mode": mode} if health_style == "ok" else {"status": "ok", "demo_mode": mode}
                if ":8140/" not in url:
                    health["agent_runtime"] = "replay" if mode == "replay" else "native"
                return 200, health
            if url.endswith("/r/v1/models"):
                return 200, [
                    {
                        "provider": "openai",
                        "model": "gpt-6.2-sol",
                        "selected": True,
                        "mode": mode,
                        "from_replay": mode == "replay",
                    }
                ]
            if url.endswith("/v1/dev/login"):
                return 200, {"access_token": "tok-demo"}
            if "/v1/threads/" in url and url.endswith("/messages"):
                tid = url.split("/v1/threads/")[1].split("/")[0]
                msgs = next((t.get("_messages", []) for t in (threads or []) if t["thread_id"] == tid), [])
                return 200, {"messages": msgs}
            if url.endswith("/v1/threads"):
                clean = [{k: v for k, v in t.items() if k != "_messages"} for t in (threads or [])]
                return 200, {"threads": clean}
            if ":8042/dicom-web/studies" in url or ":3000/dicom-web/studies" in url:
                return 200, [{"0020000D": {"Value": [uid]}} for uid in required_uids]
            if url.endswith("/fhir/metadata"):
                return 200, {"resourceType": "CapabilityStatement"}
            if url.endswith(("/DiagnosticReport/syn-dr-d-outside-onc", "/DocumentReference/syn-doc-d-outside-onc")):
                rtype, rid = url.rsplit("/", 2)[-2:]
                return (200, {"resourceType": rtype, "id": rid}) if leak_3a else (404, {})
            if "/fhir/" in url:
                rtype, rid = url.rsplit("/", 2)[-2:]
                return 200, {"resourceType": rtype, "id": rid}
            return 200, {"ok": True}

        return transport, seen

    transport, _ = make_transport(mode="live")
    secret_pin = "SUPER-SECRET-PIN-9988"
    report = preflight.run_preflight(
        expect_mode="live",
        stage_url="http://localhost:3100/stage",
        env_map={"PATIENT_BIND": "0.0.0.0", "PATIENT_DEMO_PIN": secret_pin, "ORTHANC_ADMIN_PASSWORD": "pw"},
        replay_dir=replay_dir,
        seed_manifest_path=repo_root / "data" / "seed" / "manifest.json",
        transport=transport,
    )
    assert report["ok"] is True, report
    serialized = json.dumps(report)
    assert secret_pin not in serialized and "pw" not in serialized
    assert report["env_posture"]["patient_demo_pin"] == "set"

    for expected_mode, other_mode in (("live", "replay"), ("replay", "live")):
        for style in ("ok", "status"):
            healthy, seen = make_transport(mode=expected_mode, health_style=style)
            def check(tx):
                return preflight.run_preflight(expect_mode=expected_mode, env_map={}, replay_dir=replay_dir, transport=tx)

            assert check(healthy)["ok"]
            for port in (8110, 8120, 8160, 8140):
                url = f"http://127.0.0.1:{port}/healthz"
                assert f"GET {url}" in seen
                mismatches = {
                    ("ok" if style == "ok" else "status"): (False if style == "ok" else "down"),
                    "demo_mode": other_mode,
                }
                if port != 8140:
                    mismatches["agent_runtime"] = "native" if expected_mode == "replay" else "replay"
                for field, value in mismatches.items():
                    def mixed(method, target, headers, body):
                        status, payload = healthy(method, target, headers, body)
                        return (status, {**payload, field: value}) if target == url else (status, payload)

                    bad = check(mixed)
                    assert not bad["ok"]
                    assert len(bad["errors"]) == 1
                    assert all(part in bad["errors"][0] for part in (url, expected_mode, field, str(value)))

    def rad_unreachable(method, url, headers, body):
        if ":8110/" in url:
            raise ConnectionRefusedError("connection refused")
        return transport(method, url, headers, body)

    unavailable = preflight.run_preflight(env_map={}, replay_dir=replay_dir, transport=rad_unreachable)
    assert not unavailable["ok"]
    for path in ("/healthz", "/r/v1/models"):
        assert any(f"http://127.0.0.1:8110{path}" in error and "live" in error for error in unavailable["errors"])

    # B11: PATIENT_BIND=0.0.0.0 without PATIENT_DEMO_PIN must fail closed.
    bad_pin = preflight.run_preflight(
        expect_mode="live",
        stage_url="http://localhost:3100/stage",
        env_map={"PATIENT_BIND": "0.0.0.0", "ORTHANC_ADMIN_PASSWORD": "pw"},
        replay_dir=replay_dir,
        seed_manifest_path=repo_root / "data" / "seed" / "manifest.json",
        transport=transport,
    )
    assert bad_pin["ok"] is False and any("PATIENT_DEMO_PIN" in e for e in bad_pin["errors"])

    # N8: Non-localhost plain HTTP origin breaks WebCrypto Ed25519 verification.
    bad_origin = preflight.run_preflight(
        expect_mode="live",
        stage_url="http://192.168.1.25:3100/stage",
        env_map={"PATIENT_BIND": "127.0.0.1", "ORTHANC_ADMIN_PASSWORD": "pw"},
        replay_dir=replay_dir,
        seed_manifest_path=repo_root / "data" / "seed" / "manifest.json",
        transport=transport,
    )
    assert bad_origin["ok"] is False and any("localhost" in e for e in bad_origin["errors"])

    # N4: Persisted llm_chaos_offline=True fails preflight.
    chaos_tx, _ = make_transport(mode="live", chaos=True)
    bad_chaos = preflight.run_preflight(
        expect_mode="live",
        stage_url="http://localhost:3100/stage",
        env_map={"PATIENT_BIND": "127.0.0.1", "ORTHANC_ADMIN_PASSWORD": "pw"},
        replay_dir=replay_dir,
        seed_manifest_path=repo_root / "data" / "seed" / "manifest.json",
        transport=chaos_tx,
    )
    assert bad_chaos["ok"] is False and any("llm_chaos_offline" in e for e in bad_chaos["errors"])

    # N1 + B6: Stray patient participant on Case C and stale Cat 2 Case D thread (>120s old -> PT3M risk).
    stale_iso = (datetime.now(timezone.utc) - timedelta(seconds=200)).isoformat()
    dirty_threads = [
        {
            "thread_id": "tid-n1-orphan",
            "accession": "SYN-ACC-C001",
            "category": 3,
            "state": "OPEN",
            "created_at": fresh_iso,
            "participants": [{"role": "patient", "participant_id": "pat-c"}],
            "_messages": [],
        },
        {
            "thread_id": "tid-stale-d",
            "accession": "SYN-ACC-D002",
            "category": 2,
            "state": "OPEN",
            "created_at": stale_iso,
            "participants": [{"role": "radiologist", "participant_id": "demo-radiologist"}],
            "_messages": [{"type": "finding", "message_id": "m1"}],
        },
    ]
    dirty_tx, _ = make_transport(mode="live", threads=dirty_threads)
    bad_threads = preflight.run_preflight(
        expect_mode="live",
        stage_url="http://localhost:3100/stage",
        env_map={"PATIENT_BIND": "127.0.0.1", "ORTHANC_ADMIN_PASSWORD": "pw"},
        replay_dir=replay_dir,
        seed_manifest_path=repo_root / "data" / "seed" / "manifest.json",
        transport=dirty_tx,
    )
    assert bad_threads["ok"] is False
    assert any("tid-n1-orphan" in e for e in bad_threads["errors"])
    assert any("tid-stale-d" in e and "Reset" in e for e in bad_threads["errors"])

    # Tampered replay cassette hash fails preflight.
    (replay_dir / "cassettes" / "sample.json").write_bytes(b'{"tampered":true}')
    bad_replay = preflight.run_preflight(
        expect_mode="live",
        stage_url="http://localhost:3100/stage",
        env_map={"PATIENT_BIND": "127.0.0.1", "ORTHANC_ADMIN_PASSWORD": "pw"},
        replay_dir=replay_dir,
        seed_manifest_path=repo_root / "data" / "seed" / "manifest.json",
        transport=transport,
    )
    assert bad_replay["ok"] is False and any("manifest" in e.lower() or "sha256" in e.lower() for e in bad_replay["errors"])


def test_stage4b_preflight_fail_closed_auth_envelope_docref_loopback_and_no_redirect(
    repo_root: Path, tmp_path: Path, monkeypatch
):
    preflight = load_script(repo_root, "preflight_stage")

    # 1. Loopback IPv4/IPv6 stage origins are WebCrypto-safe and accepted.
    assert preflight.check_stage_origin("http://127.0.0.1:3100/stage") == []
    assert preflight.check_stage_origin("http://[::1]:3100/stage") == []
    assert preflight.check_stage_origin("http://192.168.1.25:3100/stage") != []

    # 2. Explicit env_map must not touch load_dotenv_presence on disk.
    monkeypatch.setattr(
        preflight,
        "load_dotenv_presence",
        lambda _p: (_ for _ in ()).throw(AssertionError("dotenv must not be read when env_map is provided")),
    )

    replay_dir = tmp_path / "replay"
    (replay_dir / "cassettes").mkdir(parents=True)
    cassette_bytes = b'{"cassette_name":"sample","exchanges":{}}\n'
    (replay_dir / "cassettes" / "sample.json").write_bytes(cassette_bytes)
    (replay_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "cassettes": [
                    {
                        "path": "cassettes/sample.json",
                        "sha256": hashlib.sha256(cassette_bytes).hexdigest(),
                        "status": "recorded",
                    }
                ],
                "wav": [],
            }
        ),
        encoding="utf-8",
    )

    seed_manifest = json.loads((repo_root / "data" / "seed" / "manifest.json").read_text(encoding="utf-8"))
    required_uids = [s["study_instance_uid"] for s in seed_manifest["studies"]]
    fresh_iso = datetime.now(timezone.utc).isoformat()

    def make_tx(*, login_status=200, threads_status=200, wrapped_finding=True, leak_docref=False):
        def tx(method: str, url: str, headers: dict | None = None, body: bytes | None = None):
            if url.endswith("/v1/dev/login"):
                return login_status, ({"access_token": "tok"} if login_status == 200 else {"detail": "unauthorized"})
            if url.endswith("/v1/demo/chaos"):
                return 200, {"llm_chaos_offline": False}
            if url.endswith("/v1/demo/mode"):
                return 200, {"mode": "live"}
            if url.endswith("/v1/audit/verify"):
                return 200, {"ok": True, "length": 10}
            if url.endswith("/healthz"):
                return 200, {"status": "ok", "demo_mode": "live", "agent_runtime": "native"}
            if url.endswith("/r/v1/models"):
                return 200, {"models": [{"provider": "openai", "model": "gpt-6.2-sol", "selected": True, "mode": "live", "from_replay": False}]}
            if url.endswith("/v1/threads"):
                if threads_status != 200:
                    return threads_status, {"detail": "forbidden"}
                return 200, {
                    "threads": [
                        {
                            "thread_id": "tid-wrapped",
                            "accession": "SYN-ACC-B001",
                            "category": 1,
                            "state": "OPEN",
                            "created_at": fresh_iso,
                            "participants": [{"role": "radiologist", "participant_id": "demo-radiologist"}],
                        }
                    ]
                }
            if "/v1/threads/tid-wrapped/messages" in url:
                msg = {"envelope": {"type": "finding", "message_id": "m1"}} if wrapped_finding else {"envelope": {"type": "status"}}
                return 200, {"messages": [msg]}
            if ":8042/dicom-web/studies" in url:
                return 200, [{"0020000D": {"Value": []}}, *[{"0020000D": {"Value": [uid]}} for uid in required_uids]]
            if url.endswith("/fhir/metadata"):
                return 200, {"resourceType": "CapabilityStatement"}
            if url.endswith("/DiagnosticReport/syn-dr-d-outside-onc"):
                return 404, {}
            if url.endswith("/DocumentReference/syn-doc-d-outside-onc"):
                return (200, {"resourceType": "DocumentReference", "id": "syn-doc-d-outside-onc"}) if leak_docref else (404, {})
            if "/fhir/" in url:
                rtype, rid = url.rsplit("/", 2)[-2:]
                return 200, {"resourceType": rtype, "id": rid}
            return 200, {"ok": True}

        return tx

    # Relay-wrapped {"envelope": {"type": "finding"}} passes cleanly (and empty QIDO Value:[] does not crash).
    ok_res = preflight.run_preflight(
        expect_mode="live",
        stage_url="http://127.0.0.1:3100/stage",
        env_map={"PATIENT_BIND": "127.0.0.1", "ORTHANC_ADMIN_PASSWORD": "pw"},
        replay_dir=replay_dir,
        seed_manifest_path=repo_root / "data" / "seed" / "manifest.json",
        transport=make_tx(),
    )
    assert ok_res["ok"] is True, ok_res

    # Non-200 login or /v1/threads must fail closed instead of pretending 0 open threads.
    bad_auth = preflight.run_preflight(
        expect_mode="live",
        stage_url="http://localhost:3100/stage",
        env_map={"PATIENT_BIND": "127.0.0.1", "ORTHANC_ADMIN_PASSWORD": "pw"},
        replay_dir=replay_dir,
        seed_manifest_path=repo_root / "data" / "seed" / "manifest.json",
        transport=make_tx(login_status=401, threads_status=401),
    )
    assert bad_auth["ok"] is False
    assert any("/v1/dev/login" in e or "/v1/threads" in e for e in bad_auth["errors"])

    # DocumentReference/syn-doc-d-outside-onc leak into HAPI must fail closed.
    bad_docref = preflight.run_preflight(
        expect_mode="live",
        stage_url="http://localhost:3100/stage",
        env_map={"PATIENT_BIND": "127.0.0.1", "ORTHANC_ADMIN_PASSWORD": "pw"},
        replay_dir=replay_dir,
        seed_manifest_path=repo_root / "data" / "seed" / "manifest.json",
        transport=make_tx(leak_docref=True),
    )
    assert bad_docref["ok"] is False and any("syn-doc-d-outside-onc" in e for e in bad_docref["errors"])

    # default_transport must never follow HTTP 302 redirects (protecting Basic auth headers).
    import http.server
    import threading

    class RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "http://evil.example.test/steal")
            self.end_headers()

        def log_message(self, *_args):
            return

    srv = http.server.HTTPServer(("127.0.0.1", 0), RedirectHandler)
    th = threading.Thread(target=srv.handle_request, daemon=True)
    th.start()
    try:
        st_code, _ = preflight.default_transport(
            "GET",
            f"http://127.0.0.1:{srv.server_port}/dicom-web/studies",
            {"Authorization": "Basic secret"},
            None,
        )
        assert st_code == 302
    finally:
        srv.server_close()


def test_stage4b_ci_node22_numpy_and_e2e_agent_runtime_precedence(repo_root: Path):
    ci_raw = (repo_root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "node-version: '22'" in ci_raw
    assert "python3 -m pip install . av numpy python-multipart" in ci_raw

    helpers_ts = (repo_root / "tests" / "e2e" / "helpers.ts").read_text(encoding="utf-8")
    assert "AGENT_RUNTIME" in helpers_ts
