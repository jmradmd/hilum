#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Verify or reseed the known synthetic Case A-D assets on SIIM."""

import argparse
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time as wall_time
from pathlib import Path
from struct import error as StructError
from zoneinfo import ZoneInfo

import httpx
from pydicom import dcmread
from pydicom.errors import InvalidDicomError

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from integrations.siim import RateLimiter, SIIMClient, SIIMError
from integrations.siim.client import FHIR_LIMIT, STUDY_INSTANCE_COUNT, STUDY_UID, SIIMInputError, transaction_refs
from integrations.siim.rate_limit import SHARED_LIMITER, RateLimitDeadline
from scripts.fetch_assets import dicom_files, reject_symlinks

CASES = "ABCD"
SENTINEL = "Patient/syn-patient-casea"
R5_KNOWN_RESOURCE = "Patient/siimjoe"
CASE_A_REQUIRED = {
    SENTINEL, "Observation/syn-obs-egfr", "AllergyIntolerance/syn-allergy-contrast",
    "MedicationRequest/syn-medreq-enoxaparin",
}
EASTERN = ZoneInfo("America/New_York")
RESET_START = wall_time(2, 58)
RESET_END = wall_time(3, 13)
RESET_MAX_WAIT = 20 * 60


@dataclass(frozen=True)
class PlannedStudy:
    path: str
    uid: str
    instance_count: int


@dataclass(frozen=True)
class SeedPlan:
    bundles: tuple[tuple[Path, tuple[str, ...]], ...]
    resources: tuple[str, ...]
    studies: tuple[PlannedStudy, ...]
    sentinel_study: PlannedStudy


def _read_plan(root: Path) -> SeedPlan:
    seed = root / "data" / "seed"
    manifest_path = seed / "manifest.json"
    reject_symlinks(root, manifest_path)
    try:
        return _manifest_plan(seed, json.loads(manifest_path.read_bytes()))
    except SIIMInputError:
        raise
    except (ValueError, KeyError, TypeError, RecursionError):
        raise SIIMInputError("Invalid local SIIM seed manifest") from None


def _manifest_plan(seed: Path, manifest: dict) -> SeedPlan:
    if manifest["schema_version"] != 1:
        raise SIIMInputError("Unsupported seed manifest version")
    bundles = []
    resources = []
    for case in CASES:
        definition = manifest["cases"][case]
        name = f"case-{case.lower()}-fhir.json"
        refs = tuple(definition["required_fhir_resources"])
        if definition["fhir_bundle"] != name or not refs or not all(isinstance(ref, str) for ref in refs):
            raise SIIMInputError("Incomplete seed manifest case")
        bundles.append((seed / name, refs))
        resources.extend(refs)
    if not CASE_A_REQUIRED.issubset(bundles[0][1]):
        raise SIIMInputError("Seed manifest is missing required Case A resources")

    studies = []
    covered_cases = set()
    sentinel_study = None
    for study in manifest["studies"]:
        case = study["case"]
        if case not in CASES:
            continue
        path, uid = study["path"], study["study_instance_uid"]
        count = study["instance_count"]
        if (
            Path(path).parts[:1] != (case.lower(),) or ".." in Path(path).parts
            or not STUDY_UID.fullmatch(uid) or len(uid) > 64
            or type(count) is not int or count < 1
            or study["fhir_imaging_study"] not in bundles[CASES.index(case)][1]
        ):
            raise SIIMInputError("Invalid Case A-D study in seed manifest")
        planned = PlannedStudy(path, uid, count)
        studies.append(planned)
        covered_cases.add(case)
        if case == "A" and sentinel_study is None:
            sentinel_study = planned
    if covered_cases != set(CASES) or sentinel_study is None:
        raise SIIMInputError("Seed manifest is missing required Case A-D studies")
    if len({study.uid for study in studies}) != len(studies):
        raise SIIMInputError("Seed manifest contains duplicate study UIDs")
    return SeedPlan(tuple(bundles), tuple(dict.fromkeys(resources)), tuple(studies), sentinel_study)


