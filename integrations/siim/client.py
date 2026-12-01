# SPDX-License-Identifier: Apache-2.0
"""Narrow, rate-limited SIIM FHIR and DICOMweb clients."""

import asyncio
import json
import os
import re
from collections.abc import Iterable
from pathlib import Path
from uuid import uuid4

import httpx

from .rate_limit import SHARED_LIMITER, RateLimitDeadline, RateLimiter

FHIR_BASE = "https://hackathon.siim.org/fhir-r4"
FHIR_R5_BASE = "https://hackathon.siim.org/fhir"
DICOMWEB_BASE = "https://hackathon.siim.org/dicomweb"
FHIR_LIMIT = 10 * 1024 * 1024
STOW_LIMIT = 50 * 1024 * 1024
STOW_BATCH_TARGET = 8 * 1024 * 1024
FHIR_JSON = "application/fhir+json"
DICOM_JSON = "application/dicom+json"
RESOURCE_REF = re.compile(r"[A-Z][A-Za-z0-9]*/[A-Za-z0-9.-]{1,64}")
STUDY_UID = re.compile(r"[0-9]+(?:\.[0-9]+)+")
STUDY_INSTANCE_COUNT = "00201208"
_MISSING = {404, 410}
_RETRYABLE = {429, 503}
_ATTEMPTS = 4
_TIMEOUT = 15.0
_STOW_TIMEOUT = 60.0


