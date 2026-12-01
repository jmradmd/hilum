import ast
import builtins
import io
import os
import tempfile
import wave
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import av
import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from openpacs.asr import audio, transcriber
from openpacs.asr.app import create_app
from openpacs.asr.audio import MAX_AUDIO_BYTES, TARGET_SAMPLE_RATE, decode_audio_bytes_to_16k_mono

RATE = 48000
FORMATS = ["audio/wav", "audio/webm;codecs=opus", "audio/mp4"]


class RecordingBackend:
    def __init__(self):
        self.samples = []

    def transcribe(self, samples):
        self.samples.append(samples)
        return {
            "text": "lung window",
            "segments": [{"start": 0.0, "end": 0.25, "text": "lung window"}],
        }


def wav_bytes(samples=RATE // 4, sample_rate=RATE):
    phase = 2 * np.pi * 500 * np.arange(samples) / sample_rate
    mono = (12000 * np.sin(phase)).astype("<i2")
    stereo = np.repeat(mono, 2)
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setparams((2, 2, sample_rate, 0, "NONE", "not compressed"))
        wav.writeframes(stereo.tobytes())
    return out.getvalue()


def encoded_bytes(media_type):
    container, codec = {
        "audio/webm;codecs=opus": ("webm", "libopus"),
        "audio/mp4": ("mp4", "aac"),
    }[media_type]
    out = io.BytesIO()
    with av.open(out, mode="w", format=container) as encoder:
        stream = encoder.add_stream(codec, rate=RATE)
        stream.layout = "stereo"
        phase = 2 * np.pi * 500 * np.arange(RATE // 4) / RATE
        mono = (12000 * np.sin(phase)).astype(np.int16)
        frame = av.AudioFrame.from_ndarray(np.repeat(mono, 2)[None, :], format="s16", layout="stereo")
        frame.sample_rate = RATE
        for packet in stream.encode(frame):
            encoder.mux(packet)
        for packet in stream.encode(None):
            encoder.mux(packet)
    return out.getvalue()


@pytest.fixture(params=FORMATS)
def audio_sample(request):
    media_type = request.param
    return media_type, wav_bytes() if media_type == "audio/wav" else encoded_bytes(media_type)


@pytest.fixture
def client_and_backend():
    backend = RecordingBackend()
    with TestClient(create_app(backend)) as client:
        yield client, backend


@pytest.mark.parametrize("multipart", [False, True])
def test_real_audio_raw_and_multipart(audio_sample, multipart, client_and_backend):
    client, backend = client_and_backend
    media_type, raw = audio_sample
    if multipart:
        response = client.post("/v1/transcribe", files={"file": ("clip", raw, media_type)})
    else:
        response = client.post("/v1/transcribe", content=raw, headers={"Content-Type": media_type})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "text": "lung window",
        "segments": [{"start": 0.0, "end": 0.25, "text": "lung window"}],
        "language": "en",
        "model": "base.en",
        "duration_ms": body["duration_ms"],
    }
    assert body["duration_ms"] > 0
    assert response.headers["Server-Timing"] == f'asr;dur={body["duration_ms"]:.2f}'
    (samples,) = backend.samples
    assert samples.dtype == np.float32 and samples.ndim == 1
    assert len(samples) / TARGET_SAMPLE_RATE == pytest.approx(0.25, abs=0.03)
    assert np.max(np.abs(samples)) <= 1
    spectrum = np.abs(np.fft.rfft(samples))
    hz = np.fft.rfftfreq(len(samples), 1 / TARGET_SAMPLE_RATE)
    assert hz[np.argmax(spectrum)] == pytest.approx(500, abs=4)


def test_octet_stream_sniffs_audio(audio_sample):
    _, raw = audio_sample
    samples, duration = decode_audio_bytes_to_16k_mono(raw, "application/octet-stream")
    assert duration == len(samples) / 16000


@pytest.mark.parametrize(("body", "media_type", "status", "code"), [
    (b"", "audio/wav", 400, "INVALID_AUDIO"),
    (b"bad wave", "audio/wav", 400, "INVALID_AUDIO"),
    (b"not audio", "application/octet-stream", 415, "UNSUPPORTED_CONTENT_TYPE"),
    (b"abc", "text/plain", 415, "UNSUPPORTED_CONTENT_TYPE"),
    (b"--end", "multipart/form-data; boundary=end", 400, "INVALID_AUDIO"),
])
def test_invalid_uploads(body, media_type, status, code, client_and_backend):
    client, backend = client_and_backend
    response = client.post("/v1/transcribe", content=body, headers={"Content-Type": media_type})
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert backend.samples == []


@pytest.mark.parametrize("multipart", [False, True])
def test_size_limit(multipart, client_and_backend):
    client, backend = client_and_backend
    raw = b"a" * (MAX_AUDIO_BYTES + 1)
    if multipart:
        response = client.post("/v1/transcribe", files={"file": ("large.wav", raw, "audio/wav")})
    else:
        response = client.post("/v1/transcribe", content=raw, headers={"Content-Type": "audio/wav"})
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "SIZE_EXCEEDED"
    assert not backend.samples


@pytest.mark.asyncio
async def test_streaming_rejects_oversize_before_reading_to_end():
    async def chunks():
        yield b"a" * MAX_AUDIO_BYTES
        yield b"b"
        pytest.fail("The upload should stop as soon as it exceeds the limit")

    backend = RecordingBackend()
    transport = httpx.ASGITransport(app=create_app(backend))
    async with httpx.AsyncClient(transport=transport, base_url="http://asr") as client:
        reply = await client.post("/v1/transcribe", content=chunks(), headers={"Content-Type": "audio/wav"})
    assert reply.status_code == 413
    assert not backend.samples


@pytest.mark.asyncio
async def test_multipart_boundaries_split_across_chunks():
    raw = wav_bytes()
    body = (
        b'--cut\r\nContent-Disposition: form-data; name="file"; filename="clip.wav"\r\n'
        b'Content-Type: audio/wav\r\n\r\n' + raw + b"\r\n--cut--\r\n"
    )

    async def chunks():
        for offset in range(0, len(body), 97):
            yield body[offset:offset + 97]

    backend = RecordingBackend()
    transport = httpx.ASGITransport(app=create_app(backend))
    async with httpx.AsyncClient(transport=transport, base_url="http://asr") as client:
        reply = await client.post(
            "/v1/transcribe", content=chunks(), headers={"Content-Type": "multipart/form-data; boundary=cut"}
        )
    assert reply.status_code == 200, reply.text
    assert len(backend.samples[0]) == TARGET_SAMPLE_RATE // 4


def test_duration_boundary_is_based_on_decoded_samples(client_and_backend):
    client, backend = client_and_backend
    samples = 30 * TARGET_SAMPLE_RATE
    raw = wav_bytes(samples=samples, sample_rate=TARGET_SAMPLE_RATE)
    decoded, duration = decode_audio_bytes_to_16k_mono(raw, "audio/wav")
    assert len(decoded) == samples
    assert duration == 30

    over_limit = wav_bytes(samples=samples + 1, sample_rate=TARGET_SAMPLE_RATE)
    response = client.post("/v1/transcribe", content=over_limit, headers={"Content-Type": "audio/wav"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "DURATION_EXCEEDED"
    assert not backend.samples


@pytest.mark.parametrize("cache_kind", ["direct", "snapshot"])
def test_whisper_cached_lazy_local_model(tmp_path, monkeypatch, cache_kind):
    cache = tmp_path / "whisper"
    model_dir = (
        cache if cache_kind == "direct"
        else cache / "models--Systran--faster-whisper-base.en" / "snapshots" / "revision"
    )
    model_dir.mkdir(parents=True)
    (model_dir / "model.bin").write_bytes(b"synthetic model marker")
    (model_dir / "tokenizer.json").write_text("{}")
    monkeypatch.setenv("WHISPER_CACHE_DIR", str(cache))
    monkeypatch.delenv("WHISPER_LOCAL_FILES_ONLY", raising=False)
    monkeypatch.delenv("DEMO_MODE", raising=False)
    calls = []

    class SyntheticWhisper:
        def __init__(self, model_path, **options):
            calls.append((model_path, options))

        def transcribe(self, samples, **options):
            assert isinstance(samples, np.ndarray)
            assert samples.dtype == np.float32 and samples.ndim == 1
            assert options == {"language": "en", "initial_prompt": transcriber.RADIOLOGY_INITIAL_PROMPT}
            return iter([SimpleNamespace(start=0, end=0.1, text=" lung window")]), None

    monkeypatch.setattr(transcriber, "WhisperModel", SyntheticWhisper)
    with TestClient(create_app()) as client:
        health = client.get("/healthz")
        assert health.json() == {
            "status": "ok", "service": "openpacs-asr", "model": "base.en",
            "compute_type": "int8", "cached": True,
        }
        assert not calls
        for _ in range(2):
            response = client.post("/v1/transcribe", content=wav_bytes(), headers={"Content-Type": "audio/wav"})
            assert response.status_code == 200
            assert response.json()["text"] == "lung window"
    assert calls == [(str(model_dir), {
        "device": "cpu", "compute_type": "int8", "download_root": str(cache), "local_files_only": True,
    })]


@pytest.mark.parametrize(("flag", "value", "model_bin_present"), [
    ("DEMO_MODE", "replay", False),
    ("WHISPER_LOCAL_FILES_ONLY", "1", False),
    ("WHISPER_LOCAL_FILES_ONLY", "0", True),
])
def test_missing_local_model_fails_closed(tmp_path, monkeypatch, flag, value, model_bin_present):
    if model_bin_present:
        (tmp_path / "model.bin").write_bytes(b"synthetic model marker")
    monkeypatch.setenv("WHISPER_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv(flag, value)

    def unexpected_load(*args, **kwargs):
        pytest.fail("An ASR request must not download model weights")

    monkeypatch.setattr(transcriber, "WhisperModel", unexpected_load)
    with TestClient(create_app()) as client:
        assert client.get("/healthz").json()["cached"] is model_bin_present
        response = client.post("/v1/transcribe", content=wav_bytes(), headers={"Content-Type": "audio/wav"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "MODEL_UNAVAILABLE"


def test_timeout_applies_until_transcription_finishes(monkeypatch):
    release = Event()

    class BlockingBackend:
        def transcribe(self, samples):
            if not release.wait(5):
                pytest.fail("The test failed to release the transcription worker")
            return {"text": "", "segments": []}

    monkeypatch.setattr("openpacs.asr.app.TRANSCRIPTION_TIMEOUT_SECONDS", 0.05)
    with TestClient(create_app(BlockingBackend())) as client:
        try:
            response = client.post("/v1/transcribe", content=wav_bytes(), headers={"Content-Type": "audio/wav"})
            assert response.status_code == 504
            assert response.json()["error"]["code"] == "TRANSCRIPTION_TIMEOUT"
        finally:
            release.set()


def test_transcription_source_does_not_import_temporary_files():
    for source in Path(audio.__file__).parent.glob("*.py"):
        tree = ast.parse(source.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "tempfile" for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "tempfile"


@pytest.mark.parametrize("multipart", [False, True])
def test_upload_over_spool_threshold_stays_in_ram(monkeypatch, client_and_backend, multipart):
    client, backend = client_and_backend
    raw = wav_bytes(samples=RATE * 6)
    assert len(raw) > 1024 * 1024
    original_os_open = os.open

    def guarded_open(original):
        def open_file(file, mode="r", *args, **kwargs):
            assert not set(mode) & set("wax+"), f"Unexpected write to {file}"
            return original(file, mode, *args, **kwargs)
        return open_file

    def guarded_os_open(path, flags, *args, **kwargs):
        assert not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        return original_os_open(path, flags, *args, **kwargs)

    def reject_tempfile(*args, **kwargs):
        pytest.fail("Audio uploads must not create temporary files")

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", guarded_open(builtins.open))
        patch.setattr(io, "open", guarded_open(io.open))
        patch.setattr(os, "open", guarded_os_open)
        for factory in ("TemporaryFile", "NamedTemporaryFile", "SpooledTemporaryFile", "mkstemp"):
            patch.setattr(tempfile, factory, reject_tempfile)
        if multipart:
            response = client.post("/v1/transcribe", files={"file": ("large.wav", raw, "audio/wav")})
        else:
            response = client.post("/v1/transcribe", content=raw, headers={"Content-Type": "audio/wav"})
    assert response.status_code == 200, response.text
    assert len(backend.samples[0]) == 6 * TARGET_SAMPLE_RATE


def test_fetch_assets_cache_layout_detected(tmp_path, monkeypatch):
    target = tmp_path / "Systran--faster-whisper-base.en"
    target.mkdir()
    (target / "model.bin").write_bytes(b"ct2")
    (target / "tokenizer.json").write_text("{}", encoding="utf-8")
    (tmp_path / "base.en").symlink_to("Systran--faster-whisper-base.en")
    monkeypatch.setenv("WHISPER_CACHE_DIR", str(tmp_path))

    captured = {}

    class FakeModel:
        def __init__(self, model_path, **kwargs):
            captured["model_path"] = model_path
            captured.update(kwargs)

        def transcribe(self, samples, **kwargs):
            return [SimpleNamespace(start=0.0, end=1.0, text=" Set liver window")], None

    monkeypatch.setattr(transcriber, "WhisperModel", FakeModel)
    with TestClient(create_app()) as client:
        assert client.get("/healthz").json()["cached"] is True
        res = client.post("/v1/transcribe", content=wav_bytes(), headers={"Content-Type": "audio/wav"})
    assert res.status_code == 200
    assert res.json()["text"] == "Set liver window"
    assert Path(captured["model_path"]) == target.resolve()
    assert captured["local_files_only"] is True


def _ogg_opus_bytes():
    out = io.BytesIO()
    with av.open(out, mode="w", format="ogg") as encoder:
        stream = encoder.add_stream("libopus", rate=RATE)
        stream.layout = "stereo"
        phase = 2 * np.pi * 500 * np.arange(RATE // 4) / RATE
        mono = (12000 * np.sin(phase)).astype(np.int16)
        frame = av.AudioFrame.from_ndarray(np.repeat(mono, 2)[None, :], format="s16", layout="stereo")
        frame.sample_rate = RATE
        for packet in stream.encode(frame):
            encoder.mux(packet)
        for packet in stream.encode(None):
            encoder.mux(packet)
    return out.getvalue()


def test_a1_initial_prompt_includes_v03_radiology_terms():
    prompt = transcriber.RADIOLOGY_INITIAL_PROMPT.lower()
    for term in ("great saphenous", "popliteal", "common femoral", "focal liver", "arterial", "portal venous", "ctpa"):
        assert term in prompt


def test_a1_opt_in_whisper_preload_warms_model_on_startup(tmp_path, monkeypatch):
    (tmp_path / "model.bin").write_bytes(b"ct2")
    (tmp_path / "tokenizer.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("WHISPER_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("WHISPER_PRELOAD", "1")
    loads = []

    class FakeModel:
        def __init__(self, model_path, **kwargs):
            loads.append(model_path)

        def transcribe(self, samples, **kwargs):
            return [SimpleNamespace(start=0.0, end=0.2, text=" open right great saphenous vein")], None

    monkeypatch.setattr(transcriber, "WhisperModel", FakeModel)
    with TestClient(create_app()) as client:
        assert len(loads) == 1
        res = client.post("/v1/transcribe", content=wav_bytes(), headers={"Content-Type": "audio/wav"})
        assert res.status_code == 200
        assert res.json()["text"] == "open right great saphenous vein"
    assert len(loads) == 1


@pytest.mark.parametrize(("media_type", "payload_fn"), [
    ("audio/ogg", _ogg_opus_bytes),
    ("audio/ogg;codecs=opus", _ogg_opus_bytes),
    ("application/octet-stream", _ogg_opus_bytes),
    ("audio/vnd.wave", wav_bytes),
])
def test_a2_ogg_and_vnd_wave_audio_formats(client_and_backend, media_type, payload_fn):
    client, backend = client_and_backend
    raw = payload_fn()
    res = client.post("/v1/transcribe", content=raw, headers={"Content-Type": media_type})
    assert res.status_code == 200, res.text
    assert len(backend.samples) == 1
    assert len(backend.samples[0]) / TARGET_SAMPLE_RATE == pytest.approx(0.25, abs=0.04)


def test_f06_asr_dockerfile_no_buildkit_mount_and_bounded_pip():
    dockerfile = (Path(audio.__file__).parent / "Dockerfile").read_text(encoding="utf-8")
    assert "--mount=" not in dockerfile
    for pkg in ("faster-whisper>=", "av>=", "numpy>=", "fastapi>=", "uvicorn[standard]>=", "python-multipart>="):
        assert pkg in dockerfile


