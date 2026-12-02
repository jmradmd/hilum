import base64
import json
from uuid import UUID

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


@pytest.mark.parametrize(
    "command,category,audience,patient",
    [
        ("Patient has a DVT, notify the provider", 2, {}, True),
        ("DVT, notify only the provider without contacting the patient", 2, {"notify_patient": False}, False),
        ("Notify the provider and check in with the patient about the DVT", 2, {"notify_patient": True}, True),
        ("Critical finding, notify the provider", 1, {}, True),
        ("Nonurgent incidental finding, notify the provider", 3, {}, False),
    ],
)
def test_dispatch_proposal_requires_confirmation(service, relay, command, category, audience, patient):
    refs = ["ImagingStudy/syn-img-a001"]
    if patient:
        refs.insert(0, "Encounter/syn-enc-outpt-us")

    class Model:
        async def complete(self, req):
            if req.messages[-1].role == "tool":
                assert json.loads(req.messages[-1].content)["fhir_refs"] == refs
                return llm("Ready for review.")
            assert json.loads(req.messages[-1].content)["text"] == command
            prompt = req.messages[0].content
            assert "Omit attribution" in prompt and "as stated by the radiologist" in prompt
            assert "automatically for Category 1 or 2 outpatient" in prompt and "notify only the provider" in prompt
            tool = next(tool for tool in req.tools if tool.name == "propose_finding_dispatch")
            assert tool.parameters["additionalProperties"] is False
            fields = tool.parameters["properties"]
            assert fields["notify_patient"]["default"] is True
            assert fields["finding_summary"]["maxLength"] == 160
            assert "Omit attribution" in fields["finding_summary"]["description"]
            return llm("", (tool.name, {"finding_summary": "  Acute right popliteal vein DVT  ", "category": category, **audience}))

    with service(router=Model()) as client:
        result = client.post(PATH, json={"study_instance_uid": STUDY, "text": command}).json()
    assert result["ok"] and result["grounding_gate"] == "UNLOCKED"
    assert result["cited_refs"] == refs
    assert result["commands"] == [] and not relay.requests
    action, = result["proposed_actions"]
    assert UUID(action["id"]).version == 4
    assert action == {
        "id": action["id"], "kind": "dispatch_finding", "label": "Review & notify", "text": "Acute right popliteal vein DVT",
        "category": category, "notify_provider": True, "notify_patient": patient, "accession": ACCESSION,
        "study_instance_uid": STUDY, "source_refs": refs, "human_confirmation_required": True,
    }


@pytest.mark.parametrize("accession,category", [("SYN-ACC-B001", 1), ("SYN-ACC-C001", 3), ("SYN-ACC-D002", 2)])
def test_dispatch_excludes_ed_incidental_and_cancer_check_in(service, accession, category):
    class Model:
        async def complete(self, req):
            if req.messages[-1].role == "tool":
                return llm("Ready for review.")
            return llm("", ("propose_finding_dispatch", {
                "finding_summary": "Finding for review", "category": category, "notify_patient": True,
            }))

    with service(router=Model()) as client:
        result = client.post(PATH, json={"accession": accession, "text": "Notify the provider."}).json()
    assert result["ok"] and result["proposed_actions"][0]["notify_patient"] is False


@pytest.mark.parametrize("changed_ref", ["ImagingStudy/syn-img-a001", "Encounter/syn-enc-outpt-us"])
def test_dispatch_withholds_proposal_when_evidence_changes(service, monkeypatch, changed_ref):
    proposal_ready = False

    class Model:
        async def complete(self, req):
            nonlocal proposal_ready
            if req.messages[-1].role == "tool":
                proposal_ready = True
                return llm("Ready for review.")
            return llm("", ("propose_finding_dispatch", {"finding_summary": "DVT", "category": 2}))

    with service(router=Model()) as client:
        src = client.app.state.sources
        read = src.resource

        async def changed(ref, **kwargs):
            resource = await read(ref, **kwargs)
            if proposal_ready and ref == changed_ref:
                if ref.startswith("Encounter/"):
                    return {**resource, "class": {"code": "IMP"}}
                return {**resource, "description": "Changed study"}
            return resource

        monkeypatch.setattr(src, "resource", changed)
        result = client.post(PATH, json={"accession": ACCESSION, "text": "DVT, notify the provider"}).json()
    assert result["error"]["code"] == "EVIDENCE_REFUSED" and result["proposed_actions"] == []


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


