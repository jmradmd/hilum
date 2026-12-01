"""Ed25519 keys, detached JWS envelopes, and protocol digests."""

import base64
import hashlib
import re
import secrets
from dataclasses import dataclass, field
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from .jcs import canonicalize_bytes


class SignatureVerificationError(ValueError):
    """A detached signature or its verification key is invalid."""


def b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def b64url_decode(value: str) -> bytes:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]*", value):
        raise ValueError("Invalid unpadded base64url")
    if len(value) % 4 == 1:
        raise ValueError("Invalid unpadded base64url length")
    decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if b64url_encode(decoded) != value:
        raise ValueError("Noncanonical base64url")
    return decoded


def _public_key(jwk: dict[str, Any]) -> Ed25519PublicKey:
    if (
        jwk.get("kty") != "OKP"
        or jwk.get("crv") != "Ed25519"
        or jwk.get("alg") not in (None, "EdDSA")
        or jwk.get("use") not in (None, "sig")
    ):
        raise ValueError("Expected an Ed25519 OKP JWK")
    return Ed25519PublicKey.from_public_bytes(b64url_decode(jwk["x"]))


@dataclass(frozen=True)
class Ed25519KeyPair:
    kid: str
    _signing_handle: Ed25519PrivateKey = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.kid, str) or not self.kid:
            raise ValueError("A nonempty kid is required")

    @classmethod
    def generate(cls, kid: str) -> "Ed25519KeyPair":
        return cls(kid, Ed25519PrivateKey.generate())

    @classmethod
    def from_seed(cls, seed: bytes, kid: str) -> "Ed25519KeyPair":
        return cls(kid, Ed25519PrivateKey.from_private_bytes(seed))

    @classmethod
    def from_private_jwk(cls, jwk: dict[str, Any]) -> "Ed25519KeyPair":
        public_key = _public_key(jwk)
        pair = cls.from_seed(b64url_decode(jwk["d"]), jwk["kid"])
        if pair._signing_handle.public_key().public_bytes_raw() != public_key.public_bytes_raw():
            raise ValueError("Ed25519 JWK public key does not match the private seed")
        return pair

    def public_jwk(self) -> dict[str, str]:
        return {
            "kty": "OKP",
            "crv": "Ed25519",
            "kid": self.kid,
            "x": b64url_encode(self._signing_handle.public_key().public_bytes_raw()),
        }

    def private_jwk(self) -> dict[str, str]:
        return {**self.public_jwk(), "d": b64url_encode(self._signing_handle.private_bytes_raw())}


def _check_provenance(envelope: dict[str, Any]) -> None:
    if envelope["sender"]["actor_type"] != "human" and (
        "provenance" in envelope or "draft_provenance" in envelope
    ):
        raise ValueError("Non-human envelopes must omit provenance and draft_provenance")


def sign_envelope(unsigned_envelope: dict[str, Any], keypair: Ed25519KeyPair) -> dict[str, Any]:
    if "signature" in unsigned_envelope:
        raise ValueError("Expected an unsigned envelope")
    _check_provenance(unsigned_envelope)
    header = {"alg": "EdDSA", "kid": keypair.kid}
    header64 = b64url_encode(canonicalize_bytes(header))
    payload64 = b64url_encode(canonicalize_bytes(unsigned_envelope))
    sig64 = b64url_encode(keypair._signing_handle.sign(f"{header64}.{payload64}".encode("ascii")))
    return {**unsigned_envelope, "signature": {**header, "jws": f"{header64}..{sig64}"}}


def verify_envelope_or_raise(signed_envelope: dict[str, Any], public_jwk: dict[str, Any]) -> None:
    """Verify the detached JWS or raise SignatureVerificationError."""
    try:
        payload = dict(signed_envelope)
        signature = payload.pop("signature")
        _check_provenance(payload)
        kid = signature["kid"]
        if (
            set(signature) != {"alg", "kid", "jws"}
            or signature["alg"] != "EdDSA"
            or not isinstance(kid, str)
            or not kid
            or "d" in public_jwk
            or public_jwk.get("kid", kid) != kid
        ):
            raise ValueError("Invalid signature metadata")

        header64, detached, sig64 = signature["jws"].split(".")
        header = {"alg": "EdDSA", "kid": kid}
        if detached or b64url_decode(header64) != canonicalize_bytes(header):
            raise ValueError("Invalid detached JWS header")

        payload64 = b64url_encode(canonicalize_bytes(payload))
        _public_key(public_jwk).verify(
            b64url_decode(sig64), f"{header64}.{payload64}".encode("ascii")
        )
    except (AttributeError, InvalidSignature, KeyError, RecursionError, TypeError, ValueError) as exc:
        raise SignatureVerificationError("Invalid Hilum envelope signature") from exc


def verify_envelope(signed_envelope: dict[str, Any], public_jwk: dict[str, Any]) -> bool:
    try:
        verify_envelope_or_raise(signed_envelope, public_jwk)
    except SignatureVerificationError:
        return False
    return True


def subject_hash(obj: Any) -> str:
    return hashlib.sha256(canonicalize_bytes(obj)).hexdigest()


def trace_idempotency_key(trace_hashes: list[str], trigger_id: str) -> str:
    return f"tr:{subject_hash(trace_hashes)[:32]}:{trigger_id[:16]}"


def generate_nonce() -> str:
    return b64url_encode(secrets.token_bytes(16))
