"""Provider-independent turn and tool contracts. Runtimes have no signing handle."""
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

IMAGE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg"})
IMAGE_DETAILS = frozenset({"low", "high", "auto"})


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict
    thought_signature: str | None = None


@dataclass(repr=False)
class ImagePart:
    """One rendered frame sent to a vision model.

    `descriptor` identifies the frame without pixels, e.g. {study_uid, series_uid,
    sop_uid, frame1, window, width, height, sha256_16}. Replay hashing and traces
    use only the descriptor; `data_b64` is sent to the provider and never persisted.
    """
    media_type: Literal["image/png", "image/jpeg"]
    data_b64: str
    descriptor: dict[str, Any] = field(default_factory=dict)
    detail: Literal["low", "high", "auto"] = "low"

    def __post_init__(self):
        if self.media_type not in IMAGE_MEDIA_TYPES:
            raise ValueError("unsupported image media type")
        if self.detail not in IMAGE_DETAILS:
            raise ValueError("unsupported image detail")
        if not isinstance(self.data_b64, str) or not self.data_b64:
            raise ValueError("image data must be non-empty base64 text")
        if not isinstance(self.descriptor, dict) or "data_b64" in self.descriptor:
            raise ValueError("image descriptor must be a pixel-free dict")

    def __repr__(self):
        # Keep base64 pixels out of logs, tracebacks and assertion output.
        return (f"ImagePart(media_type={self.media_type!r}, data_b64=<{len(self.data_b64)} chars>, "
                f"descriptor={self.descriptor!r}, detail={self.detail!r})")


@dataclass
class Message:
    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None
    images: list[ImagePart] = field(default_factory=list)


@dataclass
class LLMRequest:
    messages: list[Message]
    tools: list[ToolSpec] = field(default_factory=list)
    model: str | None = None
    provider: str | None = None
    temperature: float = 0.0
    max_tokens: int = 1024
    reasoning_effort: str | None = None
    service_tier: str | None = None
    cassette_name: str = "default"
    deadline_monotonic: float | None = None
    timeout_s: float = 8.0


TRUNCATED_FINISH_REASONS = frozenset({"length", "max_tokens", "max_output_tokens"})


@dataclass
class LLMResponse:
    text: str
    tool_calls: list[ToolCall]
    provider: str
    model: str
    latency_ms: int
    usage: dict
    raw_finish_reason: str | None = None
    from_replay: bool = False

    @property
    def is_truncated(self) -> bool:
        return (self.raw_finish_reason or "").strip().lower() in TRUNCATED_FINISH_REASONS


@dataclass
class UnsignedTurnDraft:
    message_type: str
    body: dict
    visibility: dict
    cited_fhir_refs: list[str]
    cited_imaging_refs: list[dict]
    cited_guideline_refs: list[str]
    peer_answer_envelope: dict | None
    trace_hashes: list[str]
    trigger_id: str
    model: str
    provider: str
    runtime: str
    fallback: bool = False
    fallback_reason: str | None = None
    llm_latency_ms: int = 0
    trace_ids: list[str] = field(default_factory=list)


@dataclass
class AgentTurnContext:
    thread_id: str
    trigger_id: str
    role: str
    participant_id: str
    system_prompt: str
    user_prompt: str
    cassette_name: str = "default"
    peer_hops_used: int = 0
    deadline_monotonic: float | None = None
    extra_messages: list[Message] = field(default_factory=list)


class AgentRuntime(Protocol):
    async def run_turn(self, ctx: AgentTurnContext) -> UnsignedTurnDraft: ...


class EgressDeniedError(Exception):
    pass


class ChaosOfflineError(Exception):
    pass


class ReplayMissError(Exception):
    pass


class LLMTimeoutError(TimeoutError):
    pass


class LLMProviderError(Exception):
    pass
