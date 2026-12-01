#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Cache the audited prepared demo DICOM and the offline Whisper model."""

import argparse
import io
import json
import os
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / ".cache"
DICOM_CACHE = CACHE / "dicom-prepared"
SEED_DIR = ROOT / "data" / "seed"
SAMPLE_DIR = ROOT / "data" / "sample-study"
CASE_D_STUDIES = {"d/mri-current", "d/mri-prior"}
PHASE_LABELS = {
    6: "T1 FLASH opposed-phase",
    7: "T1 FLASH precontrast",
    8: "T1 FLASH arterial",
    9: "T1 FLASH portal",
    10: "T1 FLASH delayed",
}
WHISPER_CACHE = CACHE / "whisper"
MODEL_DIRNAME = "Systran--faster-whisper-base.en"
MODEL_URL = "https://huggingface.co/Systran/faster-whisper-base.en/resolve/main"
PREPROCESSOR_URL = (
    "https://huggingface.co/openai/whisper-base.en/resolve/main/preprocessor_config.json"
)
MODEL_FILES = (
    "config.json", "model.bin", "tokenizer.json", "vocabulary.txt", "preprocessor_config.json"
)


def load_manifest() -> dict:
    return json.loads((SEED_DIR / "manifest.json").read_text(encoding="utf-8"))


def reject_symlinks(root: Path, path: Path) -> None:
    for part in (path, *path.parents):
        if part.is_symlink():
            raise ValueError(f"Symlink in asset path: {part}")
        if part == root:
            break


def dicom_files(root: Path, study: str) -> list[Path]:
    directory = root / study
    reject_symlinks(root, directory)
    files = []
    for folder, dirs, names in os.walk(directory):
        for name in dirs + names:
            path = Path(folder) / name
            if path.is_symlink():
                raise ValueError(f"Symlink in asset path: {path}")
        files.extend(
            path for name in names
            if (path := Path(folder) / name).suffix.lower() == ".dcm" and path.is_file()
        )
    return sorted(files)


def case_d_phase(path: Path, pydicom) -> tuple[str | None, str]:
    header = pydicom.dcmread(
        path, stop_before_pixels=True, specific_tags=["SeriesNumber", "SeriesDescription"]
    )
    return PHASE_LABELS.get(header.get("SeriesNumber")), header.get("SeriesDescription", "")


def curated_dicom(path: Path, pydicom, label: str) -> bytes:
    dataset = pydicom.dcmread(path)
    dataset.SeriesDescription = label
    output = io.BytesIO()
    dataset.save_as(output)
    return output.getvalue()


@contextmanager
def atomic_destination(target: Path):
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as file:
        pending = Path(file.name)
    try:
        yield pending
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)


def copy_dicom(source: Path, target: Path, pydicom, curate: bool, force: bool) -> bool:
    reject_symlinks(CACHE, target)
    source_stat = source.stat()
    label, original = case_d_phase(source, pydicom) if curate else (None, "")
    payload = curated_dicom(source, pydicom, label) if label and label != original else None
    expected_size = source_stat.st_size if payload is None else len(payload)
    if not force and target.is_file():
        cached = target.stat()
        if (cached.st_size, cached.st_mtime_ns) == (expected_size, source_stat.st_mtime_ns):
            if label is None or case_d_phase(target, pydicom)[1] == label:
                return label is not None

    target.parent.mkdir(parents=True, exist_ok=True)
    with atomic_destination(target) as pending:
        if payload is None:
            shutil.copy2(source, pending)
        else:
            pending.write_bytes(payload)
            shutil.copystat(source, pending)
    return label is not None


def fetch_dicom(source: Path, force: bool) -> tuple[int, int]:
    source = source.expanduser()
    reject_symlinks(source, source)
    source = source.resolve()
    if not source.is_dir():
        raise ValueError(f"Prepared DICOM source does not exist: {source}")
    if source == DICOM_CACHE or source in DICOM_CACHE.parents or DICOM_CACHE in source.parents:
        raise ValueError("Prepared DICOM source and cache must be separate directories")

    manifest = load_manifest()
    studies = manifest["studies"] + manifest["alternate_studies"]
    batches = {study["path"]: dicom_files(source, study["path"]) for study in studies}
    count = sum(map(len, batches.values()))
    if not count:
        raise ValueError(f"No prepared .dcm files found in {source}")
    pydicom = None
    if any(batches[study] for study in CASE_D_STUDIES):
        try:
            import pydicom
        except ImportError as exc:
            raise ValueError("pydicom is required to cache the Case D MRI studies") from exc

    curated = 0
    for study, files in batches.items():
        for path in files:
            curated += copy_dicom(
                path, DICOM_CACHE / path.relative_to(source), pydicom, study in CASE_D_STUDIES, force
            )
    expected = sum(study["instance_count"] for study in studies)
    if count != expected:
        print(f"Prepared source contains {count} of {expected} expected instances.", file=sys.stderr)
    return count, curated


