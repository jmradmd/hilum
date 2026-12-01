# SPDX-License-Identifier: Apache-2.0
import asyncio
import json
import threading
from datetime import timedelta
from email.utils import format_datetime

import httpx
import pytest

from integrations.siim import AsyncSIIMClient, SIIMClient, SIIMError
from integrations.siim.client import FHIR_LIMIT, STOW_LIMIT

REF = "Patient/syn-patient-casea"
UID = "2.25.123"
KEY = "synthetic-header-for-test"


def test_rolling_rate_and_burst_are_shared_across_clients(clock):
    observed = []

    def handler(request):
        assert request.headers["apikey"] == KEY
        observed.append(clock.monotonic())
        return httpx.Response(200, json={"resourceType": "Patient", "id": "syn-patient-casea"})

    limiter = clock.limiter()
    with (
        SIIMClient(KEY, limiter=limiter, transport=httpx.MockTransport(handler)) as r4,
        SIIMClient(KEY, limiter=limiter, transport=httpx.MockTransport(handler)) as r5,
    ):
        for _ in range(13):
            r4.get_fhir_resource(REF)
            r5.get_fhir_resource(REF, r5=True)
    assert observed[:4] == [0] * 4
    assert observed[4] >= 0.1
    assert all(current >= earlier + 1 for earlier, current in zip(observed, observed[10:]))


def test_limits_cannot_be_raised(clock):
    for options in ({"rate": 10.1}, {"burst": 5}, {"max_in_flight": 5}):
        with pytest.raises(ValueError):
            clock.limiter(**options)


async def test_sync_and_async_calls_share_four_in_flight_slots(clock):
    loop = asyncio.get_running_loop()
    sync_entered = asyncio.Event()
    async_entered = asyncio.Event()
    release_sync = threading.Event()
    release_async = asyncio.Event()
    requests = []

    def sync_handler(request):
        requests.append(request)
        loop.call_soon_threadsafe(sync_entered.set)
        assert release_sync.wait(timeout=2)
        return httpx.Response(204)

    async def async_handler(request):
        requests.append(request)
        if len(requests) >= 4:
            async_entered.set()
        await release_async.wait()
        return httpx.Response(204)

    limiter = clock.limiter()
    with SIIMClient(KEY, limiter=limiter, transport=httpx.MockTransport(sync_handler)) as sync:
        async with AsyncSIIMClient(KEY, limiter=limiter, transport=httpx.MockTransport(async_handler)) as client:
            thread = asyncio.create_task(asyncio.to_thread(sync.qido_study, UID))
            tasks = []
            try:
                await asyncio.wait_for(sync_entered.wait(), timeout=2)
                tasks = [asyncio.create_task(client.qido_study(UID)) for _ in range(6)]
                await asyncio.wait_for(async_entered.wait(), timeout=2)
                assert len(requests) == 4
                tasks[-1].cancel()
                with pytest.raises(asyncio.CancelledError):
                    await tasks.pop()
            finally:
                release_sync.set()
                release_async.set()
                assert await asyncio.gather(thread, *tasks) == [[]] * (1 + len(tasks))
    assert len(requests) == 6


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("http_date", [False, True])
def test_retry_after_seconds_and_http_dates(clock, status, http_date):
    attempts = []
    delay = 7
    retry_after = format_datetime(clock.now() + timedelta(seconds=delay), usegmt=True) if http_date else str(delay)

    def handler(request):
        attempts.append(clock.monotonic())
        if len(attempts) == 1:
            return httpx.Response(status, headers={"Retry-After": retry_after})
        return httpx.Response(204)

    with SIIMClient(KEY, limiter=clock.limiter(), transport=httpx.MockTransport(handler)) as client:
        assert client.qido_study(UID) == []
    assert attempts == [0, delay]


async def test_retry_after_blocks_other_concurrent_callers(clock):
    sleeping = asyncio.Event()
    resume = asyncio.Event()
    starts = []

    async def controlled_sleep(delay):
        sleeping.set()
        await resume.wait()
        await clock.async_sleep(delay)

    limiter = clock.limiter(async_sleep=controlled_sleep)

    async def handler(request):
        starts.append((request.url.path, clock.monotonic()))
        if len(starts) == 1:
            return httpx.Response(503, headers={"Retry-After": "9"})
        return httpx.Response(200, json={"resourceType": "CapabilityStatement"})

    transport = httpx.MockTransport(handler)
    async with AsyncSIIMClient(KEY, limiter=limiter, transport=transport) as client:
        first = asyncio.create_task(client.probe_metadata(client.fhir_base))
        await asyncio.wait_for(sleeping.wait(), timeout=2)
        later = asyncio.create_task(client.probe_metadata(client.fhir_r5_base))
        await asyncio.sleep(0)
        assert starts == [("/fhir-r4/metadata", 0)]
        resume.set()
        await asyncio.gather(first, later)
    assert sorted(path for path, _ in starts) == ["/fhir-r4/metadata"] * 2 + ["/fhir/metadata"]
    assert all(start >= 9 for _, start in starts[1:])


