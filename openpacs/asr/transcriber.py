"""Lazy CPU transcription against a pre-provisioned Faster-Whisper cache."""

import os
from pathlib import Path
from threading import Lock
from typing import Protocol, TypedDict

import numpy as np
from faster_whisper import WhisperModel
from numpy.typing import NDArray

MODEL_NAME = "base.en"
COMPUTE_TYPE = "int8"
TRANSCRIPTION_TIMEOUT_SECONDS = 12.0
RADIOLOGY_INITIAL_PROMPT = (
    "Radiology viewer dictation: open right great saphenous vein, popliteal vein, "
    "common femoral vein, find focal liver observation, arterial phase, portal venous phase, "
    "delayed phase, CTPA, cine, hang liver MRI multiphasic with prior linked, "
    "hang chest CT PE 1 by 2 axial angio and coronal MIP, abdominal CT with prior, "
    "liver window, lung window, bone window, soft tissue window, undo."
)
_DEFAULT_CACHE = Path("/cache/whisper")
_SNAPSHOT_ROOT = "models--Systran--faster-whisper-base.en"


class Segment(TypedDict):
    start: float
    end: float
    text: str


class Transcription(TypedDict):
    text: str
    segments: list[Segment]


class TranscriberBackend(Protocol):
    def transcribe(self, samples: NDArray[np.float32]) -> Transcription:
        """Transcribe a 16 kHz mono waveform."""


class ModelUnavailableError(RuntimeError):
    """The model cache is missing or unusable."""


class TranscriberBusyError(RuntimeError):
    """A prior inference is still running."""


def resolve_cache_dir() -> Path:
    configured = os.getenv("WHISPER_CACHE_DIR")
    if configured:
        return Path(configured).expanduser()
    return _DEFAULT_CACHE if _DEFAULT_CACHE.is_dir() else Path(".cache/whisper")


def _cached_model_dir(cache_dir: Path) -> Path | None:
    for direct in (
        cache_dir,
        cache_dir / MODEL_NAME,
        cache_dir / f"Systran--faster-whisper-{MODEL_NAME}",
    ):
        if (direct / "model.bin").is_file():
            return direct.resolve()
    root = cache_dir / _SNAPSHOT_ROOT
    snapshots = sorted(root.glob("snapshots/*/model.bin"))
    if snapshots:
        main_ref = root / "refs" / "main"
        if main_ref.is_file():
            revision = main_ref.read_text(encoding="ascii").strip()
            for snapshot in snapshots:
                if snapshot.parent.name == revision:
                    return snapshot.parent
        return snapshots[-1].parent
    nested = sorted(cache_dir.glob("*/model.bin"))
    return nested[-1].parent.resolve() if nested else None


def is_model_cached(cache_dir: Path | None = None) -> bool:
    return _cached_model_dir(cache_dir if cache_dir is not None else resolve_cache_dir()) is not None


class WhisperTranscriber:
    def __init__(self, cache_dir: Path | None = None) -> None:
        self.cache_dir = cache_dir if cache_dir is not None else resolve_cache_dir()
        self._lock = Lock()
        self._model: WhisperModel | None = None

    @property
    def cached(self) -> bool:
        return is_model_cached(self.cache_dir)

    def _load_model(self) -> WhisperModel:
        cached_dir = _cached_model_dir(self.cache_dir)
        # Loading by local directory also avoids Hugging Face cache locks and network I/O.
        if cached_dir is None:
            raise ModelUnavailableError("Provision the base.en model in WHISPER_CACHE_DIR")
        # Faster-Whisper can fetch a tokenizer even with local_files_only enabled.
        if not (cached_dir / "tokenizer.json").is_file():
            raise ModelUnavailableError("The cached base.en model is missing tokenizer.json")
        try:
            return WhisperModel(
                str(cached_dir),
                device="cpu",
                compute_type=COMPUTE_TYPE,
                download_root=str(self.cache_dir),
                local_files_only=True,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            raise ModelUnavailableError("The cached base.en model could not be loaded") from exc

    def preload(self) -> bool:
        """Warm the local model cache before requests enter the transcription timeout."""
        with self._lock:
            if self._model is None:
                self._model = self._load_model()
        return True

    def transcribe(self, samples: NDArray[np.float32]) -> Transcription:
        # The request can time out while native inference finishes. Keep subsequent
        # requests from starting overlapping inferences on the same model.
        if not self._lock.acquire(blocking=False):
            raise TranscriberBusyError("Transcription is already in progress")
        try:
            if self._model is None:
                self._model = self._load_model()
            segments, _ = self._model.transcribe(
                samples, language="en", initial_prompt=RADIOLOGY_INITIAL_PROMPT
            )
            result: list[Segment] = [
                {"start": float(segment.start), "end": float(segment.end), "text": segment.text}
                for segment in segments
            ]
            return {"text": "".join(segment["text"] for segment in result).strip(), "segments": result}
        finally:
            self._lock.release()
