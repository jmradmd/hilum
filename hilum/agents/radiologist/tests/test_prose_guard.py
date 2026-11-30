# SPDX-License-Identifier: Apache-2.0
"""Council-M2 (#119) radiologist ClipLookup prose grounding & laterality guard tests."""

from hilum.agents.radiologist.turns import ClipLookup


def test_clip_lookup_grounded_prose_rejects_contradictory_laterality_and_bad_series():
    row = {
        "number": 4,
        "description": "Right popliteal vein compression",
        "instances": [{"sop_instance_uid": "2.25.1", "frames": 6}],
    }
    assert ClipLookup._grounded_prose("Series 4 frame 3 confirms right popliteal finding.", row) is True
    assert ClipLookup._grounded_prose("Series 4 frame 3 confirms left popliteal finding.", row) is False
    assert ClipLookup._grounded_prose("Series 9 frame 3 confirms right popliteal finding.", row) is False
    assert ClipLookup._grounded_prose("Series 4 frame 99 confirms right popliteal finding.", row) is False
    # Cannot invent left/right laterality when series description specifies no side (#123).
    neutral = {"number": 2, "description": "Axial CTA chest", "instances": [{"sop_instance_uid": "2.25.2", "frames": 10}]}
    assert ClipLookup._grounded_prose("Series 2 frame 4 shows axial CTA chest.", neutral) is True
    assert ClipLookup._grounded_prose("Series 2 frame 4 shows left lung finding.", neutral) is False
