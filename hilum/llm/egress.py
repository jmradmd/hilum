import os

from .types import EgressDeniedError


def parse_allowed_providers() -> set[str]:
    configured = os.getenv("OPENPACS_PHI_EGRESS_ALLOW", "ollama,vllm,mlx")
    return {p.strip().lower() for p in configured.split(",") if p.strip()}


def check_egress_allowed(provider: str, allowlist: set[str] | None = None) -> None:
    if provider not in (parse_allowed_providers() if allowlist is None else allowlist):
        raise EgressDeniedError(f"LLM egress denied for {provider}")
