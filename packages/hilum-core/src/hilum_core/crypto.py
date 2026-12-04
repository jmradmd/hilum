"""Hilum detached EdDSA JWS and domain-separated keyed subject hashes."""
import base64
import hmac
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .jcs import canonicalize


def _b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _decode(text):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise ValueError("invalid base64url")
    value = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if _b64(value) != text:
        raise ValueError("noncanonical base64url")
    return value


def _key(jwk, kid):
    if not isinstance(kid, str) or not kid or (jwk["kty"], jwk["crv"], jwk["kid"]) != ("OKP", "Ed25519", kid):
        raise ValueError("incorrect signing key identity")
    return _decode(jwk["x"])


def private_handle(private_jwk, kid):
    public = _key(private_jwk, kid)
    key = Ed25519PrivateKey.from_private_bytes(_decode(private_jwk["d"]))
    if key.public_key().public_bytes_raw() != public:
        raise ValueError("inconsistent key pair")
    return key


def _header(kid):
    return _b64(canonicalize({"alg": "EdDSA", "kid": kid}))


def _input(header, unsigned):
    return (header + "." + _b64(canonicalize(unsigned))).encode("ascii")


def sign_envelope(unsigned, key, kid):
    if "signature" in unsigned or not isinstance(kid, str) or not kid:
        raise ValueError("expected an unsigned envelope and signing key ID")
    header = _header(kid)
    sig = _b64(key.sign(_input(header, unsigned)))
    return {**unsigned, "signature": {"alg": "EdDSA", "kid": kid, "jws": f"{header}..{sig}"}}


def verify_envelope(envelope, public_jwk) -> bool:
    try:
        unsigned = dict(envelope)
        signature = unsigned.pop("signature")
        kid = public_jwk["kid"]
        header, payload, sig = signature["jws"].split(".")
        if payload or header != _header(kid) or signature != {
            "alg": "EdDSA", "kid": kid, "jws": signature["jws"]
        }:
            return False
        public = Ed25519PublicKey.from_public_bytes(_key(public_jwk, kid))
        public.verify(_decode(sig), _input(header, unsigned))
        return True
    except (KeyError, ValueError, TypeError, AttributeError, InvalidSignature):
        return False


def keyed_subject_hash(key: bytes, domain: str, value: str, *, key_version: str = "v1") -> str:
    if not isinstance(key, bytes) or len(key) < 16:
        raise ValueError("subject hash key must have at least 16 bytes")
    if not all(isinstance(part, str) and part for part in (key_version, domain, value)):
        raise ValueError("key version, domain and value must be non-empty strings")
    if any("|" in part or "\x00" in part for part in (key_version, domain)):
        raise ValueError("key version and domain must not contain delimiters")
    message = f"hilum-v1.2|{key_version}|{domain}\x00{value}".encode("utf-8")
    return hmac.digest(key, message, "sha256").hex()
