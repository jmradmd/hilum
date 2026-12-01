import base64
import json

import httpx
import pytest

from hilum.agents.radiologist.wado_render import SEED_PNG, WadoRender, ordered_instances
from hilum.agents.runner import DETERMINISTIC_FALLBACK
from hilum.agents.traces import AgentTraceRecorder
from hilum.llm import LLMProviderError, LLMResponse, ToolCall

from .conftest import ACCESSION, SERIES, STUDY

PATH = "/r/v1/pacs-agent/turn"


async def test_binary_wado_contract(monkeypatch):
    seen = []

    def upstream(request):
        seen.append(request)
        assert request.headers.get_list("accept") == ["image/png"]
        assert request.headers["authorization"] == "Basic " + base64.b64encode(b"viewer:example").decode()
        assert request.url.path == "/dicom-web/studies/2.25.1/series/2.25.2/instances/2.25.3/frames/2/rendered"
        assert dict(request.url.params) == {"viewport": "512,512", "window": "60,150,linear"}
        return httpx.Response(200, content=SEED_PNG, headers={"content-type": "image/png"})

    monkeypatch.setenv("ORTHANC_USERNAME", "viewer")
    monkeypatch.setenv("ORTHANC_ADMIN_PASSWORD", "example")
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        reader = WadoRender(client, "http://orthanc", seed_allowed=True)

        async def read(n, modality):
            return await reader.frame("2.25.1", "2.25.2", "2.25.3", n, 2, modality, "liver")

        assert await read(2, "CT") == SEED_PNG
        for n, modality in [(0, "CT"), (3, "CT"), (1, "US"), (1, "MR")]:
            with pytest.raises(ValueError, match="INVALID_PARAMS"):
                await read(n, modality)
        assert len(seen) == 1


@pytest.mark.parametrize("modality", ["CT", "MR"])
def test_spatial_order_not_instance_number_or_patient_z(modality):
    rows = [
        {"00200032": {"Value": [p, 0, 0]}, "00200037": {"Value": [0, 1, 0, 0, 0, 1]}, "00200013": {"Value": [n]}}
        for p, n in [(5, 1), (-2, 3), (0, 2)]
    ]
    assert ordered_instances(rows, modality) == [rows[1], rows[2], rows[0]]
    del rows[0]["00200032"]
    assert ordered_instances(rows, modality) == [rows[0], rows[2], rows[1]]


def llm(text="", *calls):
    return LLMResponse(
        text,
        [ToolCall(f"call{i}", k, v) for i, (k, v) in enumerate(calls)],
        "anthropic",
        "claude-sonnet-4-6",
        12,
        {},
    )


def qido(request, *, fail_pixel=False):
    if request.url.path.endswith("/rendered"):
        if fail_pixel:
            return httpx.Response(503)
        return httpx.Response(200, content=SEED_PNG, headers={"Content-Type": "image/png"})
    assert request.headers["accept"] == "application/dicom+json"
    if request.url.path.endswith("/series"):
        return httpx.Response(
            200,
            json=[
                {
                    "0020000E": {"Value": [SERIES]},
                    "00080060": {"Value": ["US"]},
                    "00200011": {"Value": [4]},
                    "0008103E": {"Value": ["R popliteal vein"]},
                }
            ],
        )
    return httpx.Response(200, json=[{"00080018": {"Value": ["2.25.4"]}, "00280008": {"Value": [100]}}])