def _bundle_payloads(plan: SeedPlan, root: Path) -> list[bytes]:
    payloads = []
    for path, refs in plan.bundles:
        reject_symlinks(root, path)
        with path.open("rb") as file:
            payload = file.read(FHIR_LIMIT)
        if not set(refs).issubset(transaction_refs(payload)):
            raise SIIMInputError("FHIR transaction is missing resources required by the seed manifest")
        payloads.append(payload)
    return payloads


def _checked_headers(paths: list[Path], allowed_uids: set[str]) -> list[Path]:
    if not paths:
        raise SIIMInputError("Missing local DICOM study; prepare the manifest studies with make fetch-assets")
    for path in paths:
        try:
            header = dcmread(path, stop_before_pixels=True, specific_tags=["StudyInstanceUID"])
            uid = header.get("StudyInstanceUID")
        except (InvalidDicomError, OSError, EOFError, StructError, ValueError):
            raise SIIMInputError("Unreadable local DICOM header; run make fetch-assets") from None
        if not isinstance(uid, str) or uid not in allowed_uids:
            raise SIIMInputError("Local DICOM StudyInstanceUID does not match the plan; run make fetch-assets")
    return paths


def _dicom_paths(plan: SeedPlan, root: Path) -> list[Path]:
    cache = root / ".cache" / "dicom-prepared"
    reject_symlinks(root, cache)
    if cache.exists():
        if not cache.is_dir():
            raise SIIMInputError("Prepared DICOM cache is not a directory")
        return [
            path for study in plan.studies
            for path in _checked_headers(dicom_files(cache, study.path), {study.uid})
        ]
    sample = root / "data" / "sample-study"
    reject_symlinks(root, sample)
    return _checked_headers(dicom_files(sample.parent, sample.name), {study.uid for study in plan.studies})


def _dotenv(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}  # DETERMINISTIC_FALLBACK: a missing optional dotenv uses the process environment.
    config = {}
    for raw in lines:
        line = raw.strip().removeprefix("export ")
        name, sep, value = line.partition("=")
        if not sep or name.strip() not in {
            "SIIM_API_KEY", "SIIM_FHIR_BASE", "SIIM_FHIR_R5_BASE", "SIIM_DICOMWEB_BASE",
            "SIIM_R5_KNOWN_RESOURCE",
        }:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = value.split("#", 1)[0].strip()
        config[name.strip()] = value
    return config


