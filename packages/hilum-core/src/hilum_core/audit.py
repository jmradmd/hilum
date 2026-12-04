"""Offline verification of the global audit chain and optional message signatures."""
import re

from .crypto import verify_envelope
from .jcs import subject_hash

GENESIS = "0" * 64
MESSAGE_EVENTS = {"message_emitted", "message_accepted"}


def _message_valid(event, envelope, keys):
    details = event["details"]
    kid = envelope["signature"]["kid"]
    return (
        event["thread_id"] == envelope["thread_id"]
        and details["message_id"] == envelope["message_id"]
        and details["message_sha256"] == subject_hash(envelope)
        and verify_envelope(envelope, keys[kid])
    )


def verify_audit_chain(events, *, public_jwks=None, checkpoint_length=None, checkpoint_head_hash=None):
    """Return a relay-compatible verdict for events in sequence order.

    To verify message signatures, pass message rows with event_json and
    envelope fields. This preserves the original audit event hash. Public
    JWKs are indexed by kid.
    """
    def verdict(index=None, reason=None):
        return {"ok": reason is None, "first_broken_index": index, "reason": reason}

    if checkpoint_length is not None:
        if (type(checkpoint_length) is not int or checkpoint_length < 0
                or not isinstance(checkpoint_head_hash, str)
                or not re.fullmatch(r"[a-f0-9]{64}", checkpoint_head_hash)):
            return verdict(0, "INVALID_CHECKPOINT")
    elif checkpoint_head_hash is not None:
        return verdict(0, "INVALID_CHECKPOINT")

    previous, checkpoint, length = GENESIS, GENESIS, 0
    for length, row in enumerate(events, 1):
        try:
            event = row.get("event_json", row)
            if type(event["seq"]) is not int or event["seq"] != length:
                return verdict(length, "SEQUENCE_GAP")
            if event["prev_hash"] != previous:
                return verdict(length, "PREV_HASH_MISMATCH")
            digest = subject_hash({key: value for key, value in event.items() if key != "hash"})
            if event["hash"] != digest:
                return verdict(length, "AUDIT_HASH_MISMATCH")
            if public_jwks is not None and event["event_type"] in MESSAGE_EVENTS:
                try:
                    if not _message_valid(event, row["envelope"], public_jwks):
                        return verdict(length, "BAD_SIGNATURE")
                except (KeyError, TypeError, ValueError):
                    return verdict(length, "BAD_SIGNATURE")
        except (AttributeError, KeyError, TypeError, ValueError):
            return verdict(length, "INVALID_EVENT")
        previous = digest
        if length == checkpoint_length:
            checkpoint = digest
    if checkpoint_length is not None:
        if length < checkpoint_length:
            return verdict(length + 1, "CHECKPOINT_TRUNCATED")
        if checkpoint != checkpoint_head_hash:
            return verdict(checkpoint_length, "CHECKPOINT_MISMATCH")
    return verdict()