@pytest.mark.parametrize("stream", [False, True])
def test_coarse_dense_verified_jump_never_traces_pixels(service, stream):
    class Vision:
        def __init__(self):
            self.steps = 0

        async def complete(self, req):
            self.steps += 1
            assert req.timeout_s <= 15
            if self.steps == 1:
                context = json.loads(req.messages[-1].content)
                assert context["series_catalog"][0]["num_frames"] == 100
                assert context["viewer_state"]["active_series_uid"] == SERIES
                return llm("", ("inspect_series_frames", {"series_uid": SERIES, "mode": "coarse"}))
            if self.steps in (2, 3):
                result, tiles = req.messages[-2:]
                coarse = self.steps == 2
                assert result.role == "tool" and tiles.role == "user"
                assert "data_b64" not in result.content and "iVBOR" not in result.content
                assert [im.descriptor["candidate_id"] for im in tiles.images] == [
                    ("C" if coarse else "D") + f"{n:02}" for n in range(1, 9 if coarse else 10)
                ]
                assert all(im.detail == ("low" if coarse else "high") and im.data_b64 for im in tiles.images)
                if coarse:
                    return llm(
                        "",
                        (
                            "inspect_series_frames",
                            dict(series_uid=SERIES, mode="dense", center_candidate_id="C04"),
                        ),
                    )
                return llm("", ("jump_to_candidate", {"candidate_id": "D05"}))
            return llm("Ready for review.")

    class NoPixels(AgentTraceRecorder):
        async def record(self, **kw):
            data = json.dumps(kw)
            assert not any(key in data for key in ("data_b64", "iVBOR", "_images"))
            return await super().record(**kw)

    router = Vision()
    with service(
        router=router, traces=NoPixels(None), orthanc_url="http://orthanc", transport=httpx.MockTransport(qido)
    ) as client:
        response = client.post(
            PATH + ("?stream=1" if stream else "?stream=0"),
            json={
                "text": "Find a candidate region for my review",
                "study_instance_uid": STUDY,
                "viewer_state": {"active_series_uid": SERIES},
            },
        )
    if stream:
        assert response.headers["content-type"].startswith("text/event-stream")
        chunks = [c.splitlines() for c in response.text.strip().split("\n\n")]
        assert [c[0] for c in chunks] == ["event: step"] * 4 + ["event: result"]
        assert [json.loads(c[1][6:])["step"].split()[0] for c in chunks[:-1]] == [
            "Planning",
            "Sampling",
            "Refining",
            "Jumping",
        ]
        result = json.loads(chunks[-1][1][6:])
    else:
        result = response.json()
    assert router.steps == 4 and result["grounding_gate"] == "UNLOCKED", result
    c04, d05 = result["candidate_thumbnails"][3], result["candidate_thumbnails"][12]
    assert d05["candidate_id"] == "D05" and d05["frame1"] == c04["frame1"] == 43
    assert d05["label"] == "Candidate region at slice 43, for radiologist review"
    assert [cmd["command"] for cmd in result["commands"]] == ["selectSeries", "jumpToSlice"]
    assert result["commands"][1]["params"] == {"sop_instance_uid": "2.25.4", "frame": 43}
    assert result["provenance"]["model"] == "claude-sonnet-4-6"


@pytest.mark.parametrize("text,tool", [("Open this series", "select_series"), ("Scroll through it", "play_cine")])
def test_first_turn_cine_and_selection(service, text, tool):
    class Model:
        async def complete(self, req):
            if req.messages[-1].role == "tool":
                return llm("Viewer action ready.")
            context = json.loads(req.messages[-1].content)
            return llm("", (tool, {"series_uid": context["series_catalog"][0]["series_instance_uid"]}))

    with service(router=Model(), orthanc_url="http://orthanc", transport=httpx.MockTransport(qido)) as client:
        result = client.post(PATH, json={"text": text, "accession": ACCESSION}).json()
        assert result["ok"] and result["commands"][0]["params"] == {"series_instance_uid": SERIES}
        if tool == "play_cine":
            assert result["cine_plan"] == {
                "study_instance_uid": STUDY,
                "series_instance_uid": SERIES,
                "fps": 19,
                "window_preset": None,
                "frames": [{"sop_instance_uid": "2.25.4", "frame1": n} for n in range(1, 101)],
            }
        else:
            assert result["cine_plan"] is None


@pytest.mark.parametrize(
    "failure,expected",
    [
        ("CT", "INVALID_PARAMS"),
        ("model", "LLMProviderError"),
        ("pixels", "SOURCE_UNAVAILABLE"),
        ("invented", "INVALID_PARAMS"),
    ],
)
def test_refusals_discard_all_state(service, failure, expected):
    class Model:
        async def complete(self, req):
            if failure == "CT":
                pytest.fail("A blocked CT window must not call a model")
            if failure == "model":
                raise LLMProviderError("not available")
            if req.messages[-1].role == "tool":
                return llm("Done")
            call = (
                ("jump_to_candidate", {"candidate_id": "D01"})
                if failure == "invented"
                else ("inspect_series_frames", {"mode": "coarse", "series_uid": SERIES})
            )
            return llm("", ("select_series", {"series_uid": SERIES}), call)

    with service(
        router=Model(),
        orthanc_url="http://orthanc",
        transport=httpx.MockTransport(lambda r: qido(r, fail_pixel=True)),
    ) as client:
        result = client.post(
            PATH,
            json={
                "accession": ACCESSION,
                "current_modality": "US",
                "text": "Use a liver window" if failure == "CT" else "Show that slice",
            },
        ).json()
    assert not result["ok"] and result["error"]["code"] == expected
    assert not result["commands"] and not result["candidate_thumbnails"] and not result["chaos_offline"]