def _write_receipt(path: Path, receipt: dict) -> None:
    pending = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as file:
            pending = Path(file.name)
            json.dump(receipt, file, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(pending, path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def _reset_delay(now: datetime) -> float:
    local = now.astimezone(EASTERN)
    if not RESET_START <= local.time() < RESET_END:
        return 0
    end = datetime.combine(local.date(), RESET_END, tzinfo=EASTERN)
    return (end.astimezone(UTC) - now.astimezone(UTC)).total_seconds()


def _capability(metadata: dict, major: int) -> bool:
    version = metadata.get("fhirVersion")
    return (metadata.get("resourceType") == "CapabilityStatement"
            and isinstance(version, str) and version.startswith(f"{major}."))


def _wait_for_reset(
    client: SIIMClient, delay: float, *,
    clock: Callable[[], float], sleep: Callable[[float], None], max_wait: float,
) -> bool:
    if delay >= max_wait:
        return False
    deadline = clock() + max_wait
    sleep(delay)
    backoff = 1
    while clock() < deadline:
        try:
            if _capability(client.probe_metadata(client.fhir_base, deadline=deadline), 4):
                return clock() < deadline
        except RateLimitDeadline:
            return False
        except SIIMError as exc:
            if exc.status_code is not None and exc.status_code != 429 and exc.status_code < 500:
                raise
        if clock() + backoff >= deadline:
            break
        sleep(backoff)
        backoff = min(backoff * 2, 8)
    return False


def _read_resource(client: SIIMClient, ref: str, *, r5: bool = False) -> bool:
    resource = client.get_fhir_resource(ref, r5=r5)
    return resource is not None and (resource.get("resourceType"), resource.get("id")) == tuple(ref.split("/"))


def _instance_count(dataset: dict) -> int | None:
    attribute = dataset.get(STUDY_INSTANCE_COUNT)
    if not isinstance(attribute, dict) or attribute.get("vr") != "IS":
        return None
    values = attribute.get("Value")
    if not isinstance(values, list) or len(values) != 1:
        return None
    value = values[0]
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"\+?[0-9]{1,12}", value.strip()):
        return int(value)
    return None


def _read_study(client: SIIMClient, study: PlannedStudy) -> dict | None:
    for result in client.qido_study(study.uid):
        uid = result.get("0020000D") if isinstance(result, dict) else None
        if isinstance(uid, dict) and uid.get("Value") == [study.uid]:
            return {"expected": study.instance_count, "actual": _instance_count(result)}
    return None


def _verify(
    client: SIIMClient, plan: SeedPlan, *, precheck: bool, r5_known_resource: str = R5_KNOWN_RESOURCE
) -> tuple[bool, dict]:
    if precheck:
        r4 = {SENTINEL: _read_resource(client, SENTINEL)}
        dicom = {plan.sentinel_study.uid: _read_study(client, plan.sentinel_study)}
    else:
        r4, dicom = {}, {}
    if all(r4.values()):
        for ref in plan.resources:
            if ref not in r4:
                r4[ref] = _read_resource(client, ref)
    if all(result is not None for result in dicom.values()):
        for study in plan.studies:
            if study.uid not in dicom:
                dicom[study.uid] = _read_study(client, study)
    counts = {uid: result for uid, result in dicom.items() if result is not None}
    counts_verified = sum(result["actual"] == result["expected"] for result in counts.values())
    check_r5 = len(r4) == len(plan.resources) and len(dicom) == len(plan.studies)
    r5 = {"checked": check_r5, "metadata": False, "resource_ref": r5_known_resource, "known_resource": False}
    if check_r5:
        try:
            r5["metadata"] = _capability(client.probe_metadata(client.fhir_r5_base), 5)
            r5["known_resource"] = _read_resource(client, r5_known_resource, r5=True)
        except SIIMError as exc:
            r5["error"] = str(exc)
    summary = {
        "r4": {"expected": len(plan.resources), "checked": len(r4), "verified": sum(r4.values())},
        "r5": r5,
        "dicomweb": {
            "expected": len(plan.studies), "checked": len(dicom), "verified": len(counts),
            "instance_counts": counts, "counts_verified": counts_verified,
        },
    }
    complete = (all(r4.values()) and counts_verified == len(plan.studies)
                and r5["metadata"] and r5["known_resource"])
    return complete, summary


def _run(client: SIIMClient, root: Path, *, check: bool, r5_known_resource: str = R5_KNOWN_RESOURCE) -> dict:
    plan = _read_plan(root)
    seeded, verified = _verify(client, plan, precheck=True, r5_known_resource=r5_known_resource)
    if seeded:
        return {"status": "OK" if check else "ALREADY_SEEDED", "verified": verified}
    r4_needed = verified["r4"]["verified"] != len(plan.resources)
    dicom = verified["dicomweb"]
    dicom_needed = dicom["verified"] != len(plan.studies) or any(
        count["actual"] is not None and count["actual"] != count["expected"]
        for count in dicom["instance_counts"].values()
    )
    if not r4_needed and not dicom_needed:
        reason = ("R5 verification failed" if dicom["counts_verified"] == len(plan.studies)
                  else "DICOMweb instance counts unavailable")
        return {"status": "VERIFICATION_FAILED", "reason": reason, "verified": verified}
    if check:
        return {"status": "NEEDS_RESEED", "verified": verified}

    payloads = _bundle_payloads(plan, root) if r4_needed else []
    # A bad local cohort must also block a FHIR-only repair.
    paths = _dicom_paths(plan, root)
    for payload in payloads:
        client.post_fhir_bundle(payload)
    batches = client.stow_dicom_files(paths) if dicom_needed else 0
    seeded, verified = _verify(client, plan, precheck=False, r5_known_resource=r5_known_resource)
    return {
        "status": "OK" if seeded else "VERIFICATION_FAILED",
        "counts": {"fhir_transactions": len(payloads), "dicom_files": len(paths) if dicom_needed else 0,
                   "stow_batches": batches},
        "verified": verified,
    }


def main(
    argv: list[str] | None = None, *, root: Path = ROOT,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    reset_max_wait: float = RESET_MAX_WAIT, limiter: RateLimiter = SHARED_LIMITER,
    transport: httpx.BaseTransport | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Verify without writing to SIIM")
    parser.add_argument("--receipt-path", type=Path, default=root / ".siim-reseed-receipt.json")
    parser.add_argument("--env-file", type=Path, default=root / ".env")
    reset = parser.add_mutually_exclusive_group()
    reset.add_argument("--wait-reset", action="store_true", dest="wait_reset", default=True,
                       help="Wait for SIIM recovery during the reset window (default for reseed)")
    reset.add_argument("--skip-reset-wait", action="store_false", dest="wait_reset",
                       help="Exit without contacting SIIM during the reset window")
    args = parser.parse_args(argv)

    try:
        configured_key = os.environ.get("SIIM_API_KEY")
        dotenv = _dotenv(args.env_file) if configured_key is None or configured_key.strip() else {}
        key = (dotenv.get("SIIM_API_KEY", "") if configured_key is None else configured_key).strip()
        if not key:
            result = {"status": "SKIPPED_NO_KEY", "reason": "SIIM_API_KEY not configured"}
        else:
            delay = _reset_delay(now())
            if delay and (args.check or not args.wait_reset):
                result = {"status": "RESET_WINDOW", "reason": "SIIM reset window (02:58-03:12 ET)"}
            else:
                with SIIMClient(
                    key,
                    fhir_base=os.environ.get("SIIM_FHIR_BASE") or dotenv.get("SIIM_FHIR_BASE"),
                    fhir_r5_base=os.environ.get("SIIM_FHIR_R5_BASE") or dotenv.get("SIIM_FHIR_R5_BASE"),
                    dicomweb_base=os.environ.get("SIIM_DICOMWEB_BASE") or dotenv.get("SIIM_DICOMWEB_BASE"),
                    limiter=limiter, transport=transport,
                ) as client:
                    if delay and not _wait_for_reset(
                        client, delay, clock=clock, sleep=sleep, max_wait=reset_max_wait
                    ):
                        result = {"status": "RESET_TIMEOUT", "reason": "SIIM did not recover before the reset deadline"}
                    else:
                        r5_known = (
                            os.environ.get("SIIM_R5_KNOWN_RESOURCE")
                            or dotenv.get("SIIM_R5_KNOWN_RESOURCE")
                            or R5_KNOWN_RESOURCE
                        ).strip()
                        result = _run(client, root, check=args.check, r5_known_resource=r5_known)
    except (SIIMError, SIIMInputError, RateLimitDeadline) as exc:
        result = {"status": "ERROR", "reason": str(exc)}
    except (OSError, ValueError):
        result = {"status": "ERROR", "reason": "Invalid or unreadable local SIIM configuration or seed assets"}

    try:
        _write_receipt(args.receipt_path, {**result, "checked_at": now().astimezone(UTC).isoformat()})
    except OSError:
        print("SIIM receipt could not be written", file=sys.stderr)
        return 1
    status = result["status"]
    if status in {"OK", "ALREADY_SEEDED", "SKIPPED_NO_KEY"}:
        print(f"SIIM: {status}")
        return 0
    print(f"SIIM: {status}: {result.get('reason', 'synthetic readback is incomplete')}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
