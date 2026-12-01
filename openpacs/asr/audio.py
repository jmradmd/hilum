"""Bounded, in-memory decoding of supported audio containers."""

from io import BytesIO

import av
import numpy as np
from numpy.typing import NDArray

MAX_AUDIO_BYTES = 8 * 1024 * 1024
MAX_AUDIO_SECONDS = 30.0
TARGET_SAMPLE_RATE = 16000

_AUDIO_FORMATS = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/vnd.wave": "wav",
    "audio/webm": "matroska",
    "audio/ogg": "ogg",
    "audio/mp4": "mov",
    "audio/x-m4a": "mov",
    "audio/aac": "aac",
}


class AudioError(ValueError):
    status_code: int = 400
    code: str = "INVALID_AUDIO"


class InvalidAudioError(AudioError):
    """The body does not contain decodable audio."""


class AudioDurationExceededError(AudioError):
    status_code = 422
    code = "DURATION_EXCEEDED"


class AudioSizeExceededError(AudioError):
    status_code = 413
    code = "SIZE_EXCEEDED"


class UnsupportedContentTypeError(AudioError):
    status_code = 415
    code = "UNSUPPORTED_CONTENT_TYPE"


def validate_audio_content_type(content_type: str | None) -> str:
    media_type = (content_type or "application/octet-stream").partition(";")[0].strip().lower()
    if media_type not in _AUDIO_FORMATS and media_type != "application/octet-stream":
        raise UnsupportedContentTypeError("Unsupported audio content type")
    return media_type


def _audio_format(raw_bytes: bytes, content_type: str | None) -> str:
    media_type = validate_audio_content_type(content_type)
    if media_type in _AUDIO_FORMATS:
        return _AUDIO_FORMATS[media_type]
    if raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WAVE":
        return "wav"
    if raw_bytes.startswith(b"\x1a\x45\xdf\xa3"):
        return "matroska"
    if raw_bytes[:4] == b"OggS":
        return "ogg"
    if raw_bytes[4:8] == b"ftyp":
        return "mov"
    raise UnsupportedContentTypeError("Unrecognized audio container")


def decode_audio_bytes_to_16k_mono(
    raw_bytes: bytes, content_type: str | None = None
) -> tuple[NDArray[np.float32], float]:
    if len(raw_bytes) > MAX_AUDIO_BYTES:
        raise AudioSizeExceededError("Audio exceeds 8 MiB")
    if not raw_bytes:
        raise InvalidAudioError("Audio body is empty")
    container_format = _audio_format(raw_bytes, content_type)
    resampler = av.AudioResampler(format="s16", layout="mono", rate=TARGET_SAMPLE_RATE)
    chunks: list[NDArray[np.int16]] = []
    sample_count = 0

    def append_frames(frames: list[av.AudioFrame]) -> None:
        nonlocal sample_count
        for frame in frames:
            sample_count += frame.samples
            if sample_count > MAX_AUDIO_SECONDS * TARGET_SAMPLE_RATE:
                raise AudioDurationExceededError("Decoded audio exceeds 30 seconds")
            chunks.append(frame.to_ndarray().reshape(-1))

    try:
        with BytesIO(raw_bytes) as bio, av.open(
            bio, format=container_format, options={"enable_drefs": "0", "use_absolute_path": "0"}
        ) as container:
            if not container.streams.audio:
                raise InvalidAudioError("Audio stream is missing")
            for frame in container.decode(audio=0):
                append_frames(resampler.resample(frame))
            append_frames(resampler.resample(None))
    except AudioError:
        raise
    except (av.FFmpegError, ValueError) as exc:
        raise InvalidAudioError("Audio could not be decoded") from exc

    if not sample_count:
        raise InvalidAudioError("Audio contains no samples")
    samples = np.concatenate(chunks).astype(np.float32) / np.float32(32768)
    return samples, sample_count / TARGET_SAMPLE_RATE
