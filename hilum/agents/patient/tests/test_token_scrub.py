# SPDX-License-Identifier: Apache-2.0
"""Council-M1 (#75.8) patient gateway token-scrubbing regression test."""

from hilum.agents.patient import gateway


def test_prepare_submissions_hashes_raw_token_in_idempotency_key():
    lib = gateway.load_question_library()
    raw_token = "secret-enrollment-link-token-987654321"
    subs = gateway.prepare_submissions(
        lib,
        kind="question",
        text="Where do I check in?",
        matches=[],
        item_id=None,
        selected=[],
        base_key=f"pat:{raw_token}:check-in-q1",
        token=raw_token,
    )
    assert len(subs) == 1
    assert raw_token not in subs[0].key
    assert subs[0].key.startswith("pat:")