class SIIMError(RuntimeError):
    """A safe diagnostic that never includes request headers or server text."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class SIIMInputError(ValueError):
    """A safe local validation diagnostic."""


def _is_resource_ref(value: str) -> bool:
    return (
        RESOURCE_REF.fullmatch(value) is not None
        and value.split("/")[1] not in {".", ".."}
    )


def transaction_refs(bundle_bytes: bytes) -> list[str]:
    """Validate a bounded idempotent transaction and return its entry targets."""
    if len(bundle_bytes) >= FHIR_LIMIT:
        raise SIIMInputError("FHIR transaction must be smaller than 10 MiB")
    try:
        bundle = json.loads(bundle_bytes)
    except (ValueError, RecursionError):
        raise SIIMInputError("Invalid FHIR transaction JSON") from None
    if not isinstance(bundle, dict) or (bundle.get("resourceType"), bundle.get("type")) != (
        "Bundle", "transaction"
    ):
        raise SIIMInputError("Expected a FHIR transaction Bundle")
    entries = bundle.get("entry")
    if not isinstance(entries, list) or not entries:
        raise SIIMInputError("FHIR transaction must have entries")
    refs = []
    for entry in entries:
        request = entry.get("request") if isinstance(entry, dict) else None
        resource = entry.get("resource") if isinstance(entry, dict) else None
        if not isinstance(request, dict) or not isinstance(resource, dict):
            raise SIIMInputError("FHIR transaction entry must have a request and resource")
        ref = request.get("url")
        if not isinstance(ref, str) or not _is_resource_ref(ref) or request.get("method") != "PUT" or (
            resource.get("resourceType"), resource.get("id")
        ) != tuple(ref.split("/")):
            raise SIIMInputError("FHIR transaction entries must PUT their exact ResourceType/id")
        refs.append(ref)
    return refs


def _base_url(value: str) -> str:
    try:
        url = httpx.URL(value)
    except (httpx.InvalidURL, ValueError):
        raise SIIMInputError("Invalid SIIM base URL") from None
    if url.scheme not in {"https", "http"} or not url.host or url.userinfo or url.query or url.fragment:
        raise SIIMInputError("SIIM base URL must be an HTTP(S) URL without credentials, query or fragment")
    return str(url).rstrip("/")


def _json(response: httpx.Response, expected: type, operation: str):
    try:
        data = response.json()
    except (ValueError, RecursionError):
        raise SIIMError(f"{operation} returned invalid JSON") from None
    if not isinstance(data, expected):
        raise SIIMError(f"{operation} returned an unexpected JSON shape")
    return data


def _resource(response: httpx.Response) -> dict | None:
    return None if response.status_code in _MISSING else _json(response, dict, "FHIR read")


def _studies(response: httpx.Response) -> list:
    return [] if response.status_code == 204 else _json(response, list, "QIDO-RS")


def _transaction_response(response: httpx.Response, count: int) -> dict:
    bundle = _json(response, dict, "FHIR transaction")
    entries = bundle.get("entry")
    if (bundle.get("resourceType"), bundle.get("type")) != ("Bundle", "transaction-response") or (
        not isinstance(entries, list) or len(entries) != count
    ):
        raise SIIMError("FHIR transaction returned an unexpected response Bundle")
    for entry in entries:
        result = entry.get("response") if isinstance(entry, dict) else None
        status = result.get("status") if isinstance(result, dict) else None
        if not isinstance(status, str) or not re.fullmatch(r"2[0-9]{2}(?: .+)?", status):
            raise SIIMError("FHIR transaction reported an unsuccessful entry")
    return bundle


def _referenced_uid(attribute: object) -> bool:
    if not isinstance(attribute, dict) or attribute.get("vr") != "UI":
        return False
    values = attribute.get("Value")
    return (isinstance(values, list) and len(values) == 1 and isinstance(values[0], str)
            and len(values[0]) <= 64 and STUDY_UID.fullmatch(values[0]) is not None)


def _stored_sops(dataset: object) -> bool:
    if not isinstance(dataset, dict):
        return False
    if "00081198" in dataset and dataset["00081198"] not in ({"vr": "SQ"}, {"vr": "SQ", "Value": []}):
        return False
    stored = dataset.get("00081199")
    if not isinstance(stored, dict) or stored.get("vr") != "SQ":
        return False
    items = stored.get("Value")
    return isinstance(items, list) and bool(items) and all(
        isinstance(item, dict) and _referenced_uid(item.get("00081150")) and _referenced_uid(item.get("00081155"))
        for item in items
    )


def _checked_stow(response: httpx.Response) -> None:
    if not response.content and response.status_code in {200, 201, 204}:
        return
    try:
        data = response.json()
    except (ValueError, RecursionError):
        raise SIIMError("STOW-RS returned invalid JSON") from None
    datasets = data if isinstance(data, list) else [data]
    if response.status_code == 202 or not datasets or not all(_stored_sops(dataset) for dataset in datasets):
        raise SIIMError("STOW-RS did not confirm storage of the full batch")


def _check_file(path: Path) -> int:
    if any(part.is_symlink() for part in (path, *path.parents)) or not path.is_file():
        raise SIIMInputError("STOW-RS requires regular DICOM files with no symlinks")
    size = path.stat().st_size
    if not size:
        raise SIIMInputError("STOW-RS cannot upload an empty DICOM file")
    return size


class _Multipart:
    def __init__(self, paths: Iterable[Path], *, batch_limit: int = STOW_BATCH_TARGET):
        if not (0 < batch_limit <= STOW_LIMIT):
            raise SIIMInputError("STOW-RS batch limit must be between 1 byte and 50 MiB")
        boundary = uuid4().hex
        self.content_type = f'multipart/related; type="application/dicom"; boundary="{boundary}"'
        self.head = f"--{boundary}\r\nContent-Type: application/dicom\r\n\r\n".encode("ascii")
        self.end = f"--{boundary}--\r\n".encode("ascii")
        self.batches: list[list[tuple[Path, int]]] = []
        batch: list[tuple[Path, int]] = []
        total = len(self.end)
        for path in map(Path, paths):
            size = _check_file(path)
            part = len(self.head) + size + 2
            if part + len(self.end) >= STOW_LIMIT:
                raise SIIMInputError("A DICOM file cannot fit in a STOW-RS request smaller than 50 MiB")
            if batch and (total + part >= batch_limit or total + part >= STOW_LIMIT):
                self.batches.append(batch)
                batch = []
                total = len(self.end)
            batch.append((path, size))
            total += part
        if not batch:
            raise SIIMInputError("STOW-RS requires at least one DICOM file")
        self.batches.append(batch)

    def body(self, batch: list[tuple[Path, int]]) -> bytes:
        parts = []
        for path, size in batch:
            if _check_file(path) != size:
                raise SIIMInputError("DICOM file changed after STOW-RS batch planning")
            with path.open("rb") as file:
                data = file.read(size + 1)
            if len(data) != size:
                raise SIIMInputError("DICOM file changed during STOW-RS batch assembly")
            parts.extend((self.head, data, b"\r\n"))
        parts.append(self.end)
        return b"".join(parts)


class _Endpoints:
    def __init__(
        self,
        api_key: str | None,
        fhir_base: str | None,
        fhir_r5_base: str | None,
        dicomweb_base: str | None,
        limiter: RateLimiter,
    ):
        self.fhir_base = _base_url(fhir_base or os.environ.get("SIIM_FHIR_BASE") or FHIR_BASE)
        self.fhir_r5_base = _base_url(fhir_r5_base or os.environ.get("SIIM_FHIR_R5_BASE") or FHIR_R5_BASE)
        self.dicomweb_base = _base_url(dicomweb_base or os.environ.get("SIIM_DICOMWEB_BASE") or DICOMWEB_BASE)
        if self.fhir_base == self.fhir_r5_base:
            raise SIIMInputError("SIIM FHIR R4 and R5 require distinct base URLs")
        key = (os.environ.get("SIIM_API_KEY", "") if api_key is None else api_key).strip()
        if not re.fullmatch(r"[!-~]+", key):
            raise SIIMInputError("SIIM_API_KEY must be configured as a nonblank ASCII header value")
        self._headers = {"apikey": key, "Cache-Control": "no-cache"}
        self._limiter = limiter

    def _metadata_url(self, fhir_base: str) -> str:
        base = _base_url(fhir_base)
        if base not in {self.fhir_base, self.fhir_r5_base}:
            raise SIIMInputError("Metadata can only be probed on a configured FHIR base")
        return f"{base}/metadata"

    def _resource_url(self, resource_ref: str, r5: bool) -> str:
        if not _is_resource_ref(resource_ref):
            raise SIIMInputError("Expected a single FHIR ResourceType/id reference")
        return f"{self.fhir_r5_base if r5 else self.fhir_base}/{resource_ref}"

    def _studies_url(self, study_uid: str) -> str:
        if not STUDY_UID.fullmatch(study_uid) or len(study_uid) > 64:
            raise SIIMInputError("QIDO-RS requires one StudyInstanceUID")
        return f"{self.dicomweb_base}/studies"

    def _accept(
        self, response: httpx.Response, operation: str, attempt: int, attempts: int, missing: bool
    ) -> bool:
        status = response.status_code
        if status in _RETRYABLE:
            self._limiter.pause_for_retry(response.headers.get("Retry-After"), attempt)
            if attempt + 1 < attempts:
                return False
        if response.is_success or (missing and status in _MISSING):
            return True
        raise SIIMError(f"{operation} failed with HTTP {status}", status_code=status)


class SIIMClient(_Endpoints):
    """Synchronous client; use as a context manager to close its connections."""

    def __init__(
        self, api_key: str | None = None, *, fhir_base: str | None = None,
        fhir_r5_base: str | None = None, dicomweb_base: str | None = None,
        limiter: RateLimiter = SHARED_LIMITER, transport: httpx.BaseTransport | None = None,
    ):
        super().__init__(api_key, fhir_base, fhir_r5_base, dicomweb_base, limiter)
        self._http = httpx.Client(transport=transport, follow_redirects=False, trust_env=False)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self._http.close()

    def _request(
        self, operation: str, method: str, url: str, accept: str, *, missing: bool = False,
        attempts: int = _ATTEMPTS, deadline: float | None = None, timeout: float = _TIMEOUT,
        content_type: str | None = None, content: bytes | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        headers = {**self._headers, "Accept": accept}
        if content_type:
            headers["Content-Type"] = content_type
        for attempt in range(attempts):
            with self._limiter.slot(deadline) as remaining:
                if remaining is not None and remaining <= 0:
                    raise RateLimitDeadline("SIIM request deadline exceeded")
                try:
                    response = self._http.request(
                        method, url, headers=headers, content=content, params=params,
                        timeout=timeout if remaining is None else min(timeout, remaining),
                    )
                except (httpx.RequestError, httpx.InvalidURL):
                    raise SIIMError(f"{operation} transport failed") from None
                if self._accept(response, operation, attempt, attempts, missing):
                    return response
        raise SIIMError(f"{operation} exhausted its retry budget")

    def probe_metadata(self, fhir_base: str, *, deadline: float | None = None) -> dict:
        operation = "FHIR metadata probe"
        # Reset recovery owns its probe cadence; the limiter still publishes Retry-After.
        response = self._request(
            operation, "GET", self._metadata_url(fhir_base), FHIR_JSON,
            attempts=_ATTEMPTS if deadline is None else 1, deadline=deadline,
        )
        return _json(response, dict, operation)

    def get_fhir_resource(self, resource_ref: str, *, r5: bool = False) -> dict | None:
        return _resource(self._request(
            "FHIR R5 read" if r5 else "FHIR R4 read", "GET",
            self._resource_url(resource_ref, r5), FHIR_JSON, missing=True,
        ))

    def post_fhir_bundle(self, bundle_bytes: bytes) -> dict:
        count = len(transaction_refs(bundle_bytes))
        return _transaction_response(self._request(
            "FHIR transaction", "POST", f"{self.fhir_base}/", FHIR_JSON,
            content_type=FHIR_JSON, content=bundle_bytes,
        ), count)

    def qido_study(self, study_uid: str) -> list:
        return _studies(self._request(
            "QIDO-RS", "GET", self._studies_url(study_uid), DICOM_JSON,
            params={"StudyInstanceUID": study_uid, "includefield": STUDY_INSTANCE_COUNT},
        ))

    def stow_dicom_files(self, paths: Iterable[Path], *, batch_limit: int = STOW_BATCH_TARGET) -> int:
        multipart = _Multipart(paths, batch_limit=batch_limit)
        for batch in multipart.batches:
            _checked_stow(self._request(
                "STOW-RS", "POST", f"{self.dicomweb_base}/studies", DICOM_JSON,
                timeout=_STOW_TIMEOUT, content_type=multipart.content_type, content=multipart.body(batch),
            ))
        return len(multipart.batches)


class AsyncSIIMClient(_Endpoints):
    """Asynchronous client sharing the same default limiter as SIIMClient."""

    def __init__(
        self, api_key: str | None = None, *, fhir_base: str | None = None,
        fhir_r5_base: str | None = None, dicomweb_base: str | None = None,
        limiter: RateLimiter = SHARED_LIMITER, transport: httpx.AsyncBaseTransport | None = None,
    ):
        super().__init__(api_key, fhir_base, fhir_r5_base, dicomweb_base, limiter)
        self._http = httpx.AsyncClient(transport=transport, follow_redirects=False, trust_env=False)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        await self._http.aclose()

    async def _request(
        self, operation: str, method: str, url: str, accept: str, *, missing: bool = False,
        timeout: float = _TIMEOUT, content_type: str | None = None, content: bytes | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        headers = {**self._headers, "Accept": accept}
        if content_type:
            headers["Content-Type"] = content_type
        for attempt in range(_ATTEMPTS):
            async with self._limiter.async_slot():
                try:
                    response = await self._http.request(
                        method, url, headers=headers, content=content, params=params, timeout=timeout
                    )
                except (httpx.RequestError, httpx.InvalidURL):
                    raise SIIMError(f"{operation} transport failed") from None
                if self._accept(response, operation, attempt, _ATTEMPTS, missing):
                    return response
        raise SIIMError(f"{operation} exhausted its retry budget")

    async def probe_metadata(self, fhir_base: str) -> dict:
        operation = "FHIR metadata probe"
        response = await self._request(operation, "GET", self._metadata_url(fhir_base), FHIR_JSON)
        return _json(response, dict, operation)

    async def get_fhir_resource(self, resource_ref: str, *, r5: bool = False) -> dict | None:
        response = await self._request(
            "FHIR R5 read" if r5 else "FHIR R4 read", "GET",
            self._resource_url(resource_ref, r5), FHIR_JSON, missing=True,
        )
        return _resource(response)

    async def post_fhir_bundle(self, bundle_bytes: bytes) -> dict:
        count = len(transaction_refs(bundle_bytes))
        response = await self._request(
            "FHIR transaction", "POST", f"{self.fhir_base}/", FHIR_JSON, content_type=FHIR_JSON,
            content=bundle_bytes,
        )
        return _transaction_response(response, count)

    async def qido_study(self, study_uid: str) -> list:
        response = await self._request(
            "QIDO-RS", "GET", self._studies_url(study_uid), DICOM_JSON,
            params={"StudyInstanceUID": study_uid, "includefield": STUDY_INSTANCE_COUNT},
        )
        return _studies(response)

    async def stow_dicom_files(self, paths: Iterable[Path], *, batch_limit: int = STOW_BATCH_TARGET) -> int:
        multipart = await asyncio.to_thread(_Multipart, paths, batch_limit=batch_limit)
        for batch in multipart.batches:
            payload = await asyncio.to_thread(multipart.body, batch)
            _checked_stow(await self._request(
                "STOW-RS", "POST", f"{self.dicomweb_base}/studies", DICOM_JSON,
                timeout=_STOW_TIMEOUT, content_type=multipart.content_type, content=payload,
            ))
        return len(multipart.batches)
