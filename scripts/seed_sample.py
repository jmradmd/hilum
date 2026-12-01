#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Seed synthetic imaging in Orthanc and synthetic chart transactions in HAPI."""

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fetch_assets import (
    CASE_D_STUDIES, DICOM_CACHE, ROOT, SEED_DIR, case_d_phase, curated_dicom,
    dicom_files, load_manifest, reject_symlinks,
)

SAMPLE_DIR = ROOT / "data" / "sample-study"


def load_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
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


def get_cfg(dotenv: dict[str, str], key: str, default: str = "") -> str:
    return os.environ.get(key) or dotenv.get(key) or default


def orthanc_request(url: str, auth_header: str, data: bytes | None = None) -> dict | list:
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    req.add_header("Authorization", f"Basic {auth_header}")
    if data is not None:
        req.add_header("Content-Type", "application/dicom")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def seed_orthanc(dotenv: dict[str, str], sample_only: bool, include_negative: bool) -> None:
    password = get_cfg(dotenv, "ORTHANC_ADMIN_PASSWORD")
    if not password:
        raise ValueError("ORTHANC_ADMIN_PASSWORD is not set. Configure it in the environment or .env.")

    host = get_cfg(dotenv, "OPENPACS_BIND", "127.0.0.1")
    if host == "0.0.0.0":
        host = "127.0.0.1"
    port = get_cfg(dotenv, "ORTHANC_HTTP_PORT", "8042")
    username = get_cfg(dotenv, "ORTHANC_USERNAME", "admin")
    base_url = f"http://{host}:{port}"
    auth_header = base64.b64encode(f"{username}:{password}".encode()).decode()

    sample = dicom_files(SAMPLE_DIR.parent, SAMPLE_DIR.name)
    if not sample:
        raise ValueError(f"No DICOM files found in {SAMPLE_DIR}")
    files = [(path, False) for path in sample]
    if not sample_only:
        reject_symlinks(ROOT, DICOM_CACHE)
    if not sample_only and DICOM_CACHE.is_dir():
        manifest = load_manifest()
        studies = manifest["studies"]
        if include_negative:
            studies += manifest["alternate_studies"]
        for study in studies:
            directory = study["path"]
            files.extend(
                (path, directory in CASE_D_STUDIES) for path in dicom_files(DICOM_CACHE, directory)
            )
    elif not sample_only:
        print("Prepared DICOM cache is absent. Orthanc will receive the bundled sample only.")

    pydicom = None
    if any(case_d for _, case_d in files):
        try:
            import pydicom
        except ImportError:
            print("pydicom unavailable. Using Case D phase labels already in the cache.")

    def upload(item: tuple[Path, bool]) -> dict:
        path, case_d = item
        try:
            label, description = case_d_phase(path, pydicom) if case_d and pydicom else (None, "")
            data = (
                curated_dicom(path, pydicom, label)
                if label and label != description else path.read_bytes()
            )
            result = orthanc_request(f"{base_url}/instances", auth_header, data)
            if not isinstance(result, dict) or result.get("Status") not in {"Success", "AlreadyStored"}:
                raise ValueError("Unexpected Orthanc instance response")
        except (OSError, ValueError) as exc:
            raise ValueError(f"Failed uploading {path}: {exc}") from exc
        return result

    uploaded = already_stored = 0
    study_ids = set()
    with ThreadPoolExecutor(max_workers=4) as pool:
        for result in pool.map(upload, files):
            if result["Status"] == "AlreadyStored":
                already_stored += 1
            else:
                uploaded += 1
            if result.get("ParentStudy"):
                study_ids.add(result["ParentStudy"])

    studies = orthanc_request(f"{base_url}/studies", auth_header)
    print(
        f"Orthanc: {len(files)} synthetic DICOM instances "
        f"(uploaded={uploaded}, already_stored={already_stored}) across "
        f"{len(study_ids)} seeded studies. Server reports {len(studies)} studies."
    )


def fhir_request(url: str, data: bytes | None = None, *, timeout: int = 30) -> dict:
    headers = {"Accept": "application/fhir+json", "Cache-Control": "no-cache"}
    if data is not None:
        headers["Content-Type"] = "application/fhir+json"
    request = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        result = json.load(response)
    if not isinstance(result, dict):
        raise ValueError(f"Unexpected FHIR response from {url}")
    return result


def fhir_delete(url: str, *, timeout: int = 15) -> bool:
    request = urllib.request.Request(url, method="DELETE")
    try:
        with urllib.request.urlopen(request, timeout=timeout):
            return True
    except urllib.error.HTTPError as exc:
        if exc.code in {404, 410}:
            return False
        raise ValueError(f"Failed deleting {url}: HTTP {exc.code}") from exc


