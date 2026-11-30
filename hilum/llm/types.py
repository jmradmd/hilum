"""Provider-independent turn and tool contracts. Runtimes have no signing handle."""
from dataclasses import dataclass, field
from typing import Literal, Protocol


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


@dataclass
class Message:
    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None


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
