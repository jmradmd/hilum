#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Read-only pre-flight gate for stage rehearsals and RSNA live finals.

Verifies local stack posture without touching SIIM or printing secret/PIN values:
- Stage URL uses localhost or HTTPS so WebCrypto Ed25519 verification is available.
- PATIENT_BIND=0.0.0.0 requires PATIENT_DEMO_PIN (reports set/unset only).
- Replay manifest SHA-256 hashes match all recorded cassettes/WAVs and strip pixel base64.
- Relay chaos circuit-breaker is off, demo mode matches --expect-mode, and audit chain verifies.
- Radiologist model catalog matches expected mode and from_replay posture.
- Active threads have no stray patient participants on clinical-only Cases B/C/D, no missing
  finding roots, and no stale open Category 2 threads approaching the PT3M escalation timer.
- Local Orthanc has all 6 required demo studies and local WintEHR HAPI serves Cases A-D while
  keeping Scenario 3A's outside report isolated (HTTP 404).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
CLINICAL_ONLY_ACCESSIONS = {"SYN-ACC-B001", "SYN-ACC-C001", "SYN-ACC-D002"}
CAT2_STAGE_ACCESSIONS = {"SYN-ACC-A001", "SYN-ACC-D002"}
HAPI_LANDMARKS = (
    ("Patient", "syn-patient-casea"),
    ("Patient", "syn-patient-caseb"),
    ("Patient", "syn-patient-casec"),
    ("Patient", "syn-patient-cased"),
)
OUTSIDE_VARIANT_REF = ("DiagnosticReport", "syn-dr-d-outside-onc")

Transport = Callable[[str, str, dict[str, str] | None, bytes | None], tuple[int, object]]


def load_dotenv_presence(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        val = val.strip()
        if "#" in val and not (val.startswith('"') or val.startswith("'")):
            val = val.split("#", 1)[0].strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key.strip()] = val
    return values


def default_transport(
    method: str, url: str, headers: dict[str, str] | None = None, body: bytes | None = None
) -> tuple[int, object]:
    if "siim.org" in url.lower():
        raise ValueError("preflight_stage refuses any outbound SIIM request")
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read() if exc.fp is not None else b""
        status = exc.code
    if not raw:
        return status, {}
    try:
        return status, json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return status, {"raw_length": len(raw)}


