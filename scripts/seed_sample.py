#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Idempotently upload the bundled synthetic phantom DICOM series into Orthanc.
Standard library only."""

import base64
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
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
    return os.environ.get(key) or dotenv.get(key, default)


def orthanc_request(url: str, auth_header: str, data: bytes | None = None) -> dict | list:
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    req.add_header("Authorization", f"Basic {auth_header}")
    if data is not None:
        req.add_header("Content-Type", "application/dicom")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    dotenv = load_dotenv(ROOT / ".env")
    password = get_cfg(dotenv, "ORTHANC_ADMIN_PASSWORD")
    if not password:
        print("ORTHANC_ADMIN_PASSWORD is not set. Run `make up` first to generate .env.", file=sys.stderr)
        return 1

    host = get_cfg(dotenv, "OPENPACS_BIND", "127.0.0.1")
    if host == "0.0.0.0":
        host = "127.0.0.1"
    port = get_cfg(dotenv, "ORTHANC_HTTP_PORT", "8042")
    username = get_cfg(dotenv, "ORTHANC_USERNAME", "admin")
    base_url = f"http://{host}:{port}"
    auth_header = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")

    files = sorted(SAMPLE_DIR.glob("*.dcm"))
    if not files:
        print(f"No DICOM files found in {SAMPLE_DIR}", file=sys.stderr)
        return 1

    uploaded = 0
    already_stored = 0
    study_ids: set[str] = set()

    for dcm_path in files:
        try:
            result = orthanc_request(f"{base_url}/instances", auth_header, data=dcm_path.read_bytes())
        except urllib.error.URLError as exc:
            print(f"Failed uploading {dcm_path.name} to {base_url}/instances: {exc}", file=sys.stderr)
            return 1

        status = result.get("Status")
        if status == "AlreadyStored":
            already_stored += 1
        else:
            uploaded += 1
        parent_study = result.get("ParentStudy")
        if parent_study:
            study_ids.add(parent_study)

    studies = orthanc_request(f"{base_url}/studies", auth_header)
    print(
        f"Seeded {len(files)} synthetic DICOM instances "
        f"(uploaded={uploaded}, already_stored={already_stored}); "
        f"Orthanc reports {len(studies)} study/studies: {', '.join(sorted(study_ids))}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