def test_jittered_backoff_updates_shared_pause_even_after_last_attempt(clock, caplog):
    attempts = []

    def handler(request):
        attempts.append(clock.monotonic())
        if len(attempts) <= 4:
            return httpx.Response(503, text=f"server echoed {KEY}")
        return httpx.Response(204)

    transport = httpx.MockTransport(handler)
    limiter = clock.limiter()
    with SIIMClient(KEY, limiter=limiter, transport=transport) as client:
        with pytest.raises(SIIMError, match="503") as caught:
            client.qido_study(UID)
        assert KEY not in repr(caught.value) + repr(client) + caplog.text
    with SIIMClient(KEY, limiter=limiter, transport=transport) as another_client:
        assert another_client.qido_study(UID) == []
    assert attempts == [0, 0.5, 1.5, 3.5, 7.5]


def transaction_bytes(*, method="PUT", ref=REF, resource_id="syn-patient-casea"):
    return json.dumps({
        "resourceType": "Bundle", "type": "transaction",
        "entry": [{
            "resource": {"resourceType": "Patient", "id": resource_id},
            "request": {"method": method, "url": ref},
        }],
    }).encode()


def test_bundle_limit_is_strict_and_every_entry_must_put_its_id(clock):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={
            "resourceType": "Bundle", "type": "transaction-response",
            "entry": [{"response": {"status": "201 Created"}}],
        })

    valid = transaction_bytes().ljust(FHIR_LIMIT - 1, b" ")
    with SIIMClient(KEY, limiter=clock.limiter(), transport=httpx.MockTransport(handler)) as client:
        for invalid in (
            valid + b" ", transaction_bytes(method="POST"), transaction_bytes(ref="Patient?identifier=1"),
            transaction_bytes(resource_id="different-id"), transaction_bytes(ref="Patient/..", resource_id=".."),
        ):
            with pytest.raises(ValueError):
                client.post_fhir_bundle(invalid)
        assert not requests
        client.post_fhir_bundle(valid)
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert requests[0].url.path == "/fhir-r4/"
    assert requests[0].content == valid


def stored_sop(instance_uid):
    return {
        "00081150": {"vr": "UI", "Value": ["1.2.840.10008.5.1.4.1.1.7"]},
        "00081155": {"vr": "UI", "Value": [instance_uid]},
    }


@pytest.mark.parametrize(("status", "dataset"), [
    (200, {"resourceType": "OperationOutcome", "issue": [{"severity": "error"}]}),
    (200, {"00081199": {"vr": "SQ", "Value": [None]}}),
    (200, {"00081199": {"vr": "SQ", "Value": [{}]}}),
    (200, {"00081199": {"vr": "SQ", "Value": [stored_sop(UID)]}, "00081198": {"vr": "UI"}}),
    (200, {"00081198": {"vr": "SQ", "Value": [stored_sop(UID)]}}),
    (202, {"00081199": {"vr": "SQ", "Value": [stored_sop(UID)]}}),
])
def test_stow_rejects_non_dicom_malformed_or_partial_confirmation(clock, tmp_path, status, dataset):
    path = tmp_path / "synthetic.dcm"
    path.write_bytes(b"synthetic upload")
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json=dataset))
    with SIIMClient(KEY, limiter=clock.limiter(), transport=transport) as client:
        with pytest.raises(SIIMError, match="STOW-RS"):
            client.stow_dicom_files([path])


def test_stow_splits_only_between_files_and_counts_multipart_overhead(clock, tmp_path):
    sizes = [5 * 1024 * 1024, 3 * 1024 * 1024, 1024]
    paths = []
    for index, size in enumerate(sizes):
        path = tmp_path / f"{index}.dcm"
        with path.open("wb") as file:
            file.write(bytes([index + 1]))
            file.truncate(size)
        paths.append(path)
    received = []

    def handler(request):
        assert request.method == "POST" and request.url.path == "/dicomweb/studies"
        assert request.headers["apikey"] == KEY
        assert request.extensions["timeout"]["read"] == 60.0
        content_type = request.headers["content-type"]
        assert content_type.startswith('multipart/related; type="application/dicom"; boundary="')
        boundary = content_type.split('"')[-2].encode()
        assert int(request.headers["content-length"]) == len(request.content) < STOW_LIMIT
        assert request.content.endswith(b"--" + boundary + b"--\r\n")
        stored = []
        for part in request.content.split(b"--" + boundary)[1:-1]:
            head = b"\r\nContent-Type: application/dicom\r\n\r\n"
            assert part.startswith(head) and part.endswith(b"\r\n")
            received.append((part[len(head)], len(part) - len(head) - 2))
            stored.append(stored_sop(f"2.25.{part[len(head)]}"))
        return httpx.Response(200, json={
            "00081198": {"vr": "SQ"}, "00081199": {"vr": "SQ", "Value": stored},
        })

    with SIIMClient(KEY, limiter=clock.limiter(), transport=httpx.MockTransport(handler)) as client:
        assert client.stow_dicom_files(paths) == 2
        assert received == list(enumerate(sizes, start=1))
        with paths[0].open("wb") as file:
            file.truncate(STOW_LIMIT)
        with pytest.raises(ValueError, match="cannot fit"):
            client.stow_dicom_files(paths)
    assert received == list(enumerate(sizes, start=1))


def test_redirect_is_not_followed_and_server_secret_is_not_reported(clock):
    requests = []

    def handler(request):
        requests.append(request.url)
        return httpx.Response(307, headers={"Location": f"https://elsewhere.invalid/{KEY}"})

    with SIIMClient(KEY, limiter=clock.limiter(), transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match="configured FHIR base"):
            client.probe_metadata("https://elsewhere.invalid")
        with pytest.raises(SIIMError, match="307") as caught:
            client.get_fhir_resource(REF)
    assert KEY not in repr(caught.value)
    assert len(requests) == 1