def download(url: str, target: Path) -> None:
    with urllib.request.urlopen(url, timeout=60) as response, atomic_destination(target) as pending:
        with pending.open("wb") as output:
            shutil.copyfileobj(response, output)
        size = pending.stat().st_size
        content_length = response.headers.get("Content-Length")
        if not size or (content_length is not None and size != int(content_length)):
            raise ValueError(f"Incomplete Whisper asset: {target.name}")


def fetch_whisper() -> str:
    model = WHISPER_CACHE / MODEL_DIRNAME
    reject_symlinks(CACHE, model)
    model.mkdir(parents=True, exist_ok=True)
    alias = WHISPER_CACHE / "base.en"
    if (alias.exists() or alias.is_symlink()) and not (
        alias.is_symlink() and alias.readlink() == Path(MODEL_DIRNAME)
    ):
        raise ValueError(f"Whisper alias already points elsewhere: {alias}")

    downloaded = 0
    for name in MODEL_FILES:
        target = model / name
        reject_symlinks(CACHE, target)
        if target.is_file() and target.stat().st_size:
            continue
        try:
            download(f"{MODEL_URL}/{name}", target)
        except urllib.error.HTTPError as exc:
            # Systran currently omits this file, which comes from the source model.
            if name != "preprocessor_config.json" or exc.code != 404:
                raise
            download(PREPROCESSOR_URL, target)
        downloaded += 1
    if not alias.is_symlink():
        try:
            alias.symlink_to(MODEL_DIRNAME, target_is_directory=True)
        except FileExistsError:
            if not alias.is_symlink() or alias.readlink() != Path(MODEL_DIRNAME):
                raise
    return f"ready ({downloaded} downloaded, {len(MODEL_FILES) - downloaded} cached, {alias})"


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            'Load the cached model with WhisperModel(".cache/whisper/base.en", '
            'compute_type="int8", local_files_only=True).'
        ),
    )
    parser.add_argument(
        "--dicom-src", type=Path, default=None,
        help="Optional directory with prepared DICOM studies (or set OPENPACS_PREPARED_DICOM_SRC)",
    )
    parser.add_argument("--force", action="store_true", help="Re-copy existing DICOM files")
    parser.add_argument("--skip-dicom", action="store_true")
    parser.add_argument("--skip-whisper", action="store_true")
    args = parser.parse_args()

    dicom_status = whisper_status = "skipped"
    exit_code = 0
    if not args.skip_dicom:
        env_src = os.environ.get("OPENPACS_PREPARED_DICOM_SRC", "").strip()
        dicom_src = args.dicom_src or (Path(env_src) if env_src else None)
        if dicom_src is not None:
            try:
                count, curated = fetch_dicom(dicom_src, args.force)
                dicom_status = f"{count} instances, {curated} Case D phase-labeled"
            except (OSError, ValueError) as exc:
                dicom_status = "failed"
                print(f"DICOM fetch failed: {exc}", file=sys.stderr)
                exit_code = 1
        elif DICOM_CACHE.is_dir() and any(DICOM_CACHE.rglob("*.dcm")):
            cached = sum(1 for _ in DICOM_CACHE.rglob("*.dcm"))
            dicom_status = f"cached ({cached} instances in .cache/dicom-prepared)"
        elif SAMPLE_DIR.is_dir():
            sample_count = len(dicom_files(SAMPLE_DIR.parent, SAMPLE_DIR.name))
            dicom_status = f"bundled sample-study fallback ({sample_count} instances; set OPENPACS_PREPARED_DICOM_SRC for full cohort)"
        else:
            dicom_status = "failed"
            print(f"No DICOM source configured and bundled {SAMPLE_DIR} is missing.", file=sys.stderr)
            exit_code = 1
    if not args.skip_whisper:
        try:
            whisper_status = fetch_whisper()
        except (OSError, ValueError) as exc:
            whisper_status = "failed"
            print(f"Whisper fetch failed: {exc}", file=sys.stderr)
            exit_code = 1
    print(f"DICOM: {dicom_status}. Whisper: {whisper_status}.")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
