"""Detached JWS and domain-separated short-lived relay sessions."""

import base64
import binascii
from functools import lru_cache
import json
import time
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .errors import RelayError
from .jcs import canonicalize


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def decode(value):
    data = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if b64(data) != value:
        raise ValueError("Invalid base64url")
    return data


def public_jwk(key, kid):
    return {
        "alg": "EdDSA",
        "kty": "OKP",
        "crv": "Ed25519",
        "kid": kid,
        "x": b64(key.public_key().public_bytes_raw()),
    }


@lru_cache(maxsize=512)
def _load_public_key(kid, x):
    return Ed25519PublicKey.from_public_bytes(decode(x))


def public_key(jwk):
    if (jwk.get("kty"), jwk.get("crv"), jwk.get("alg", "EdDSA")) != ("OKP", "Ed25519", "EdDSA"):
        raise ValueError("Expected Ed25519 public JWK")
    if "d" in jwk or not isinstance(jwk.get("kid"), str) or not jwk["kid"]:
        raise ValueError("Invalid public JWK")
    x = jwk["x"]
    if not isinstance(x, str):
        raise ValueError("Invalid public JWK")
    return _load_public_key(jwk["kid"], x)


@lru_cache(maxsize=512)
def header64(kid):
    return b64(canonicalize({"alg": "EdDSA", "kid": kid}))


def signing_input(unsigned, kid):
    return (header64(kid) + "." + b64(canonicalize(unsigned))).encode("ascii")


def unsigned(envelope):
    return {k: v for k, v in envelope.items() if k != "signature"}


def sign(obj, key, kid):
    sig = b64(key.sign(signing_input(obj, kid)))
    return {**obj, "signature": {"alg": "EdDSA", "kid": kid, "jws": header64(kid) + ".." + sig}}


def verify(obj, jwk):
    try:
        signature = obj["signature"]
        kid = jwk["kid"]
        header, middle, encoded = signature["jws"].split(".")
        if (signature["alg"], signature["kid"], header, middle) != ("EdDSA", kid, header64(kid), ""):
            raise ValueError("Invalid protected header")
        public_key(jwk).verify(decode(encoded), signing_input(unsigned(obj), kid))
    except (KeyError, ValueError, TypeError, InvalidSignature, binascii.Error) as exc:
        raise RelayError(401, "BAD_SIGNATURE", "Invalid detached Ed25519 signature") from exc


def issue_session(key, kid, identity, ttl=3600):
    now = int(time.time())
    claims = {**identity, "iss": "hilum-relay", "aud": "hilum-session", "iat": now, "exp": now + ttl}
    header = {"alg": "EdDSA", "kid": kid, "typ": "JWT"}
    payload = b64(canonicalize(header)) + "." + b64(canonicalize(claims))
    return payload + "." + b64(key.sign(payload.encode("ascii")))


def session_claims(token, jwk):
    try:
        header, payload, signature = token.split(".")
        expected = {"alg": "EdDSA", "kid": jwk["kid"], "typ": "JWT"}
        if header != b64(canonicalize(expected)):
            raise ValueError("Invalid session header")
        public_key(jwk).verify(decode(signature), (header + "." + payload).encode("ascii"))
        claims = json.loads(decode(payload))
        if (claims["iss"], claims["aud"]) != ("hilum-relay", "hilum-session"):
            raise ValueError("Invalid session issuer or audience")
        if not claims["iat"] <= time.time() < claims["exp"]:
            raise ValueError("Expired session")
        return claims
    except (ValueError, KeyError, TypeError, AttributeError, InvalidSignature) as exc:
        raise RelayError(401, "UNAUTHENTICATED", "A valid session is required") from exc