def test_scoped_variant_and_chaos_badge(service, relay):
    relay.thread.update(accession="SYN-ACC-D002", patient_ref="Patient/syn-patient-cased")
    outside = "DiagnosticReport/syn-dr-d-outside-onc"
    prior = "ImagingStudy/syn-img-d001"

    class Model:
        variants = []

        async def complete(self, req):
            if req.messages[-1].role != "tool":
                return llm("", ("query_patient_chart", {"question": "Outside oncology history?"}))
            records = json.loads(req.messages[-1].content)["records"]
            known = outside in records
            self.variants.append(known)
            assert prior in records and "indeterminate" in json.dumps(records[prior]).lower()
            assert ("DocumentReference/syn-doc-d-outside-onc" in records) == known
            assert (
                "PractitionerRole/syn-pr-role-d-onc" in records
                and "PractitionerRole/syn-pr-role-c-pcp" not in records
            )
            ref = outside if known else prior
            actions = ("report_insert", "notify_referrer", "request_disclosure") if known else ("hold_in_draft",)
            return llm(
                json.dumps(
                    {
                        "reply_text": records[ref]["conclusion"] if known else "No prior diagnosis documented.",
                        "cited_refs": [ref],
                        "proposed_actions": [
                            dict(kind=k, label=k, text="Review comparison with referrer.", source_refs=[ref])
                            for k in actions
                        ],
                    }
                )
            )

    router = Model()
    with service(router=router) as client:
        req = {"accession": "SYN-ACC-D002", "thread_id": relay.tid, "text": "Any outside cancer history?"}
        headers = {"Authorization": relay.token()}
        assert client.post(
            "/r/v1/demo/scenario-variant",
            headers=headers,
            json={"accession": req["accession"], "thread_id": relay.tid, "variant": "3A", "policy_preset": "NY"},
        ).is_success
        for extra, known in [({}, True), ({"scenario_variant": "3B"}, False), ({"thread_id": None}, False)]:
            result = client.post(PATH, headers=headers, json=req | extra).json()
            assert result["ok"], result
            assert (outside in result["cited_refs"]) == known
            assert [a["kind"] for a in result["proposed_actions"]] == (
                ["report_insert", "notify_referrer", "request_disclosure"] if known else ["hold_in_draft"]
            )
            assert bool(result["commands"]) == known
        client.portal.call(client.app.state.turns.traces.set_chaos_offline, True)
        result = client.post(PATH, headers=headers, json=req).json()
        assert result["chaos_offline"] and result["badge"] == DETERMINISTIC_FALLBACK and not result["commands"]
        assert router.variants == [True, False, False]


def test_changed_frame_count_during_gate_discards_cine(service):
    reads = []

    def upstream(req):
        response = qido(req)
        if req.url.path.endswith("/instances"):
            reads.append(req.url.path)
            if len(reads) == 2:
                return httpx.Response(200, json=[{"00080018": {"Value": ["2.25.4"]}, "00280008": {"Value": [5]}}])
        return response

    class Model:
        async def complete(self, req):
            return (
                llm("Ready.")
                if req.messages[-1].role == "tool"
                else llm("", ("play_cine", {"series_uid": SERIES}))
            )

    with service(router=Model(), orthanc_url="http://orthanc", transport=httpx.MockTransport(upstream)) as client:
        result = client.post(PATH, json={"accession": ACCESSION, "text": "Scroll through this clip"}).json()
        assert result["error"]["code"] == "EVIDENCE_REFUSED" and not result["commands"] and not result["cine_plan"]
        assert len(reads) == 2


def test_verified_pacs_never_replaces_unavailable_configured_chart(service):
    with service(
        fhir_base="http://fhir", transport=httpx.MockTransport(lambda req: httpx.Response(503))
    ) as client:
        result = client.post(PATH, json={"accession": ACCESSION, "text": "Review this chart"}).json()
        assert result["error"]["code"] == "SOURCE_UNAVAILABLE" and result["grounding_gate"] == "REFUSED"


def test_window_layout_and_hanging_actions_are_frozen_viewer_commands(service):
    class Model:
        async def complete(self, req):
            if req.messages[-1].role == "tool":
                return llm("Layout and window ready.")
            return llm(
                "",
                ("set_layout", {"rows": 1, "cols": 2}),
                ("set_window_preset", {"preset": "pe"}),
                ("apply_hanging_protocol", {"protocol_id": "cta-pe"}),
            )

    with service(router=Model()) as client:
        result = client.post(PATH, json={"accession": "SYN-ACC-B001", "text": "Arrange the CT for review"}).json()
        assert result["ok"] and [c["command"] for c in result["commands"]] == [
            "setLayout",
            "setWindowPreset",
            "openpacs.applyHangingProtocol",
        ]
        assert all(
            c["protocol"] == "openpacs.viewer/1" and c["contract_version"] == "1.1.0" for c in result["commands"]
        )


def test_invented_source_ref_cannot_authorize_report_insert(service):
    class Model:
        async def complete(self, req):
            results = [m for m in req.messages if m.role == "tool"]
            if not results:
                return llm("", ("query_patient_chart", {"question": "What does the prior study document?"}))
            if len(results) == 1:
                return llm(
                    "",
                    (
                        "propose_report_insert",
                        {
                            "section": "findings",
                            "text": "Review outside comparison.",
                            "source_refs": ["DiagnosticReport/syn-dr-d-outside-onc"],
                        },
                    ),
                )
            return llm("Ready.")

    with service(router=Model()) as client:
        result = client.post(
            PATH, json={"accession": "SYN-ACC-D002", "scenario_variant": "3B", "text": "Insert prior comparison."}
        ).json()
        assert not result["ok"] and not result["commands"] and not result["proposed_actions"]
