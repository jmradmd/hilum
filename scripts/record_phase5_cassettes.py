#!/usr/bin/env python3
"""Record Phase 5 on the stack owner's prepared, seeded local live stack.

With Playwright installed in tests/e2e, run HILUM_REPLAY_RECORD=1 python
scripts/record_phase5_cassettes.py. The three model services also need recording
enabled and writable /app/data/replay. Shared bind mounts and separate writable
container bundles are supported. This command drives real synthetic episodes
and incurs live model calls. It never recreates services or sets their mode.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request

from preflight_stage import ROOT, _LOCAL_OPENER, check_replay_manifest, run_preflight

sys.path.insert(0, str(ROOT))
from hilum.llm.jcs import canonicalize
from hilum.llm.replay import _assert_pixel_free, _locked, _publish

REPLAY = ROOT / "data/replay"
PRODUCERS = {"radiologist-agent": 8110, "provider-agent": 8120, "navigator-agent": 8160}


def validate(directory: Path):
    if directory.is_symlink() or any(p.is_symlink() for p in directory.rglob("*")):
        raise ValueError(f"Symlink in recording bundle {directory}")
    count, errors = check_replay_manifest(directory)
    if errors:
        raise ValueError("\n".join(errors))
    manifest = json.loads((directory / "manifest.json").read_bytes())
    indexed = {row["path"] for row in manifest["cassettes"]}
    files = {str(p.relative_to(directory)) for p in (directory / "cassettes").iterdir()}
    marker = directory / "cassettes/.gitkeep"
    if marker.is_file() and marker.stat().st_size == 0:
        files.discard("cassettes/.gitkeep")
    if files != indexed:
        raise ValueError(f"Unindexed or missing cassettes: {sorted(files ^ indexed)}")
    for rel in indexed:
        if not re.fullmatch(r"cassettes/[\w-][\w.-]*\.json", rel, re.ASCII):
            raise ValueError(f"Invalid cassette path {rel}")
        raw = (directory / rel).read_bytes()
        cassette = json.loads(raw)
        _assert_pixel_free(cassette)
        if b"data_b64" in raw or cassette["cassette_name"] != Path(rel).stem or not cassette["exchanges"]:
            raise ValueError(f"Invalid or pixel-bearing cassette {rel}")
        for digest, exchange in cassette["exchanges"].items():
            if digest != exchange["request_sha256"] or not re.fullmatch("[a-f0-9]{64}", digest):
                raise ValueError(f"Invalid request digest in {rel}")
    return manifest, count


def containers():
    found = {}
    for service, port in PRODUCERS.items():
        ids = subprocess.check_output([
            "docker", "ps", "-q", "--filter", f"label=com.docker.compose.service={service}",
            "--filter", f"publish={port}",
        ], text=True).split()
        if len(ids) != 1:
            raise RuntimeError(f"Expected one {service} publishing {port}, found {len(ids)}")
        # Evaluate as the service user. A host flag alone cannot enable the runtime recorder.
        probe = ("import os,sys; sys.exit(0 if os.getenv('HILUM_REPLAY_RECORD') == '1' "
                 "and all(os.access(p, os.W_OK) for p in ('/app/data/replay', "
                 "'/app/data/replay/cassettes')) else 1)")
        if subprocess.run(["docker", "exec", ids[0], "python3", "-c", probe]).returncode:
            raise RuntimeError(f"{service} needs HILUM_REPLAY_RECORD=1 and a writable replay bundle")
        found[service] = ids[0]
    return found


def drive():
    # Use the same viewport state, human confirmations, chart presets and signed A2A
    # event sequences that offline playback must later match.
    e2e = ROOT / "tests/e2e"
    env = os.environ.copy()
    for key in ("VIEWER_URL", "PATIENT_URL", "RELAY_URL", "RAD_AGENT_URL", "PROV_AGENT_URL",
                "PATIENT_GATEWAY_URL", "NAVIGATOR_URL", "HAPI_URL", "ASR_URL", "BRIDGE_URL",
                "ADAPTERS_URL", "OPENPACS_E2E_RUN_DIR", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        env.pop(key, None)
    env.update(AGENT_RUNTIME="native", DEMO_MODE="live", VIEWER_URL="http://localhost:3000",
               CLINICIAN_URL="http://localhost:3100", PATIENT_URL="http://localhost:3200")
    subprocess.run([
        str(e2e / "node_modules/.bin/playwright"), "test", "--no-deps", "--workers=1",
        "--project=agentic-pacs-wire", "--project=chart-dispatch", "--project=wave2",
        "beat4_agentic_pacs_and_wire.spec.ts", "beat2_chart_qa_dispatch.spec.ts",
        "wave2_patient_companion.spec.ts", "wave2_phase6_clinical_handoff.spec.ts",
    ], cwd=e2e, check=True, env=env)
    studies = json.loads((ROOT / "data/seed/manifest.json").read_bytes())["studies"]
    by_accession = {s["accession_number"]: s for s in studies}
    liver = by_accession["SYN-ACC-D002"]
    subprocess.run([sys.executable, "-m", "pytest", "-q", str(ROOT / "tests/pytest/test_chart_grounding_and_dispatch.py"), "-k", "test_human_dispatch_and_judge_branches"], check=True, env=env)
    for text in ("scroll to the liver",):
        req = Request("http://127.0.0.1:8110/r/v1/pacs-agent/turn", method="POST",
                      headers={"Content-Type": "application/json"}, data=json.dumps({
                          "study_instance_uid": liver["study_instance_uid"], "accession": liver["accession_number"],
                          "text": text, "origin": "typed",
                      }).encode())
        with _LOCAL_OPENER.open(req, timeout=60) as response:
            turn = json.load(response)
        if not turn["ok"] or turn["grounding_gate"] != "UNLOCKED" or turn["provenance"]["from_replay"]:
            raise RuntimeError(f"Live PACS failed for {text!r}")
    for accession, text, expect_patient in (
        ("SYN-ACC-A001", "patient has a dvt", True),
        ("SYN-ACC-B001", "patient has an acute saddle PE", False),
        ("SYN-ACC-C001", "patient has an indeterminate right adrenal nodule", False),
    ):
        study = by_accession[accession]
        req = Request("http://127.0.0.1:8110/r/v1/pacs-agent/turn", method="POST",
                      headers={"Content-Type": "application/json"}, data=json.dumps({
                          "study_instance_uid": study["study_instance_uid"], "accession": accession,
                          "text": text, "origin": "typed",
                      }).encode())
        with _LOCAL_OPENER.open(req, timeout=60) as response:
            turn = json.load(response)
        dispatches = [a for a in turn.get("proposed_actions") or [] if a.get("kind") == "dispatch_finding"]
        if (
            not turn.get("ok")
            or turn.get("grounding_gate") != "UNLOCKED"
            or turn.get("provenance", {}).get("from_replay")
            or len(dispatches) != 1
            or dispatches[0].get("human_confirmation_required") is not True
            or dispatches[0].get("notify_provider") is not True
            or dispatches[0].get("notify_patient") is not expect_patient
        ):
            raise RuntimeError(f"Live PACS proactive finding failed for {accession} {text!r}: {turn}")
    case_a = by_accession["SYN-ACC-A001"]
    pop_req = Request("http://127.0.0.1:8110/r/v1/pacs-agent/turn", method="POST",
                      headers={"Content-Type": "application/json"}, data=json.dumps({
                          "study_instance_uid": case_a["study_instance_uid"], "accession": "SYN-ACC-A001",
                          "text": "open right popliteal vein images", "origin": "typed",
                      }).encode())
    with _LOCAL_OPENER.open(pop_req, timeout=60) as response:
        pop_turn = json.load(response)
    pop_frames = (pop_turn.get("cine_plan") or {}).get("frames") or []
    pop_selects = [c for c in pop_turn.get("commands") or [] if c.get("command") == "selectSeries"]
    if (
        not pop_turn.get("ok")
        or pop_turn.get("grounding_gate") != "UNLOCKED"
        or pop_turn.get("provenance", {}).get("from_replay")
        or len(pop_frames) != 104
        or not pop_selects
    ):
        raise RuntimeError(f"Live PACS popliteal cine failed: {pop_turn}")


def recover_import(directory: Path):
    """Finish an interrupted publish using the hash still pinned in the manifest."""
    if (directory / "manifest.json").is_symlink() or (directory / "cassettes").is_symlink():
        raise ValueError("Symlink in recording bundle")
    manifest = json.loads((directory / "manifest.json").read_bytes())
    pinned = {r["path"]: r["sha256"] for r in manifest["cassettes"]}
    for previous in (directory / "cassettes").glob("*.previous"):
        target = previous.with_suffix(".json")
        if previous.is_symlink() or target.is_symlink():
            raise ValueError(f"Symlink in cassette journal {previous}")
        digest = pinned.get(str(target.relative_to(directory)))
        if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() == digest:
            previous.unlink()
        elif hashlib.sha256(previous.read_bytes()).hexdigest() == digest:
            os.replace(previous, target)
        elif digest is None and previous.stat().st_size == 0:
            target.unlink(missing_ok=True)
            previous.unlink()
        else:
            raise ValueError(f"Cannot verify interrupted cassette import for {target.name}")


def collect(directory: Path, sources: list[Path]) -> int:
    # Validate every source before preparing changes, including files absent from the manifest.
    for source in sources:
        validate(source)
    with _locked(directory, fcntl.LOCK_EX):
        recover_import(directory)
        manifest, _ = validate(directory)
        rows = {r["path"]: r for r in manifest["cassettes"]}
        merged = {}
        for root in [directory, *sources]:
            for path in sorted((root / "cassettes").glob("*.json")):
                cassette = json.loads(path.read_bytes())
                rel = str(path.relative_to(root))
                entries = merged.setdefault(rel, {})
                for digest, exchange in cassette["exchanges"].items():
                    if digest in entries and entries[digest] != exchange:
                        raise ValueError(f"Conflicting recorded response in {rel} for {digest}")
                    entries[digest] = exchange
        changed = 0
        for rel, entries in merged.items():
            target = directory / rel
            raw = canonicalize({"cassette_name": target.stem, "exchanges": entries})
            digest = hashlib.sha256(raw).hexdigest()
            if rel in rows and json.loads(target.read_bytes())["exchanges"] == entries:
                continue
            row = rows.get(rel)
            if row is None:
                row = {"path": rel}
                manifest["cassettes"].append(row)
            row.update(status="recorded", sha256=digest)
            # Use ReplayStore's previous-file journal and manifest publication order.
            previous = target.with_suffix(".previous")
            _publish(previous, target.read_bytes() if target.exists() else b"")
            try:
                _publish(target, raw)
                _publish(directory / "manifest.json", canonicalize(manifest))
            except OSError:
                recover_import(directory)
                raise
            previous.unlink()
            changed += 1
        validate(directory)
        return changed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-only", action="store_true", help="check all local assets without contacting any service")
    args = parser.parse_args()
    if args.verify_only:
        _, count = validate(REPLAY)
        print(f"{count} replay assets verified; 0 pixel/data_b64 leaks")
        return
    if os.getenv("HILUM_REPLAY_RECORD") != "1":
        parser.error("set HILUM_REPLAY_RECORD=1 to record live synthetic episodes")
    with _locked(REPLAY, fcntl.LOCK_EX):
        recover_import(REPLAY)
        validate(REPLAY)
    producers = containers()
    # The viewer already authenticates its loopback DICOMweb proxy. Recording never
    # needs a host .env file or the Orthanc password to check the seeded studies.
    report = run_preflight(
        expect_mode="live", orthanc_url="http://127.0.0.1:3000",
        env_map={k: os.environ[k] for k in ("PATIENT_BIND", "PATIENT_DEMO_PIN") if k in os.environ},
    )
    if not report["ok"]:
        raise RuntimeError("\n".join(report["errors"]))
    drive()
    with TemporaryDirectory() as temp:
        sources = []
        for service, container in producers.items():
            dest = Path(temp) / service
            subprocess.run(["docker", "cp", f"{container}:/app/data/replay", str(dest)], check=True)
            sources.append(dest)
        changed = collect(REPLAY, sources)
    print(f"Verified live driver run and replay bundle. Imported {changed} changed cassette files.")


if __name__ == "__main__":
    main()
