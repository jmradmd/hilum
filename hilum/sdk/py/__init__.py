"""Public Python SDK for the Hilum v1 protocol."""

from .client import Authn, HilumClient, MessageType, Sender, Visibility
from .crypto import (
    Ed25519KeyPair,
    SignatureVerificationError,
    b64url_decode,
    b64url_encode,
    generate_nonce,
    sign_envelope,
    subject_hash,
    trace_idempotency_key,
    verify_envelope,
    verify_envelope_or_raise,
)
from .jcs import canonicalize, canonicalize_bytes

__all__ = [
    "Authn",
    "Ed25519KeyPair",
    "HilumClient",
    "MessageType",
    "Sender",
    "SignatureVerificationError",
    "Visibility",
    "b64url_decode",
    "b64url_encode",
    "canonicalize",
    "canonicalize_bytes",
    "generate_nonce",
    "sign_envelope",
    "subject_hash",
    "trace_idempotency_key",
    "verify_envelope",
    "verify_envelope_or_raise",
]