async def test_wado_render_accepts_orthanc_password_and_sets_timeout(monkeypatch):
    seen = []

    def upstream(request):
        seen.append(request)
        assert request.headers["authorization"] == "Basic " + base64.b64encode(b"viewer:altpass").decode()
        timeout = request.extensions.get("timeout", {})
        assert timeout.get("read") == 6.0
        return httpx.Response(200, content=SEED_PNG, headers={"content-type": "image/png"})

    monkeypatch.delenv("ORTHANC_ADMIN_PASSWORD", raising=False)
    monkeypatch.setenv("ORTHANC_USERNAME", "viewer")
    monkeypatch.setenv("ORTHANC_PASSWORD", "altpass")
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        reader = WadoRender(client, "http://orthanc", seed_allowed=True)
        assert await reader.frame("2.25.1", "2.25.2", "2.25.3", 1, 1, "MR") == SEED_PNG
    assert len(seen) == 1


async def test_parallel_wado_preserves_order_and_atomic_tiles_on_failure():
    import asyncio
    from hilum.agents.radiologist.pacs_agent import PacsRequest, PacsTools, run_pacs
    from hilum.agents.radiologist.sources import Sources
    from hilum.agents.radiologist.turns import Turns
    from hilum.sdk.py import Ed25519KeyPair

    in_flight = 0
    max_in_flight = 0

    async def delayed_wado(req):
        nonlocal in_flight, max_in_flight
        if req.url.path.endswith("/rendered"):
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            await asyncio.sleep(0.015)
            in_flight -= 1
            return httpx.Response(200, content=SEED_PNG, headers={"content-type": "image/png"})
        if req.url.path.endswith("/series"):
            return httpx.Response(200, json=[{
                "0020000E": {"Value": ["2.25.100"]}, "00080060": {"Value": ["MR"]},
                "00200011": {"Value": [7]}, "0008103E": {"Value": ["T1 FLASH arterial"]},
            }])
        return httpx.Response(200, json=[
            {"00080018": {"Value": [f"2.25.100.{i}"]}, "00280008": {"Value": [1]}, "00200013": {"Value": [i]}}
            for i in range(1, 21)
        ])

    class Vision:
        mode = "live"

        def __init__(self):
            self.steps = 0

        async def complete(self, req):
            self.steps += 1
            if self.steps == 1:
                return llm("", ("inspect_series_frames", {"series_uid": "2.25.100", "mode": "coarse"}))
            if self.steps == 2:
                return llm("", ("inspect_series_frames", {"series_uid": "2.25.100", "mode": "dense", "center_candidate_id": "C04"}))
            if self.steps == 3:
                return llm("", ("jump_to_candidate", {"candidate_id": "D05"}))
            return llm("Ready.")

    async with httpx.AsyncClient(transport=httpx.MockTransport(delayed_wado)) as hc:
        src = Sources(hc, fhir="", orthanc="http://orthanc", seed_allowed=True)
        turns = Turns(src, AgentTraceRecorder(None), Vision(), Ed25519KeyPair.generate("rad-par"), "radiologist-agent", "test")
        res = await run_pacs(turns, PacsRequest(text="scroll to liver", accession="SYN-ACC-D002"), lambda _s: None)
    assert res["ok"]
    assert 2 <= max_in_flight <= 6
    assert [t["candidate_id"] for t in res["candidate_thumbnails"][:8]] == [f"C{i:02}" for i in range(1, 9)]
    assert [t["candidate_id"] for t in res["candidate_thumbnails"][8:]] == [f"D{i:02}" for i in range(1, 10)]

    # Mid-batch WADO error must leave tools.tiles completely untouched (atomic batch).
    count = 0

    async def failing_mid_batch(req):
        nonlocal count
        if req.url.path.endswith("/rendered"):
            count += 1
            if count == 4:
                return httpx.Response(503)
            return httpx.Response(200, content=SEED_PNG, headers={"content-type": "image/png"})
        return await delayed_wado(req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_mid_batch)) as hc:
        src = Sources(hc, fhir="", orthanc="http://orthanc", seed_allowed=True)
        study = await src.study(accession="SYN-ACC-D002")
        rows = await src.series(study, strict=True)
        req = PacsRequest(text="scroll to liver", accession="SYN-ACC-D002")
        tools = PacsTools(src, study, rows, req, "MR", WadoRender(hc, "http://orthanc", seed_allowed=True), lambda _s: None)
        out = await tools.call(ToolCall("c1", "inspect_series_frames", {"series_uid": "2.25.100", "mode": "coarse"}))
        assert out == {"error": "SOURCE_UNAVAILABLE"}
        assert tools.tiles == {}