def check_stage_origin(stage_url: str) -> list[str]:
    parsed = urllib.parse.urlsplit(stage_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https":
        return []
    if parsed.scheme == "http" and host == "localhost":
        return []
    return [
        f"Stage URL '{stage_url}' must use 'http://localhost:...' or HTTPS so browser WebCrypto "
        "Ed25519 verification works on /stage (localhost only)."
    ]


def check_env_posture(env_map: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    errors: list[str] = []
    patient_bind = (env_map.get("PATIENT_BIND") or "127.0.0.1").strip()
    pin_set = bool((env_map.get("PATIENT_DEMO_PIN") or "").strip())
    posture = {
        "patient_bind": "loopback" if patient_bind in {"127.0.0.1", "localhost", "::1"} else "lan_opt_in",
        "patient_demo_pin": "set" if pin_set else "unset",
        "openai_api_key": "set" if bool((env_map.get("OPENAI_API_KEY") or "").strip()) else "unset",
        "anthropic_api_key": "set" if bool((env_map.get("ANTHROPIC_API_KEY") or "").strip()) else "unset",
    }
    if posture["patient_bind"] != "loopback" and not pin_set:
        errors.append(
            "PATIENT_BIND is non-loopback without PATIENT_DEMO_PIN set; set PATIENT_BIND=127.0.0.1 "
            "or configure PATIENT_DEMO_PIN for hotspot QR sessions."
        )
    return posture, errors


def check_replay_manifest(replay_dir: Path) -> tuple[int, list[str]]:
    errors: list[str] = []
    manifest_path = replay_dir / "manifest.json"
    if not manifest_path.is_file():
        return 0, [f"Missing replay manifest at {manifest_path}"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return 0, [f"Invalid JSON in replay manifest: {exc}"]

    checked = 0
    for section in ("cassettes", "wav"):
        for entry in manifest.get(section, []):
            if section == "cassettes" and entry.get("status") == "pending":
                continue
            rel = entry.get("path", "")
            expected = entry.get("sha256", "")
            asset = replay_dir / rel
            if not rel or not asset.is_file():
                errors.append(f"Replay manifest missing file on disk: {rel}")
                continue
            data = asset.read_bytes()
            actual = hashlib.sha256(data).hexdigest()
            if actual != expected:
                errors.append(f"Replay manifest sha256 mismatch for {rel}: expected {expected[:12]}, got {actual[:12]}")
            if section == "cassettes":
                text = data.decode("utf-8", errors="replace")
                if '"data_b64"' in text or "data:image/" in text:
                    errors.append(f"Replay cassette {rel} contains unstripped pixel payload")
            checked += 1
    return checked, errors


def _parse_iso(ts: object) -> datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    val = ts.strip()
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(val)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def run_preflight(
    *,
    expect_mode: str = "live",
    stage_url: str = "http://localhost:3100/stage",
    relay_url: str = "http://127.0.0.1:8100",
    rad_url: str = "http://127.0.0.1:8110",
    orthanc_url: str = "http://127.0.0.1:8042",
    fhir_base: str = "http://127.0.0.1:8888/fhir",
    env_map: dict[str, str] | None = None,
    replay_dir: Path | None = None,
    seed_manifest_path: Path | None = None,
    max_open_thread_age_s: int = 120,
    offline_only: bool = False,
    reset_chaos: bool = False,
    warm_models: bool = False,
    lock_file: Path | None = None,
    transport: Transport | None = None,
) -> dict[str, object]:
    effective_env = dict(load_dotenv_presence(ROOT / ".env"))
    for k, v in os.environ.items():
        if k in {"PATIENT_BIND", "PATIENT_DEMO_PIN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ORTHANC_ADMIN_PASSWORD", "ORTHANC_USERNAME"}:
            effective_env[k] = v
    if env_map is not None:
        effective_env = dict(env_map)

    errors: list[str] = []
    errors.extend(check_stage_origin(stage_url))
    posture, env_errors = check_env_posture(effective_env)
    errors.extend(env_errors)

    checked_assets, replay_errors = check_replay_manifest(replay_dir or (ROOT / "data" / "replay"))
    errors.extend(replay_errors)

    checks: dict[str, object] = {
        "replay_assets_verified": checked_assets,
    }
    if offline_only:
        return {"ok": not errors, "expect_mode": expect_mode, "env_posture": posture, "checks": checks, "errors": errors}

    tx = transport or default_transport
    relay = relay_url.rstrip("/")
    rad = rad_url.rstrip("/")
    orthanc = orthanc_url.rstrip("/")
    fhir = fhir_base.rstrip("/")

    # Obtain demo clinician token for read-only thread inspection (and optional --reset-chaos).
    token = ""
    login_body = json.dumps({"role": "radiologist", "participant_id": "demo-radiologist"}).encode("utf-8")
    st_login, login_res = tx("POST", f"{relay}/v1/dev/login", {"Content-Type": "application/json"}, login_body)
    if st_login == 200 and isinstance(login_res, dict):
        token = str(login_res.get("access_token") or login_res.get("token") or "")
    auth_headers = {"Authorization": f"Bearer {token}"} if token else {}

    if reset_chaos and token:
        tx(
            "POST",
            f"{relay}/v1/demo/chaos",
            {**auth_headers, "Content-Type": "application/json"},
            b'{"llm_chaos_offline": false}',
        )

    st_chaos, chaos_res = tx("GET", f"{relay}/v1/demo/chaos", auth_headers, None)
    chaos_off = st_chaos == 200 and isinstance(chaos_res, dict) and chaos_res.get("llm_chaos_offline") is False
    checks["chaos_offline_clear"] = chaos_off
    if not chaos_off:
        errors.append(f"Relay /v1/demo/chaos reported llm_chaos_offline!=False (HTTP {st_chaos}: {chaos_res})")

    st_mode, mode_res = tx("GET", f"{relay}/v1/demo/mode", auth_headers, None)
    actual_mode = (mode_res.get("demo_mode") or mode_res.get("mode")) if isinstance(mode_res, dict) else None
    checks["relay_demo_mode"] = actual_mode
    if st_mode != 200 or actual_mode != expect_mode:
        errors.append(f"Relay /v1/demo/mode expected '{expect_mode}', got '{actual_mode}' (HTTP {st_mode})")

    st_audit, audit_res = tx("GET", f"{relay}/v1/audit/verify", None, None)
    audit_ok = st_audit == 200 and isinstance(audit_res, dict) and audit_res.get("ok") is True
    checks["audit_chain_ok"] = audit_ok
    if not audit_ok:
        errors.append(f"Relay /v1/audit/verify failed (HTTP {st_audit})")

    st_models, models_res = tx("GET", f"{rad}/r/v1/models", None, None)
    rows = models_res if isinstance(models_res, list) else (models_res.get("models", []) if isinstance(models_res, dict) else [])
    selected = next((m for m in rows if isinstance(m, dict) and m.get("selected")), None)
    checks["selected_model"] = (
        {"provider": selected.get("provider"), "model": selected.get("model"), "mode": selected.get("mode")}
        if selected else None
    )
    if st_models != 200 or not selected:
        errors.append(f"Radiologist /r/v1/models missing selected model (HTTP {st_models})")
    else:
        if selected.get("mode") and selected.get("mode") != expect_mode:
            errors.append(f"Radiologist model mode '{selected.get('mode')}' != expected '{expect_mode}'")
        if "from_replay" in selected and bool(selected["from_replay"]) is not (expect_mode == "replay"):
            errors.append(f"Radiologist selected from_replay={selected['from_replay']} mismatches expect_mode={expect_mode}")

    # Inspect active threads for N1 orphan patient enrollments and B6 stale Cat 2 timers.
    st_threads, threads_res = tx("GET", f"{relay}/v1/threads", auth_headers, None)
    threads = threads_res.get("threads", []) if st_threads == 200 and isinstance(threads_res, dict) else []
    now = datetime.now(timezone.utc)
    open_threads = 0
    for t in threads:
        if not isinstance(t, dict) or t.get("state") == "CLOSED":
            continue
        open_threads += 1
        tid = str(t.get("thread_id", ""))
        acc = str(t.get("accession", ""))
        cat = t.get("category")
        parts = t.get("participants") or []
        has_patient = any(isinstance(p, dict) and p.get("role") == "patient" for p in parts)
        if acc in CLINICAL_ONLY_ACCESSIONS and has_patient:
            errors.append(
                f"Stray patient participant enrolled on clinical-only thread {tid} ({acc}); click Reset on /stage."
            )
        st_msgs, msgs_res = tx("GET", f"{relay}/v1/threads/{urllib.parse.quote(tid, safe='')}/messages", auth_headers, None)
        msgs = msgs_res.get("messages", []) if st_msgs == 200 and isinstance(msgs_res, dict) else []
        if acc in (CLINICAL_ONLY_ACCESSIONS | CAT2_STAGE_ACCESSIONS) and not any(
            isinstance(m, dict) and m.get("type") == "finding" for m in msgs
        ):
            errors.append(f"Open stage thread {tid} ({acc}) is missing its root finding message; click Reset on /stage.")
        if cat == 2 and acc in CAT2_STAGE_ACCESSIONS:
            created = _parse_iso(t.get("created_at"))
            if created is not None and (now - created).total_seconds() > max_open_thread_age_s:
                errors.append(
                    f"Stale open Category 2 thread {tid} ({acc}) exceeds {max_open_thread_age_s}s age (PT3M escalation risk); "
                    "click Reset on /stage before rehearsal."
                )
    checks["open_threads"] = open_threads

    # Verify local Orthanc 6-study demo cohort.
    manifest_file = seed_manifest_path or (ROOT / "data" / "seed" / "manifest.json")
    seed_manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    required_uids = {s["study_instance_uid"] for s in seed_manifest.get("studies", [])}
    orthanc_user = (effective_env.get("ORTHANC_USERNAME") or "admin").strip()
    orthanc_pw = (effective_env.get("ORTHANC_ADMIN_PASSWORD") or "").strip()
    orthanc_headers = (
        {"Authorization": "Basic " + base64.b64encode(f"{orthanc_user}:{orthanc_pw}".encode()).decode()}
        if orthanc_pw else None
    )
    st_dicom, dicom_res = tx("GET", f"{orthanc}/dicom-web/studies", orthanc_headers, None)
    found_uids = {
        row.get("0020000D", {}).get("Value", [None])[0]
        for row in (dicom_res if isinstance(dicom_res, list) else [])
        if isinstance(row, dict)
    }
    missing_uids = sorted(required_uids - found_uids)
    checks["orthanc_demo_studies"] = len(required_uids) - len(missing_uids)
    if st_dicom != 200 or missing_uids:
        errors.append(f"Local Orthanc missing {len(missing_uids)} required demo studies (HTTP {st_dicom})")

    # Verify local WintEHR HAPI landmarks and 3A outside-report isolation.
    st_meta, meta_res = tx("GET", f"{fhir}/metadata", {"Accept": "application/fhir+json"}, None)
    if st_meta != 200 or not isinstance(meta_res, dict) or meta_res.get("resourceType") != "CapabilityStatement":
        errors.append(f"Local WintEHR HAPI metadata check failed at {fhir}/metadata (HTTP {st_meta})")
    else:
        for rtype, rid in HAPI_LANDMARKS:
            st_r, r_res = tx("GET", f"{fhir}/{rtype}/{rid}", {"Accept": "application/fhir+json"}, None)
            if st_r != 200 or not isinstance(r_res, dict) or r_res.get("id") != rid:
                errors.append(f"Local WintEHR HAPI missing seeded {rtype}/{rid} (HTTP {st_r})")
        v_type, v_id = OUTSIDE_VARIANT_REF
        st_v, _ = tx("GET", f"{fhir}/{v_type}/{v_id}", {"Accept": "application/fhir+json"}, None)
        if st_v != 404:
            errors.append(f"Scenario 3A outside report {v_type}/{v_id} leaked into HAPI (expected HTTP 404, got {st_v})")

    if warm_models:
        if lock_file is None or not lock_file.is_file():
            errors.append("--warm-models requires --lock-file pointing to held LIVE_STACK.lock")
        else:
            tx("GET", f"{rad}/healthz", None, None)

    return {
        "ok": not errors,
        "expect_mode": expect_mode,
        "env_posture": posture,
        "checks": checks,
        "errors": errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect-mode", choices=("live", "replay"), default="live")
    parser.add_argument("--stage-url", default="http://localhost:3100/stage")
    parser.add_argument("--relay-url", default="http://127.0.0.1:8100")
    parser.add_argument("--rad-url", default="http://127.0.0.1:8110")
    parser.add_argument("--orthanc-url", default="http://127.0.0.1:8042")
    parser.add_argument("--fhir-base", default="http://127.0.0.1:8888/fhir")
    parser.add_argument("--max-open-thread-age-s", type=int, default=120)
    parser.add_argument("--offline-only", action="store_true")
    parser.add_argument("--reset-chaos", action="store_true")
    parser.add_argument("--warm-models", action="store_true")
    parser.add_argument("--lock-file", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    report = run_preflight(
        expect_mode=args.expect_mode,
        stage_url=args.stage_url,
        relay_url=args.relay_url,
        rad_url=args.rad_url,
        orthanc_url=args.orthanc_url,
        fhir_base=args.fhir_base,
        max_open_thread_age_s=args.max_open_thread_age_s,
        offline_only=args.offline_only,
        reset_chaos=args.reset_chaos,
        warm_models=args.warm_models,
        lock_file=args.lock_file,
    )
    if args.json:
        print(json.dumps(report))
    else:
        status = "PREFLIGHT PASS" if report["ok"] else "PREFLIGHT FAIL"
        print(f"{status} (mode={report['expect_mode']}, posture={report['env_posture']}, checks={report['checks']})")
        for err in report["errors"]:
            print(f"  - {err}", file=sys.stderr)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
