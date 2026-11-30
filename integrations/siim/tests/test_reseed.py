# SPDX-License-Identifier: Apache-2.0
import json
import shutil
from datetime import datetime

import httpx
import pytest

from scripts import siim_reseed

KEY = "synthetic-header-for-test"
SENTINEL = "Patient/syn-patient-casea"
R5_KNOWN = "Patient/siimjoe"
LANDMARKS = {
    SENTINEL, "Observation/syn-obs-egfr", "AllergyIntolerance/syn-allergy-contrast",
    "MedicationRequest/syn-medreq-enoxaparin",
}


class MockSIIM:
    def __init__(self, clock, manifest):
        self.clock = clock
        self.refs = set().union(*(manifest["cases"][case]["required_fhir_resources"] for case in "ABCD"))
        self.uids = [study["study_instance_uid"] for study in manifest["studies"] if study["case"] in "ABCD"]
        self.r4 = set()
        self.dicom = set()
        self.r5_ready = True
        self.r4_metadata = []
        self.requests = []
        self.uploaded_studies = set()
        self.write_fhir = True
        self.write_dicom = True
        self.transport = httpx.MockTransport(self.handle)

    def seed(self):
        self.r4.update(self.refs)
        self.dicom.update(self.uids)

    def handle(self, request):
        assert request.headers["apikey"] == KEY
        assert request.headers["cache-control"] == "no-cache"
        path = request.url.path
        uid = request.url.params.get("StudyInstanceUID")
        self.requests.append((request.method, path, uid, self.clock.monotonic()))
        if request.method == "POST":
            if path in {"/fhir-r4", "/fhir-r4/"}:
                bundle = json.loads(request.content)
                refs = [entry["request"]["url"] for entry in bundle["entry"]]
                assert set(refs) <= self.refs and all(entry["request"]["method"] == "PUT" for entry in bundle["entry"])
                if self.write_fhir:
                    self.r4.update(refs)
                return httpx.Response(200, json={
                    "resourceType": "Bundle", "type": "transaction-response",
                    "entry": [{"response": {"status": "200 OK"}} for _ in refs],
                })
            assert path == "/dicomweb/studies"
            assert b"out-of-scope" not in request.content
            self.uploaded_studies.update(uid for uid in self.uids if uid.encode() in request.content)
            if self.write_dicom:
                self.dicom.update(self.uploaded_studies)
            return httpx.Response(200)
        assert request.method == "GET"
        if path == "/fhir-r4/metadata":
            return self.r4_metadata.pop(0) if self.r4_metadata else capability(4)
        if path == "/fhir/metadata":
            return capability(5)
        if path == "/dicomweb/studies":
            assert uid in self.uids and list(request.url.params.keys()) == ["StudyInstanceUID"]
            return httpx.Response(200, json=[dicom_study(uid)] if uid in self.dicom else [])
        if path.startswith("/fhir-r4/"):
            ref = path.removeprefix("/fhir-r4/")
            assert ref in self.refs
            found = ref in self.r4
        else:
            ref = path.removeprefix("/fhir/")
            assert ref in {R5_KNOWN, "Patient/siimsally"}
            found = self.r5_ready
        if not found:
            return httpx.Response(404, text=KEY)
        resource_type, resource_id = ref.split("/")
        return httpx.Response(200, json={"resourceType": resource_type, "id": resource_id})


def capability(major):
    return httpx.Response(200, json={"resourceType": "CapabilityStatement", "fhirVersion": f"{major}.0.1"})


def dicom_study(uid):
    return {"0020000D": {"vr": "UI", "Value": [uid]}}


