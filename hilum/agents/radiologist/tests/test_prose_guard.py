# SPDX-License-Identifier: Apache-2.0
"""Council-M2 (#119) radiologist ClipLookup prose grounding & laterality guard tests."""

import httpx

from hilum.agents.radiologist.sources import Sources
from hilum.agents.radiologist.turns import ClipLookup, image_metadata
from hilum.llm import LLMRequest, LLMResponse, Message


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


async def test_clip_lookup_multislice_max_frames_and_grounded_fallback():
    multislice = {
        "number": 7,
        "description": "T1 FLASH arterial",
        "instances": [{"sop_instance_uid": f"2.25.7.{i}", "frames": 1} for i in range(1, 21)],
    }
    assert ClipLookup._grounded_prose("Series 7 slice 12 shows arterial phase.", multislice) is True
    assert ClipLookup._grounded_prose("Series 7 slice 25 shows arterial phase.", multislice) is False

    stripped = {"number": 1, "description": "CTA pulmonary arteries", "instance_count": 180, "max_frames": 180}
    assert ClipLookup._grounded_prose("Series 1 slice 90 shows CTA pulmonary arteries.", stripped) is True
    assert ClipLookup._grounded_prose("Series 1 slice 181 shows CTA pulmonary arteries.", stripped) is False

    class BadProseRouter:
        mode = "live"

        async def complete(self, req):
            return LLMResponse("Series 2 slice 4 shows left lung finding.", [], "openai", "gpt-6.2-sol", 33, {})

    lookup = ClipLookup("2.25.1", "acr-actionable-findings-2014", BadProseRouter())
    tool_msgs = [
        Message("tool", '{"series": [{"number": 2, "description": "Axial CTA chest", "source": "dicomweb", "instance_count": 180, "max_frames": 180}]}', tool_call_id="series", name="dicomweb_list_series"),
        Message("tool", '{"guideline_refs": ["acr-actionable-findings-2014"]}', tool_call_id="guideline", name="lookup_guideline"),
    ]
    reply = await lookup.complete(LLMRequest(tool_msgs, []))
    assert reply.text == "Series 2 (Axial CTA chest)"
    assert reply.model == "metadata-lookup"
    assert reply.tool_calls == []

    def qido(req):
        if req.url.path.endswith("/series"):
            return httpx.Response(200, json=[{
                "0020000E": {"Value": ["2.25.88"]}, "00080060": {"Value": ["CT"]},
                "00200011": {"Value": [1]}, "0008103E": {"Value": ["CTA chest"]},
            }])
        return httpx.Response(200, json=[
            {"00080018": {"Value": [f"2.25.88.{i}"]}, "00200013": {"Value": [i]}} for i in range(1, 13)
        ])

    async with httpx.AsyncClient(transport=httpx.MockTransport(qido)) as hc:
        src = Sources(hc, fhir="", orthanc="http://orthanc", seed_allowed=True)
        study = await src.study(accession="SYN-ACC-B001")
        meta = await image_metadata(src, study, "Bilateral PE", None)
        assert meta["series"][0]["instance_count"] == 12
        assert meta["series"][0]["max_frames"] == 12