async def test_parallel_qido_series_preserves_order():
    import asyncio
    from hilum.agents.radiologist.sources import Sources

    in_flight = 0
    max_in_flight = 0

    async def qido_10(req):
        nonlocal in_flight, max_in_flight
        if req.url.path.endswith("/series"):
            return httpx.Response(200, json=[
                {"0020000E": {"Value": [f"2.25.9.{n}"]}, "00080060": {"Value": ["MR"]},
                 "00200011": {"Value": [n]}, "0008103E": {"Value": [f"Series {n}"]}}
                for n in range(1, 11)
            ])
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.015)
        in_flight -= 1
        suid = req.url.path.split("/")[-2]
        return httpx.Response(200, json=[{"00080018": {"Value": [f"{suid}.1"]}, "00280008": {"Value": [1]}}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(qido_10)) as hc:
        src = Sources(hc, fhir="", orthanc="http://orthanc", seed_allowed=True)
        study = await src.study(accession="SYN-ACC-D002")
        rows = await src.series(study, strict=True)
    assert 2 <= max_in_flight <= 8
    assert [r["number"] for r in rows] == list(range(1, 11))
    assert all(r["instance_count"] == 1 for r in rows)


def test_disclosure_action_binds_deterministic_target_id(service):
    from hilum.sdk.py import subject_hash

    outside = "DiagnosticReport/syn-dr-d-outside-onc"

    class Model:
        async def complete(self, req):
            if req.messages[-1].role != "tool":
                return llm("", ("query_patient_chart", {"question": "Outside cancer history?"}))
            return llm(json.dumps({
                "reply_text": "Outside oncology report confirms known HCC.",
                "cited_refs": [outside],
                "proposed_actions": [
                    {"kind": "request_disclosure", "label": "Request disclosure", "text": "Stable follow-up MRI.", "source_refs": [outside]},
                ],
            }))

    with service(router=Model()) as client:
        res = client.post(PATH, json={"accession": "SYN-ACC-D002", "scenario_variant": "3A", "text": "Outside history?"}).json()
    assert res["ok"], res
    (action,) = res["proposed_actions"]
    assert action["gate_type"] == "disclosure"
    assert action["target_id"] == f"disclosure:{action['subject']['study_instance_uid']}"
    assert action["subject_hash"] == subject_hash(action["subject"])


def test_chart_reply_strips_fences_repairs_once_and_classifies_model_error(service):
    outside = "DiagnosticReport/syn-dr-d-outside-onc"
    valid_json = json.dumps({
        "reply_text": "Outside oncology report confirms known HCC.",
        "cited_refs": [outside],
        "proposed_actions": [],
    })

    # 1. Valid JSON wrapped in markdown code fence succeeds on first attempt.
    class FencedModel:
        mode = "live"
        calls = 0

        async def complete(self, req):
            self.calls += 1
            if req.messages[-1].role != "tool":
                return llm("", ("query_patient_chart", {"question": "History?"}))
            return llm(f"```json\n{valid_json}\n```")

    fenced = FencedModel()
    with service(router=fenced) as client:
        res = client.post(PATH, json={"accession": "SYN-ACC-D002", "scenario_variant": "3A", "text": "History?"}).json()
    assert res["ok"] and res["grounding_gate"] == "UNLOCKED" and fenced.calls == 2

    # 2. Malformed prose repaired on 1 bounded non-tool retry unlocks cleanly.
    class RepairModel:
        mode = "live"
        calls = 0

        async def complete(self, req):
            self.calls += 1
            if self.calls == 1:
                return llm("", ("query_patient_chart", {"question": "History?"}))
            if self.calls == 2:
                return llm("Not JSON at all.")
            assert req.tools == []
            return llm(valid_json)

    repaired = RepairModel()
    with service(router=repaired) as client:
        res = client.post(PATH, json={"accession": "SYN-ACC-D002", "scenario_variant": "3A", "text": "History?"}).json()
    assert res["ok"] and res["grounding_gate"] == "UNLOCKED" and repaired.calls == 3

    # 3. Unrepairable malformed output returns MODEL_OUTPUT_INVALID (not INVALID_PARAMS).
    class BrokenModel:
        mode = "live"

        async def complete(self, req):
            if req.messages[-1].role != "tool":
                return llm("", ("query_patient_chart", {"question": "History?"}))
            return llm("Still not JSON.")

    with service(router=BrokenModel()) as client:
        res = client.post(PATH, json={"accession": "SYN-ACC-D002", "scenario_variant": "3A", "text": "History?"}).json()
    assert not res["ok"] and res["error"]["code"] == "MODEL_OUTPUT_INVALID"
    assert not res["commands"] and not res["proposed_actions"]


def test_replay_miss_returns_honest_code_and_replay_badge_uses_strings(service):
    from hilum.agents.radiologist.turns import STRINGS
    from hilum.llm import ReplayMissError

    class Miss:
        mode = "replay"

        async def complete(self, req):
            raise ReplayMissError("missing cassette")

    with service(router=Miss()) as client:
        res = client.post(PATH, json={"accession": ACCESSION, "text": "Unrecorded command"}).json()
    assert not res["ok"] and res["error"]["code"] == "REPLAY_MISS"
    assert "Replay unavailable" in res["error"]["message"]

    class ReplayHit:
        mode = "replay"

        async def complete(self, req):
            if req.messages[-1].role == "tool":
                return LLMResponse("Done.", [], "openai", "gpt-6.2-sol", 5, {}, from_replay=True)
            uid = json.loads(req.messages[-1].content)["series_catalog"][0]["series_instance_uid"]
            return LLMResponse("", [ToolCall("c1", "select_series", {"series_uid": uid})], "openai", "gpt-6.2-sol", 5, {}, from_replay=True)

    with service(router=ReplayHit(), orthanc_url="http://orthanc", transport=httpx.MockTransport(qido)) as client:
        res = client.post(PATH, json={"accession": ACCESSION, "text": "Open series"}).json()
    assert res["ok"] and res["badge"] == STRINGS["replay_badge"]


def test_mixed_modality_ct_and_sr_allows_matching_current_modality(service):
    def mixed(req):
        if req.url.path.endswith("/series"):
            return httpx.Response(200, json=[
                {"0020000E": {"Value": ["2.25.200"]}, "00080060": {"Value": ["CT"]}, "00200011": {"Value": [1]}, "0008103E": {"Value": ["CTPA"]}},
                {"0020000E": {"Value": ["2.25.201"]}, "00080060": {"Value": ["SR"]}, "00200011": {"Value": [99]}, "0008103E": {"Value": ["Preliminary SR"]}},
            ])
        suid = req.url.path.split("/")[-2]
        return httpx.Response(200, json=[{"00080018": {"Value": [f"{suid}.1"]}, "00280008": {"Value": [1]}}])

    class SelectCT:
        async def complete(self, req):
            if req.messages[-1].role == "tool":
                return llm("Selected.")
            return llm("", ("select_series", {"series_uid": "2.25.200"}))

    with service(router=SelectCT(), orthanc_url="http://orthanc", transport=httpx.MockTransport(mixed)) as client:
        ok = client.post(PATH, json={"accession": "SYN-ACC-B001", "current_modality": "CT", "text": "Open CTPA"}).json()
        bad = client.post(PATH, json={"accession": "SYN-ACC-B001", "current_modality": "US", "text": "Open CTPA"}).json()
    assert ok["ok"] and ok["commands"][0]["params"] == {"series_instance_uid": "2.25.200"}
    assert not bad["ok"] and bad["error"]["code"] == "INVALID_PARAMS"


def test_pacs_turn_reserves_signing_budget_inside_outer_timeout(service):
    import time

    observed_remaining = []

    class BudgetCheck:
        async def complete(self, req):
            observed_remaining.append(req.deadline_monotonic - time.monotonic())
            if req.messages[-1].role == "tool":
                return llm("Selected.")
            uid = json.loads(req.messages[-1].content)["series_catalog"][0]["series_instance_uid"]
            return llm("", ("select_series", {"series_uid": uid}))

    with service(router=BudgetCheck(), orthanc_url="http://orthanc", transport=httpx.MockTransport(qido)) as client:
        res = client.post(PATH, json={"accession": ACCESSION, "text": "Open series"}).json()
    assert res["ok"]
    assert observed_remaining and max(observed_remaining) <= 22.5


def test_proactive_finding_prompt_removes_outreach_gate_and_preserves_invariants():
    from hilum.agents.radiologist.pacs_agent import SYSTEM

    assert "and asks for outreach" not in SYSTEM
    assert "patient has a dvt" in SYSTEM
    assert "patient has an acute saddle PE" in SYSTEM
    assert "patient has an indeterminate right adrenal nodule" in SYSTEM
    assert "Confirm & Notify" in SYSTEM
    assert "Omit attribution" in SYSTEM and "as stated by the radiologist" in SYSTEM
    assert "automatically for Category 1 or 2 outpatient" in SYSTEM and "notify only the provider" in SYSTEM


@pytest.mark.parametrize(
    "accession,text,summary,category,expected_patient",
    [
        ("SYN-ACC-A001", "patient has a dvt", "Acute right popliteal vein DVT", 2, True),
        ("SYN-ACC-B001", "patient has an acute saddle PE", "Acute saddle pulmonary embolism", 1, False),
        (
            "SYN-ACC-C001",
            "patient has an indeterminate right adrenal nodule",
            "Indeterminate right adrenal nodule",
            3,
            False,
        ),
    ],
)
def test_dispatch_finding_with_chart_query_exempts_chart_reply_json_and_unlocks(
    service, relay, accession, text, summary, category, expected_patient
):
    class ChartPlusDispatchModel:
        mode = "live"

        def __init__(self):
            self.calls = 0

        async def complete(self, req):
            self.calls += 1
            if self.calls == 1:
                return llm(
                    "",
                    ("query_patient_chart", {"question": "Check encounter and history"}),
                    ("propose_finding_dispatch", {"finding_summary": summary, "category": category}),
                )
            # Plain concise prose (NOT ChartReply JSON) must unlock directly without triggering a repair call.
            return llm(f"Prepared {summary} for radiologist Confirm & Notify.")

    recorded = []

    class CaptureTraces(AgentTraceRecorder):
        async def record(self, **kw):
            row = await super().record(**kw)
            recorded.append(row)
            return row

    router = ChartPlusDispatchModel()
    with service(router=router, traces=CaptureTraces(None)) as client:
        res = client.post(PATH, json={"accession": accession, "text": text}).json()
    assert res["ok"], res
    assert res["grounding_gate"] == "UNLOCKED"
    assert router.calls == 2
    assert not relay.requests
    assert res["reply_text"] == f"Prepared {summary} for radiologist Confirm & Notify."
    (action,) = res["proposed_actions"]
    assert action["kind"] == "dispatch_finding"
    assert action["text"] == summary
    assert action["category"] == category
    assert action["notify_patient"] is expected_patient
    assert action["human_confirmation_required"] is True
    assert any(r.tool_name == "query_patient_chart" and r.status == "OK" for r in recorded)
    assert any(r.tool_name == "propose_finding_dispatch" and r.status == "OK" for r in recorded)
    assert any(r.tool_name == "grounding_gate" and r.status == "UNLOCKED" for r in recorded)


def test_zero_tool_turn_returns_calm_fixed_clarification_while_failed_tool_keeps_guard(service):
    from hilum.agents.radiologist.pacs_agent import CLARIFICATION_MESSAGE

    class ZeroToolProseModel:
        async def complete(self, req):
            # Model tries to claim an unverified action in prose without invoking any tool.
            return llm("I switched to series 2 and notified the ordering clinician.")

    with service(router=ZeroToolProseModel()) as client:
        res = client.post(PATH, json={"accession": ACCESSION, "text": "Hello?"}).json()
    assert res["ok"] is True
    assert res["answer_kind"] == "clarification"
    assert res["reply_text"] == CLARIFICATION_MESSAGE
    assert "switched" not in res["reply_text"] and "No verified viewer action" not in res["reply_text"]
    assert res["commands"] == [] and res["proposed_actions"] == [] and res["grounding_gate"] is None

    class FailedToolModel:
        async def complete(self, req):
            if req.messages[-1].role == "tool":
                return llm("Done.")
            return llm("", ("unknown_tool", {"foo": "bar"}))

    with service(router=FailedToolModel()) as client:
        failed_res = client.post(PATH, json={"accession": ACCESSION, "text": "Do something invalid"}).json()
    assert failed_res["ok"] is False
    assert failed_res["error"]["code"] == "TOOL_NOT_PERMITTED"
    assert failed_res["reply_text"] == "No verified viewer action was applied."
    assert failed_res["grounding_gate"] == "REFUSED"


@pytest.mark.parametrize("pixels_first", [True, False])
def test_dispatch_finding_and_candidate_pixels_cannot_share_a_turn(service, pixels_first):
    class PixelsAndDispatchModel:
        async def complete(self, req):
            if req.messages[-1].role == "tool":
                return llm("Pixel-derived diagnosis: DVT.")
            calls = [
                ("inspect_series_frames", {"series_uid": SERIES, "mode": "coarse"}),
                ("propose_finding_dispatch", {"finding_summary": "Acute DVT", "category": 2}),
            ]
            if not pixels_first:
                calls.reverse()
            return llm("", *calls)

    with service(
        router=PixelsAndDispatchModel(),
        orthanc_url="http://orthanc",
        transport=httpx.MockTransport(qido),
    ) as client:
        res = client.post(PATH, json={"accession": ACCESSION, "text": "Inspect and dispatch DVT"}).json()
    assert res["ok"] is False
    assert res["error"]["code"] == "INVALID_PARAMS"
    assert res["proposed_actions"] == [] and res["commands"] == [] and res["grounding_gate"] == "REFUSED"


def test_conflicting_records_and_study_evidence_fails_closed(service, monkeypatch):
    class ChartPlusDispatchConflictModel:
        async def complete(self, req):
            if req.messages[-1].role != "tool":
                return llm(
                    "",
                    ("query_patient_chart", {"question": "Check encounter"}),
                    ("propose_finding_dispatch", {"finding_summary": "Acute right popliteal vein DVT", "category": 2}),
                )
            return llm("Prepared finding for confirmation.")

    with service(router=ChartPlusDispatchConflictModel()) as client:
        src = client.app.state.sources
        orig_verified_chart = src.verified_chart

        async def tampered_chart(study, variant=None):
            chart = await orig_verified_chart(study, variant)
            study_ref = f"ImagingStudy/{study['id']}"
            chart[study_ref] = {**chart[study_ref], "description": "Altered study copy"}
            return chart

        monkeypatch.setattr(src, "verified_chart", tampered_chart)
        res = client.post(PATH, json={"accession": ACCESSION, "text": "patient has a dvt"}).json()
    assert res["ok"] is False
    assert res["error"]["code"] == "INVALID_PARAMS"
    assert res["proposed_actions"] == [] and res["grounding_gate"] == "REFUSED"


@pytest.mark.parametrize("tool_name", ["select_series", "play_cine"])
def test_popliteal_images_prompt_emits_single_select_and_104_frame_us_cine(service, tool_name):
    pop_uid = "2.25.400"

    def qido_pop(request):
        if request.url.path.endswith("/series"):
            return httpx.Response(
                200,
                json=[
                    {
                        "0020000E": {"Value": [SERIES]},
                        "00080060": {"Value": ["US"]},
                        "00200011": {"Value": [1]},
                        "0008103E": {"Value": ["R common femoral vein, compression"]},
                    },
                    {
                        "0020000E": {"Value": [pop_uid]},
                        "00080060": {"Value": ["US"]},
                        "00200011": {"Value": [4]},
                        "0008103E": {"Value": ["R popliteal vein, compression"]},
                    },
                ],
            )
        if pop_uid in request.url.path:
            return httpx.Response(200, json=[{"00080018": {"Value": ["2.25.400.1"]}, "00280008": {"Value": [104]}}])
        return httpx.Response(200, json=[{"00080018": {"Value": ["2.25.4"]}, "00280008": {"Value": [100]}}])

    class Model:
        async def complete(self, req):
            if req.messages[-1].role == "tool":
                payload = json.loads(req.messages[-1].content)
                assert payload["planned_frames"] == 104
                if tool_name == "select_series":
                    assert payload["selected"] == pop_uid
                return llm("Opened right popliteal vein compression clip.")
            args = {"series_uid": pop_uid, "viewport_index": 0} if tool_name == "select_series" else {"series_uid": pop_uid}
            return llm("", (tool_name, args))

    with service(router=Model(), orthanc_url="http://orthanc", transport=httpx.MockTransport(qido_pop)) as client:
        res = client.post(
            PATH,
            json={"accession": ACCESSION, "text": "open right popliteal vein images"},
        ).json()
    assert res["ok"] and res["grounding_gate"] == "UNLOCKED"
    assert [c["command"] for c in res["commands"]] == ["selectSeries"]
    assert res["commands"][0]["params"] == {"series_instance_uid": pop_uid}
    assert res["cine_plan"] == {
        "study_instance_uid": STUDY,
        "series_instance_uid": pop_uid,
        "fps": 19,
        "window_preset": None,
        "frames": [{"sop_instance_uid": "2.25.400.1", "frame1": n} for n in range(1, 105)],
    }


def test_select_series_without_cine_keyword_keeps_cine_plan_none(service):
    class Model:
        async def complete(self, req):
            if req.messages[-1].role == "tool":
                return llm("Opened right great saphenous vein.")
            return llm("", ("select_series", {"series_uid": SERIES, "viewport_index": 0}))

    with service(router=Model(), orthanc_url="http://orthanc", transport=httpx.MockTransport(qido)) as client:
        res = client.post(
            PATH,
            json={"accession": ACCESSION, "text": "open the right great saphenous vein"},
        ).json()
    assert res["ok"] and res["grounding_gate"] == "UNLOCKED"
    assert [c["command"] for c in res["commands"]] == ["selectSeries"]
    assert res["cine_plan"] is None