@pytest.fixture(autouse=True)
def clear_siim_environment(monkeypatch):
    for var in (
        "SIIM_API_KEY", "SIIM_FHIR_BASE", "SIIM_FHIR_R5_BASE", "SIIM_DICOMWEB_BASE",
        "SIIM_R5_KNOWN_RESOURCE",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def root(tmp_path):
    source = siim_reseed.ROOT / "data" / "seed"
    seed = tmp_path / "data" / "seed"
    seed.mkdir(parents=True)
    for name in ("manifest.json", *(f"case-{case}-fhir.json" for case in "abcd")):
        shutil.copyfile(source / name, seed / name)
    return tmp_path


@pytest.fixture
def server(root, clock, monkeypatch):
    monkeypatch.setenv("SIIM_API_KEY", KEY)
    manifest = json.loads((root / "data" / "seed" / "manifest.json").read_bytes())
    cache = root / ".cache" / "dicom-prepared"
    for study in manifest["studies"] + manifest["alternate_studies"]:
        directory = cache / study["path"]
        directory.mkdir(parents=True)
        payload = study["study_instance_uid"] if (
            study["case"] in "ABCD" and "alternate_of" not in study
        ) else "out-of-scope"
        (directory / "synthetic.dcm").write_text(payload)
    return MockSIIM(clock, manifest)


def run(root, clock, transport, *argv, reset_max_wait=siim_reseed.RESET_MAX_WAIT):
    code = siim_reseed.main(
        list(argv), root=root, now=clock.now, clock=clock.monotonic, sleep=clock.sleep,
        limiter=clock.limiter(), transport=transport, reset_max_wait=reset_max_wait,
    )
    return code, json.loads((root / ".siim-reseed-receipt.json").read_bytes())


@pytest.mark.parametrize("env_value", [None, " \t "])
def test_missing_or_blank_key_atomically_replaces_receipt(
    tmp_path, clock, monkeypatch, capsys, env_value,
):
    if env_value is not None:
        monkeypatch.setenv("SIIM_API_KEY", env_value)
        (tmp_path / ".env").write_text(f'SIIM_API_KEY="{KEY}"\n')
    receipt = tmp_path / ".siim-reseed-receipt.json"
    receipt.write_text("previous receipt")
    events = []
    replace, fsync = siim_reseed.os.replace, siim_reseed.os.fsync

    def record_sync(fd):
        events.append("fsync")
        fsync(fd)

    def record_replace(source, dest):
        assert receipt.read_text() == "previous receipt"
        assert source.parent == dest.parent and source != dest
        assert json.loads(source.read_text())["status"] == "SKIPPED_NO_KEY"
        events.append("replace")
        replace(source, dest)

    def unexpected(request):
        pytest.fail("Missing key must not initiate an HTTP request")

    monkeypatch.setattr(siim_reseed.os, "replace", record_replace)
    monkeypatch.setattr(siim_reseed.os, "fsync", record_sync)
    assert run(tmp_path, clock, httpx.MockTransport(unexpected)) == (0, {
        "status": "SKIPPED_NO_KEY", "checked_at": clock.now().isoformat(),
        "reason": "SIIM_API_KEY not configured",
    })
    assert events == ["fsync", "replace"]
    assert not list(tmp_path.glob("..siim-reseed-receipt.json.*"))
    assert KEY not in receipt.read_text() + capsys.readouterr().out


def test_cli_supports_env_and_receipt_path_overrides(root, clock, server, monkeypatch):
    monkeypatch.delenv("SIIM_API_KEY")
    env_file = root / "custom.env"
    env_file.write_text(f'SIIM_API_KEY="{KEY}"\nSIIM_FHIR_BASE=https://mock.invalid/fhir-r4\n')
    destination = root / "custom.json"
    server.seed()
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return server.handle(request)

    code = siim_reseed.main(
        ["--check", "--env-file", str(env_file), "--receipt-path", str(destination)],
        root=root, limiter=clock.limiter(), now=clock.now, transport=httpx.MockTransport(handler),
    )
    assert code == 0
    assert hosts[0] == "mock.invalid"
    assert not (root / ".siim-reseed-receipt.json").exists()
    assert json.loads(destination.read_bytes())["status"] == "OK"
    assert KEY not in destination.read_text()


@pytest.mark.parametrize("check", [False, True])
def test_fully_seeded_manifest_never_posts_and_verifies_r5_separately(root, clock, server, check):
    server.seed()
    code, receipt = run(root, clock, server.transport, *(["--check"] if check else []))
    assert code == 0
    assert receipt["status"] == ("OK" if check else "ALREADY_SEEDED")
    assert server.requests[0][:3] == ("GET", f"/fhir-r4/{SENTINEL}", None)
    assert server.requests[1][:3] == ("GET", "/dicomweb/studies", server.uids[0])
    assert {path.removeprefix("/fhir-r4/") for _, path, _, _ in server.requests if path.startswith("/fhir-r4/")} == server.refs
    assert {uid for _, path, uid, _ in server.requests if path == "/dicomweb/studies"} == set(server.uids)
    assert [path for _, path, _, _ in server.requests if path.startswith("/fhir/")] == [
        "/fhir/metadata", f"/fhir/{R5_KNOWN}",
    ]
    assert all(method == "GET" for method, *_ in server.requests)
    assert receipt["verified"]["r4"]["verified"] == len(server.refs)
    assert receipt["verified"]["dicomweb"]["verified"] == len(server.uids)


@pytest.mark.parametrize("missing", ["sentinel", "r4", "dicom", "r5"])
def test_check_mode_fails_for_each_incomplete_surface_without_posts(root, clock, server, missing):
    server.seed()
    if missing == "sentinel":
        server.r4.remove(SENTINEL)
    elif missing == "r4":
        server.r4.remove("Observation/syn-obs-egfr")
    elif missing == "dicom":
        server.dicom.remove(server.uids[-1])
    else:
        server.r5_ready = False
    code, receipt = run(root, clock, server.transport, "--check")
    assert (code, receipt["status"]) == (1, "NEEDS_RESEED")
    assert all(method == "GET" for method, *_ in server.requests)


@pytest.mark.parametrize("sentinel_present", [False, True])
def test_reseed_rechecks_every_surface_after_fhir_and_stow_writes(root, clock, server, sentinel_present):
    if sentinel_present:
        server.r4.add(SENTINEL)
        server.dicom.add(server.uids[0])
    code, receipt = run(root, clock, server.transport)
    assert (code, receipt["status"]) == (0, "OK")
    assert receipt["counts"] == {"fhir_transactions": 4, "dicom_files": len(server.uids), "stow_batches": 1}
    writes = [i for i, (method, *_rest) in enumerate(server.requests) if method == "POST"]
    assert [server.requests[i][1] for i in writes] == ["/fhir-r4/"] * 4 + ["/dicomweb/studies"]
    independent = server.requests[writes[-1] + 1:]
    assert LANDMARKS <= {
        path.removeprefix("/fhir-r4/") for method, path, _, _ in independent if method == "GET"
    }
    assert {uid for _, path, uid, _ in independent if path == "/dicomweb/studies"} == set(server.uids)
    assert independent[-2][:2] == ("GET", "/fhir/metadata")
    assert independent[-1][:2] == ("GET", f"/fhir/{R5_KNOWN}")
    assert receipt["verified"]["r5"]["resource_ref"] == R5_KNOWN
    assert receipt["verified"]["r5"]["known_resource"] is True
    assert KEY not in json.dumps(receipt)


def test_r5_known_resource_env_override(root, clock, server, monkeypatch):
    monkeypatch.setenv("SIIM_R5_KNOWN_RESOURCE", "Patient/siimsally")
    server.seed()
    code, receipt = run(root, clock, server.transport, "--check")
    assert (code, receipt["status"]) == (0, "OK")
    assert receipt["verified"]["r5"]["resource_ref"] == "Patient/siimsally"
    assert ("GET", "/fhir/Patient/siimsally", None) in [r[:3] for r in server.requests]


def test_accepted_upload_without_qido_readback_does_not_report_success(root, clock, server):
    server.write_dicom = False
    code, receipt = run(root, clock, server.transport)
    assert (code, receipt["status"]) == (1, "VERIFICATION_FAILED")
    assert receipt["verified"]["dicomweb"]["verified"] == 0


def test_invalid_last_bundle_stops_before_any_write(root, clock, server):
    path = root / "data" / "seed" / "case-d-fhir.json"
    bundle = json.loads(path.read_bytes())
    bundle["entry"][-1]["request"]["method"] = "POST"
    path.write_text(json.dumps(bundle))

    code, receipt = run(root, clock, server.transport)
    assert (code, receipt["status"]) == (1, "ERROR")
    assert "exact ResourceType/id" in receipt["reason"]
    assert all(method == "GET" for method, *_ in server.requests)


def test_exact_readback_rejects_wrong_fhir_id_and_unrelated_qido_uid(root, clock, server):
    server.seed()

    def handler(request):
        if request.url.path == "/fhir-r4/Observation/syn-obs-egfr":
            return httpx.Response(200, json={"resourceType": "Observation", "id": "different"})
        if request.url.params.get("StudyInstanceUID") == server.uids[-1]:
            return httpx.Response(200, json=[dicom_study(server.uids[0])])
        return server.handle(request)

    code, receipt = run(root, clock, httpx.MockTransport(handler), "--check")
    assert (code, receipt["status"]) == (1, "NEEDS_RESEED")
    assert receipt["verified"]["r4"]["verified"] == len(server.refs) - 1
    assert receipt["verified"]["dicomweb"]["verified"] == len(server.uids) - 1


def test_cache_falls_back_to_sample_only_when_absent_and_rejects_symlinks(root, clock, server):
    cache = root / ".cache" / "dicom-prepared"
    cache.rename(cache.with_name("unused"))
    sample = root / "data" / "sample-study"
    sample.mkdir()
    (sample / "fixture.dcm").write_text(server.uids[0])
    code, receipt = run(root, clock, server.transport)
    assert (code, receipt["status"]) == (1, "VERIFICATION_FAILED")
    assert receipt["counts"]["dicom_files"] == 1
    assert server.uploaded_studies == {server.uids[0]}

    cache.symlink_to(cache.with_name("unused"), target_is_directory=True)
    server.requests.clear()
    code, receipt = run(root, clock, server.transport)
    assert (code, receipt["status"]) == (1, "ERROR")
    assert all(method == "GET" for method, *_ in server.requests)


@pytest.mark.parametrize(("utc", "wait"), [
    ("2026-07-10T06:57:59+00:00", 0), ("2026-07-10T06:58:00+00:00", 900),
    ("2026-07-10T07:13:00+00:00", 0), ("2026-11-30T08:12:59+00:00", 1),
    ("2026-03-08T06:59:59+00:00", 0), ("2026-03-08T07:00:00+00:00", 780),
])
def test_reset_guard_uses_dst_aware_local_time_and_probes_only_after_wait(root, clock, server, utc, wait):
    clock.origin = datetime.fromisoformat(utc)
    server.seed()
    code, receipt = run(root, clock, server.transport, "--wait-reset")
    assert (code, receipt["status"]) == (0, "ALREADY_SEEDED")
    if wait:
        assert clock.sleeps[0] == wait
        assert server.requests[0] == ("GET", "/fhir-r4/metadata", None, wait)
    else:
        assert server.requests[0] == ("GET", f"/fhir-r4/{SENTINEL}", None, 0)
        assert not any(path == "/fhir-r4/metadata" for _, path, _, _ in server.requests)


@pytest.mark.parametrize("flag", ["--check", "--skip-reset-wait"])
def test_reset_guard_exits_without_requests_when_waiting_is_disabled(root, clock, server, flag):
    clock.origin = datetime.fromisoformat("2026-11-30T08:00:00+00:00")
    code, receipt = run(root, clock, server.transport, flag)
    assert (code, receipt["status"]) == (1, "RESET_WINDOW")
    assert not server.requests and not clock.sleeps


def test_reset_recovery_requires_capability_statement_and_shares_server_cooldown(root, clock, server):
    clock.origin = datetime.fromisoformat("2026-11-30T08:12:59+00:00")
    server.seed()
    server.r4_metadata = [
        httpx.Response(503, headers={"Retry-After": "5"}),
        httpx.Response(200, json={"resourceType": "OperationOutcome"}),
    ]
    code, receipt = run(root, clock, server.transport)
    assert (code, receipt["status"]) == (0, "ALREADY_SEEDED")
    assert [(path, elapsed) for _, path, _, elapsed in server.requests[:4]] == [
        ("/fhir-r4/metadata", 1), ("/fhir-r4/metadata", 6),
        ("/fhir-r4/metadata", 8), (f"/fhir-r4/{SENTINEL}", 8),
    ]


def test_reset_deadline_never_retries_a_long_retry_after(root, clock, server):
    clock.origin = datetime.fromisoformat("2026-11-30T08:12:59+00:00")
    server.r4_metadata = [httpx.Response(503, headers={"Retry-After": "3600"})]
    code, receipt = run(root, clock, server.transport, reset_max_wait=20)
    assert (code, receipt["status"]) == (1, "RESET_TIMEOUT")
    assert server.requests == [("GET", "/fhir-r4/metadata", None, 1)]
    assert clock.monotonic() < 20


def test_reset_probe_timeout_uses_remaining_budget_after_retry_after(root, clock, server):
    clock.origin = datetime.fromisoformat("2026-11-30T08:12:59+00:00")
    server.seed()
    server.r4_metadata = [httpx.Response(503, headers={"Retry-After": "17"})]
    timeouts = []

    def handler(request):
        if request.url.path == "/fhir-r4/metadata":
            timeouts.append(request.extensions["timeout"]["read"])
        return server.handle(request)

    code, receipt = run(root, clock, httpx.MockTransport(handler), reset_max_wait=20)
    assert (code, receipt["status"]) == (0, "ALREADY_SEEDED")
    assert timeouts == [15, 2]
