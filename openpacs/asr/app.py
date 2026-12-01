"""FastAPI transport for the OpenPACS ASR sidecar."""

from contextlib import asynccontextmanager
import logging
import os
from time import perf_counter

import anyio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.requests import ClientDisconnect

from .audio import (
    MAX_AUDIO_BYTES,
    AudioError,
    AudioSizeExceededError,
    InvalidAudioError,
    decode_audio_bytes_to_16k_mono,
    validate_audio_content_type,
)
from .transcriber import (
    COMPUTE_TYPE,
    MODEL_NAME,
    TRANSCRIPTION_TIMEOUT_SECONDS,
    ModelUnavailableError,
    TranscriberBackend,
    TranscriberBusyError,
    WhisperTranscriber,
    is_model_cached,
)

_MAX_MULTIPART_OVERHEAD = 64 * 1024


def _check_content_length(request: Request, limit: int) -> None:
    value = request.headers.get("content-length")
    if value is None:
        return
    try:
        length = int(value)
    except ValueError as exc:
        raise InvalidAudioError("Invalid Content-Length") from exc
    if length < 0:
        raise InvalidAudioError("Invalid Content-Length")
    if length > limit:
        raise AudioSizeExceededError("Audio exceeds 8 MiB")


async def _read_multipart(request: Request, boundary: bytes) -> tuple[bytes, str | None]:
    if not boundary or len(boundary) > 70 or any(byte < 32 or byte > 126 for byte in boundary):
        raise InvalidAudioError("Invalid multipart boundary")

    limit = MAX_AUDIO_BYTES + _MAX_MULTIPART_OVERHEAD
    _check_content_length(request, limit)
    body = bytearray()
    header_name = bytearray()
    header_value = bytearray()
    headers: dict[bytes, bytes] = {}
    content_type = None
    receiving_file = False
    found_file = False
    complete = False

    def on_part_begin() -> None:
        nonlocal receiving_file
        receiving_file = False
        headers.clear()

    def on_header_field(data: bytes, start: int, end: int) -> None:
        header_name.extend(data[start:end])

    def on_header_value(data: bytes, start: int, end: int) -> None:
        header_value.extend(data[start:end])

    def on_header_end() -> None:
        headers[bytes(header_name).lower()] = bytes(header_value)
        header_name.clear()
        header_value.clear()

    def on_headers_finished() -> None:
        nonlocal content_type, receiving_file, found_file
        disposition, options = parse_options_header(headers.get(b"content-disposition"))
        if disposition != b"form-data" or options.get(b"name") != b"file":
            return
        if found_file:
            raise InvalidAudioError("Expected exactly one multipart file field")
        found_file = receiving_file = True
        media_type = headers.get(b"content-type")
        if media_type:
            content_type = media_type.decode("latin-1")
            validate_audio_content_type(content_type)

    def on_part_data(data: bytes, start: int, end: int) -> None:
        if receiving_file:
            if len(body) + end - start > MAX_AUDIO_BYTES:
                raise AudioSizeExceededError("Audio exceeds 8 MiB")
            body.extend(data[start:end])

    def on_end() -> None:
        nonlocal complete
        complete = True

    parser = MultipartParser(boundary, {
        "on_part_begin": on_part_begin,
        "on_header_field": on_header_field,
        "on_header_value": on_header_value,
        "on_header_end": on_header_end,
        "on_headers_finished": on_headers_finished,
        "on_part_data": on_part_data,
        "on_end": on_end,
    })
    total = 0
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > limit:
                raise AudioSizeExceededError("Audio exceeds 8 MiB")
            if not complete:
                parser.write(chunk)
        parser.finalize()
    except MultipartParseError as exc:
        raise InvalidAudioError("Malformed multipart upload") from exc
    if not complete or not found_file:
        raise InvalidAudioError("Expected a complete multipart upload with a file field")
    return bytes(body), content_type


async def _read_audio(request: Request) -> tuple[bytes, str | None]:
    content_type = request.headers.get("content-type")
    media_type, options = parse_options_header(content_type)
    if media_type.lower() == b"multipart/form-data":
        return await _read_multipart(request, options.get(b"boundary", b""))

    _check_content_length(request, MAX_AUDIO_BYTES)
    validate_audio_content_type(content_type)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_AUDIO_BYTES:
            raise AudioSizeExceededError("Audio exceeds 8 MiB")
        body.extend(chunk)
    return bytes(body), content_type


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


def create_app(transcriber: TranscriberBackend | None = None) -> FastAPI:
    backend = transcriber if transcriber is not None else WhisperTranscriber()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if os.getenv("WHISPER_PRELOAD") == "1" and isinstance(backend, WhisperTranscriber) and backend.cached:
            try:
                await anyio.to_thread.run_sync(backend.preload)
            except ModelUnavailableError as exc:
                logging.getLogger(__name__).warning("Skipping ASR preload: %s", exc)
        yield

    app = FastAPI(title="OpenPACS ASR", lifespan=lifespan)

    @app.get("/healthz")
    def healthz() -> dict[str, str | bool]:
        cached = backend.cached if isinstance(backend, WhisperTranscriber) else is_model_cached()
        return {"status": "ok", "service": "openpacs-asr", "model": MODEL_NAME,
                "compute_type": COMPUTE_TYPE, "cached": cached}

    @app.post("/v1/transcribe")
    async def transcribe(request: Request) -> JSONResponse:
        started = perf_counter()
        try:
            raw_audio, content_type = await _read_audio(request)
            samples, _ = await anyio.to_thread.run_sync(decode_audio_bytes_to_16k_mono, raw_audio, content_type)
        except AudioError as exc:
            return _error(exc.status_code, exc.code, str(exc))
        except ClientDisconnect:
            return _error(400, "INVALID_AUDIO", "Audio upload was interrupted")

        try:
            with anyio.fail_after(TRANSCRIPTION_TIMEOUT_SECONDS):
                result = await anyio.to_thread.run_sync(backend.transcribe, samples, abandon_on_cancel=True)
        except TimeoutError:
            return _error(504, "TRANSCRIPTION_TIMEOUT", "Transcription exceeded its time limit")
        except ModelUnavailableError as exc:
            return _error(503, "MODEL_UNAVAILABLE", str(exc))
        except TranscriberBusyError as exc:
            return _error(503, "TRANSCRIBER_BUSY", str(exc))

        duration_ms = (perf_counter() - started) * 1000
        return JSONResponse(
            content={**result, "language": "en", "model": MODEL_NAME, "duration_ms": duration_ms},
            headers={"Server-Timing": f"asr;dur={duration_ms:.2f}"},
        )

    return app


app = create_app()
