import json
import struct
from pathlib import Path

import pytest

from hilum.sdk.py import (
    Ed25519KeyPair,
    SignatureVerificationError,
    b64url_decode,
    b64url_encode,
    canonicalize,
    canonicalize_bytes,
    generate_nonce,
    sign_envelope,
    subject_hash,
    trace_idempotency_key,
    verify_envelope,
    verify_envelope_or_raise,
)

VECTORS = json.loads(
    (Path(__file__).resolve().parents[3] / "protocol/v1/test-vectors.json").read_bytes()
)["vectors"]


@pytest.mark.parametrize("vector", VECTORS[:5], ids=lambda vector: vector["id"])
def test_positive_vector(vector):
    assert vector["valid"]
    payload = vector["unsigned_envelope"]
    pair = Ed25519KeyPair.from_private_jwk(vector["private_jwk"])
    assert pair.private_jwk() == vector["private_jwk"]
    from_seed = Ed25519KeyPair.from_seed(bytes.fromhex(vector["private_seed_hex"]), pair.kid)
    assert from_seed.private_jwk() == pair.private_jwk()
    assert pair.public_jwk() == vector["public_jwk"]

    assert canonicalize_bytes(payload) == vector["canonical_jcs_utf8"].encode("utf-8")
    assert subject_hash(payload) == vector["canonical_jcs_sha256"]
    header = b64url_encode(canonicalize_bytes(vector["protected_header"]))
    assert f"{header}.{b64url_encode(canonicalize_bytes(payload))}" == vector["signing_input_ascii"]
    signed = sign_envelope(payload, pair)
    assert signed == vector["signed_envelope"]
    assert "signature" not in payload
    assert verify_envelope(signed, pair.public_jwk())
    verify_envelope_or_raise(vector["signed_envelope"], vector["public_jwk"])
    if "subject_object" in vector:
        assert subject_hash(vector["subject_object"]) == vector["expected_subject_hash"]
    if "trace_hashes" in vector:
        assert trace_idempotency_key(vector["trace_hashes"], vector["trigger_id"]) == payload["idempotency_key"]


def test_tampered_vector():
    assert [vector["id"] for vector in VECTORS] == [f"vector-{i}" for i in range(1, 7)]
    original, tampered = VECTORS[0], VECTORS[5]
    signed, jwk = tampered["signed_envelope"], tampered["public_jwk"]
    assert not tampered["valid"]
    assert original["signed_envelope"]["body"]["category"] == 2
    assert signed["body"]["category"] == 3
    assert original["signed_envelope"]["signature"] == signed["signature"]
    assert not verify_envelope(signed, jwk)
    with pytest.raises(SignatureVerificationError):
        verify_envelope_or_raise(signed, jwk)


@pytest.mark.parametrize("field", ["provenance", "draft_provenance"])
def test_agent_provenance_rejected(field):
    vector = VECTORS[1]
    pair = Ed25519KeyPair.from_private_jwk(vector["private_jwk"])
    with pytest.raises(ValueError, match="must omit provenance"):
        sign_envelope({**vector["unsigned_envelope"], field: None}, pair)


@pytest.mark.parametrize("bits, expected", [
    ("0000000000000001", "5e-324"),
    ("8000000000000001", "-5e-324"),
    ("7fefffffffffffff", "1.7976931348623157e+308"),
    ("4430000000000000", "295147905179352830000"),
    ("44b52d02c7e14af5", "9.999999999999997e+22"),
    ("44b52d02c7e14af6", "1e+23"),
    ("44b52d02c7e14af7", "1.0000000000000001e+23"),
    ("43143ff3c1cb0959", "1424953923781206.2"),
])
def test_binary64_appendix_examples(bits, expected):
    number, = struct.unpack(">d", bytes.fromhex(bits))
    assert canonicalize(number) == expected


def test_canonical_strings_and_invalid_json():
    assert canonicalize({"\ue000": "\u0001", "😀": "é\b\t\n\f\r\"\\"}) == (
        '{"😀":"é\\b\\t\\n\\f\\r\\"\\\\","\ue000":"\\u0001"}'
    )
    for number in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            canonicalize(number)
    with pytest.raises(ValueError):
        canonicalize("\ud800")
    with pytest.raises(TypeError):
        canonicalize({1: "nonstring key"})


def test_strict_base64url_and_nonce():
    assert b64url_decode(b64url_encode(bytes(range(256)))) == bytes(range(256))
    assert len(b64url_decode(generate_nonce())) == 16
    for bad in ("AA=", "A", "AB", "\n", "++", "//"):
        with pytest.raises(ValueError):
            b64url_decode(bad)


@pytest.mark.parametrize("variant", ["extra header", "padded header", "inline payload", "wrong kid", "wrong curve"])
def test_invalid_signature_metadata(variant):
    vector = VECTORS[0]
    jwk = dict(vector["public_jwk"])
    envelope = dict(vector["signed_envelope"])
    signature = envelope["signature"] = dict(envelope["signature"])
    head, _, sig = signature["jws"].split(".")
    if variant == "extra header":
        head = b64url_encode(canonicalize_bytes({**vector["protected_header"], "extra": True}))
    elif variant == "padded header":
        head += "="
    elif variant == "wrong kid":
        jwk["kid"] = "different"
    elif variant == "wrong curve":
        jwk["crv"] = "X25519"
    payload = "AA" if variant == "inline payload" else ""
    signature["jws"] = f"{head}.{payload}.{sig}"
    assert not verify_envelope(envelope, jwk)


@pytest.mark.parametrize("bad_fields", [
    {"alg": "RS256"},
    {"alg": ""},
    {"use": "enc"},
    {"use": ""},
    {"kid": None},
])
def test_jwk_metadata_validation_parity(bad_fields):
    vector = VECTORS[0]
    signed = vector["signed_envelope"]
    pub_jwk = {**vector["public_jwk"], **bad_fields}
    assert not verify_envelope(signed, pub_jwk)
    with pytest.raises(SignatureVerificationError):
        verify_envelope_or_raise(signed, pub_jwk)
    if "kid" not in bad_fields:
        priv_jwk = {**vector["private_jwk"], **bad_fields}
        with pytest.raises(ValueError, match="JWK"):
            Ed25519KeyPair.from_private_jwk(priv_jwk)


def test_jwk_valid_optional_alg_and_use_accepted():
    vector = VECTORS[0]
    pub_jwk = {**vector["public_jwk"], "alg": "EdDSA", "use": "sig"}
    priv_jwk = {**vector["private_jwk"], "alg": "EdDSA", "use": "sig"}
    pair = Ed25519KeyPair.from_private_jwk(priv_jwk)
    assert verify_envelope(vector["signed_envelope"], pub_jwk)
    assert verify_envelope(vector["signed_envelope"], pair.private_jwk()) is False
