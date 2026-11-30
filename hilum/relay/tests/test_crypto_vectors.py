import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hilum.relay import crypto
from hilum.relay.errors import RelayError
from hilum.relay.jcs import canonicalize, subject_hash
from hilum.relay.validator import PROTOCOL, validate

VECTORS = json.loads((PROTOCOL / "test-vectors.json").read_text())["vectors"]


@pytest.mark.parametrize("v", VECTORS, ids=lambda v: v["id"])
def test_vectors(v):
    obj = v["unsigned_envelope"]
    assert canonicalize(obj).decode() == v["canonical_jcs_utf8"]
    assert subject_hash(obj) == v["canonical_jcs_sha256"]
    assert crypto.signing_input(obj, v["public_jwk"]["kid"]).decode() == v["signing_input_ascii"]
    if "subject_object" in v:
        assert subject_hash(v["subject_object"]) == v["expected_subject_hash"]
    validate("thread-message", v["signed_envelope"])
    if v["valid"]:
        key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(v["private_seed_hex"]))
        assert crypto.sign(obj, key, v["public_jwk"]["kid"]) == v["signed_envelope"]
        crypto.verify(v["signed_envelope"], v["public_jwk"])
    else:
        with pytest.raises(RelayError) as err:
            crypto.verify(v["signed_envelope"], v["public_jwk"])
        assert (err.value.status, err.value.error["code"]) == (401, "BAD_SIGNATURE")


def test_jcs_invalid_inputs_and_binary64_extremes():
    import math

    for obj in [float("inf"), float("nan"), "\ud800", {1: "non-string key"}]:
        with pytest.raises(ValueError):
            canonicalize(obj)
    assert canonicalize([5e-324, -0.0, 1e20, 1e21, math.nextafter(1e-6, 0)]) == (
        b"[5e-324,0,100000000000000000000,1e+21,9.999999999999997e-7]"
    )


def test_session_expiry_and_signature_domain():
    from time import time
    from unittest.mock import patch

    key = Ed25519PrivateKey.generate()
    jwk = crypto.public_jwk(key, "test-kid")
    claims = {"side": "patient", "role": "patient", "participant_id": "synthetic", "actor_type": "human"}
    token = crypto.issue_session(key, jwk["kid"], claims)
    assert crypto.session_claims(token, jwk)["participant_id"] == "synthetic"
    with patch("hilum.relay.crypto.time.time", return_value=time() + 3601), pytest.raises(RelayError):
        crypto.session_claims(token, jwk)
    with pytest.raises(RelayError):
        crypto.session_claims(crypto.sign(claims, key, jwk["kid"])["signature"]["jws"], jwk)