def seed_fhir(dotenv: dict[str, str], require_hapi: bool) -> None:
    base = get_cfg(dotenv, "WINTEHR_FHIR_BASE", "http://127.0.0.1:8888/fhir").rstrip("/")
    try:
        metadata = fhir_request(f"{base}/metadata", timeout=3)
    except OSError as exc:
        message = f"WintEHR HAPI is unavailable at {base}/metadata: {exc}"
        if require_hapi:
            raise ValueError(message) from exc
        print(f"{message}. Skipping FHIR seeding.")
        return
    if metadata.get("resourceType") != "CapabilityStatement":
        raise ValueError(f"WintEHR HAPI at {base}/metadata did not return a CapabilityStatement")

    seeded_service_requests: set[str] = set()
    for case in "abcd":
        path = SEED_DIR / f"case-{case}-fhir.json"
        try:
            data = path.read_bytes()
            bundle = json.loads(data)
            for item in bundle.get("entry", []):
                res = item.get("resource", {})
                if res.get("resourceType") == "ServiceRequest" and res.get("id"):
                    seeded_service_requests.add(str(res["id"]))
            response = fhir_request(base, data)
            entries = response.get("entry", [])
            if (
                response.get("resourceType") != "Bundle"
                or response.get("type") != "transaction-response"
                or len(entries) != len(bundle["entry"])
            ):
                raise ValueError("Unexpected transaction response")
            for sent, received in zip(bundle["entry"], entries):
                status = received.get("response", {}).get("status", "").split(" ", 1)[0]
                if not (len(status) == 3 and status.isdigit() and status.startswith("2")):
                    raise ValueError(f"{sent['request']['url']} returned status {status or 'missing'}")
        except (OSError, ValueError) as exc:
            raise ValueError(f"FHIR transaction {path.name} failed: {exc}") from exc
        print(f"WintEHR HAPI: seeded {path.name} ({len(entries)} resources).")

    # Purge non-seed rehearsal ServiceRequests (active orders first so basedOn refs release cleanly).
    purged = 0
    for case in "abcd":
        patient_ref = f"Patient/syn-patient-case{case}"
        while True:
            found = fhir_request(f"{base}/ServiceRequest?subject={patient_ref}&_count=200")
            stale = [
                e["resource"]
                for e in found.get("entry", [])
                if isinstance(e.get("resource"), dict)
                and e["resource"].get("id")
                and str(e["resource"]["id"]) not in seeded_service_requests
            ]
            if not stale:
                break
            stale.sort(key=lambda r: 0 if r.get("intent") == "order" else 1)
            for res in stale:
                rid = res["id"]
                if fhir_delete(f"{base}/ServiceRequest/{rid}"):
                    purged += 1
    if purged:
        print(f"WintEHR HAPI: purged {purged} stale rehearsal ServiceRequest(s).")

    for resource_type, resource_id in (
        ("Patient", "syn-patient-casea"),
        ("MedicationRequest", "syn-medreq-enoxaparin"),
        ("Observation", "syn-obs-b-patient-location"),
        ("AllergyIntolerance", "syn-allergy-c-contrast"),
        ("PractitionerRole", "syn-pr-role-d-onc"),
    ):
        resource = fhir_request(f"{base}/{resource_type}/{resource_id}")
        if (resource.get("resourceType"), resource.get("id")) != (resource_type, resource_id):
            raise ValueError(f"FHIR readback did not match {resource_type}/{resource_id}")
        if resource_type == "MedicationRequest" and resource.get("status") != "stopped":
            raise ValueError(f"FHIR readback of {resource_id} did not report status 'stopped'")
    for outside_ref in ("DiagnosticReport/syn-dr-d-outside-onc", "DocumentReference/syn-doc-d-outside-onc"):
        try:
            fhir_request(f"{base}/{outside_ref}")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise ValueError(f"Unexpected HTTP {exc.code} checking Scenario 3A isolation ({outside_ref})") from exc
        else:
            raise ValueError(f"Scenario 3A outside resource {outside_ref} must not be seeded in HAPI")
    print("WintEHR HAPI: verified Cases A-D landmarks and Scenario 3A isolation.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--orthanc-only", action="store_true")
    mode.add_argument("--fhir-only", action="store_true")
    parser.add_argument("--require-hapi", action="store_true")
    parser.add_argument("--sample-only", action="store_true", help="Upload only the bundled phantom to Orthanc")
    parser.add_argument("--include-negative", action="store_true", help="Also upload the alternate Case A CTA")
    args = parser.parse_args()
    if args.orthanc_only and args.require_hapi:
        parser.error("--require-hapi requires FHIR seeding")
    if args.include_negative and (args.fhir_only or args.sample_only):
        parser.error("--include-negative requires prepared DICOM seeding")

    dotenv = load_dotenv(ROOT / ".env")
    exit_code = 0
    if not args.fhir_only:
        try:
            seed_orthanc(dotenv, args.sample_only, args.include_negative)
        except (OSError, ValueError) as exc:
            print(f"Orthanc seed failed: {exc}", file=sys.stderr)
            exit_code = 1
    if not args.orthanc_only:
        try:
            seed_fhir(dotenv, args.require_hapi)
        except (OSError, ValueError) as exc:
            print(f"FHIR seed failed: {exc}", file=sys.stderr)
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
