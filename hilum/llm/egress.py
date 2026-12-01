import ipaddress
import os
from urllib.parse import urlsplit

from .types import EgressDeniedError

LOCAL_PROVIDERS = frozenset({"ollama", "vllm", "mlx"})
_LOCAL_HOSTNAMES = frozenset({"localhost", "host.docker.internal"})
_RFC1918_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)


def parse_allowed_providers() -> set[str]:
    configured = os.getenv("OPENPACS_PHI_EGRESS_ALLOW", "ollama,vllm,mlx")
    return {p.strip().lower() for p in configured.split(",") if p.strip()}


def check_egress_allowed(provider: str, allowlist: set[str] | None = None) -> None:
    allowed = parse_allowed_providers() if allowlist is None else allowlist
    if provider not in allowed and f"{provider}:remote" not in allowed:
        raise EgressDeniedError(f"LLM egress denied for {provider}")


def _is_local_host(hostname: str) -> bool:
    host = hostname.rstrip(".").lower()
    if host in _LOCAL_HOSTNAMES or host.endswith((".localhost", ".test")):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_loopback:
        return True
    return isinstance(addr, ipaddress.IPv4Address) and any(addr in net for net in _RFC1918_NETWORKS)


def check_local_base_url(provider: str, url: str, allowlist: set[str] | None = None) -> None:
    if provider not in LOCAL_PROVIDERS:
        return
    allowed = parse_allowed_providers() if allowlist is None else allowlist
    if f"{provider}:remote" in allowed:
        return
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or not _is_local_host(parsed.hostname):
        raise EgressDeniedError(f"LLM egress denied for {provider}: non-local base URL host")
