"""Destination authorization without a network dependency."""
import ipaddress
import os
import re
from urllib.parse import urlsplit


class EgressDeniedError(Exception):
    pass


LOCAL_PROVIDERS = frozenset({"ollama", "vllm", "mlx"})
CLOUD_HOSTS = {
    "openai": frozenset({"api.openai.com"}),
    "anthropic": frozenset({"api.anthropic.com"}),
    "gemini": frozenset({"generativelanguage.googleapis.com"}),
}
_RFC1918_NETWORKS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
_DEFAULT_PORTS = {"http": 80, "https": 443}


def parse_allowed_providers() -> set[str]:
    configured = os.getenv("OPENPACS_PHI_EGRESS_ALLOW", "ollama,vllm,mlx")
    return {item.strip().lower() for item in configured.split(",") if item.strip()}


def check_egress_allowed(provider: str, allowlist: set[str] | None = None) -> None:
    allowed = parse_allowed_providers() if allowlist is None else allowlist
    if provider not in allowed and f"{provider}:remote" not in allowed:
        raise EgressDeniedError(f"LLM egress denied for {provider}")


def _ip(host):
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _host(name):
    address = _ip(name)
    if address is not None:
        if isinstance(address, ipaddress.IPv6Address) and address.scope_id is not None:
            raise ValueError("scoped IP address")
        return str(address)
    if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?\.?", name):
        raise ValueError("invalid hostname")
    return name.lower().removesuffix(".")


def _destination(url):
    # Avoid differences between URL parsers or interpretation as credentials.
    if re.search(r"[\x00-\x20\x7f\\]", url):
        raise ValueError("invalid URL characters")
    parsed = urlsplit(url)
    if parsed.scheme not in _DEFAULT_PORTS:
        raise ValueError("invalid destination scheme")
    if parsed.username is not None or parsed.password is not None or parsed.fragment or not parsed.hostname:
        raise ValueError("invalid destination URL")
    port = parsed.port
    if port == 0:
        raise ValueError("invalid port")
    return parsed.scheme, _host(parsed.hostname), port or _DEFAULT_PORTS[parsed.scheme]


def _pin(entry):
    if _ip(entry) is not None:
        return _host(entry), None
    if not re.fullmatch(r"(?:\[[a-fA-F0-9:.]+\]|[a-zA-Z0-9.-]+)(?::[0-9]+)?", entry):
        raise ValueError("invalid host pin")
    parsed = urlsplit("//" + entry)
    if parsed.port == 0:
        raise ValueError("invalid port pin")
    return _host(parsed.hostname), parsed.port


def _configured(value, name):
    if value is None:
        value = os.getenv(name, "")
    if isinstance(value, str):
        value = value.split(",")
    return (item.strip() for item in value if item.strip())


def _loopback(host, address):
    return host == "localhost" or host.endswith(".localhost") or (address is not None and address.is_loopback)


def check_destination_allowed(provider, url, *, allowlist=None, profile=None, pinned_hosts=None,
                              pinned_cidrs=None, mtls_required=None, mtls_verified=False):
    allowed = parse_allowed_providers() if allowlist is None else allowlist
    check_egress_allowed(provider, allowed)
    prod = (profile if profile is not None else os.getenv("APP_PROFILE", "prod")).strip().lower() not in {
        "dev", "test", "demo",
    }
    try:
        scheme, host, port = _destination(url)
        address = _ip(host)
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            mapped = address.ipv4_mapped
        else:
            mapped = address
        hosts = [_pin(entry) for entry in _configured(pinned_hosts, "HILUM_EGRESS_PINNED_HOSTS")]
        cidrs = [ipaddress.ip_network(entry) for entry in _configured(pinned_cidrs, "HILUM_EGRESS_PINNED_CIDRS")]
        pinned = (
            (host, port) in hosts or ((host, None) in hosts and port == _DEFAULT_PORTS[scheme])
            # CIDRs authorize IP literals only. DNS names must have a host pin.
            or (address is not None and any(address in net or mapped in net for net in cidrs))
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        raise EgressDeniedError(f"LLM egress denied for {provider}: invalid destination or pin") from None

    requires_mtls = mtls_required or os.getenv("HILUM_EGRESS_MTLS_REQUIRED") == "1"
    if requires_mtls and (scheme != "https" or mtls_verified is not True):
        raise EgressDeniedError(f"LLM egress denied for {provider}: verified mTLS required")

    loopback = _loopback(host, mapped)
    if provider in CLOUD_HOSTS:
        cloud_default = scheme == "https" and port == 443 and host in CLOUD_HOSTS[provider]
        if cloud_default or (pinned and (scheme == "https" or (not prod and loopback))):
            return
    elif provider in LOCAL_PROVIDERS:
        if loopback or (pinned and scheme == "https"):
            return
        if not prod and (
            (mapped is not None and any(mapped in net for net in _RFC1918_NETWORKS))
            or host == "host.docker.internal" or host.endswith(".test")
            or (scheme == "https" and f"{provider}:remote" in allowed)
        ):
            return
    raise EgressDeniedError(f"LLM egress denied for {provider}: destination is not permitted")
