import copy
import hashlib
import json
import wave

import pytest

from tests.conftest import json_response

WAVS = ("prior-compare-hang.wav", "liver-window.wav")
PRESETS = {"cta-pe": ("CT", ["current_axial_angio", "current_coronal_mip"]),
           "abdomen-ct-prior": ("CT", ["current_axial", "prior_axial"]),
           "liver-mri-multiphasic-prior": ("MR", ["current_arterial", "current_portal",
                                                   "prior_arterial", "prior_portal"])}


@pytest.mark.parametrize("name", WAVS)
def test_replay_pcm_and_manifest(repo_root, name):
    replay = repo_root / "data/replay"
    path = replay / "wav" / name
    raw = path.read_bytes()
    assert 0 < len(raw) < 8 * 1024**2
    with wave.open(str(path)) as audio:
        assert (audio.getframerate(), audio.getnchannels(), audio.getsampwidth(),
                audio.getcomptype()) == (16000, 1, 2, "NONE")
        frames = audio.getnframes()
        assert 0 < frames < 30 * 16000
        assert len(audio.readframes(frames)) == frames * 2
    manifest = json.loads((replay / "manifest.json").read_text())
    assert manifest["version"] == "1.0.0"
    entry, = [w for w in manifest["wav"] if w["path"] == "wav/" + name]
    assert entry["sha256"] == hashlib.sha256(raw).hexdigest()
    assert entry["duration_ms"] == round(frames / 16)


def test_cassette_slots(repo_root, hero):
    replay = repo_root / "data/replay"
    slots = json.loads((replay / "manifest.json").read_text())["cassettes"]
    assert len(slots) >= 2
    by_preset = {s["preset"]: s for s in slots if "preset" in s}
    assert {"Medication", "Imaging"} <= by_preset.keys()
    assert by_preset["Medication"]["expected_hops"] == 0
    assert by_preset["Imaging"]["expected_hops"] == 1
    for slot in slots:
        if "scenario" in slot:
            assert slot["scenario"] == hero["id"]
        if slot.get("preset") in hero["judge_presets"]:
            assert slot["question"] == hero["judge_presets"][slot["preset"]]
        path = replay / slot["path"]
        assert path.resolve().is_relative_to((replay / "cassettes").resolve())
        if slot["status"] == "pending":
            assert slot["sha256"] is None and not path.exists()
        else:
            assert slot["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_ct_window_presets(institution):
    viewer = institution["viewer"]
    assert viewer["ct_window_units"] == "HU"
    assert viewer["ct_window_fields"] == ["width", "center"]
    presets = {"liver": [150, 60], "lung": [1500, -600], "bone": [2000, 500],
               "soft_tissue": [400, 40], "pe": [700, 100]}
    for name, pair in presets.items():
        assert viewer["ct_windows"][name] == pair
    assert "US" in viewer["reject_ct_windows_on"]
    assert set(viewer["hanging_presets"]) == PRESETS.keys()


@pytest.mark.parametrize("name", PRESETS)
def test_hanging_schema_accepts_only_data(institution, schema_validator, name):
    preset = institution["viewer"]["hanging_presets"][name]
    modality, slots = PRESETS[name]
    assert preset["slots"] == slots
    rows, columns = preset["grid"]
    grid, voi = {"cta-pe": ([1, 2], "pe"), "abdomen-ct-prior": ([1, 2], "abdomen"),
                 "liver-mri-multiphasic-prior": ([2, 2], "series_default")}[name]
    assert preset["grid"] == grid and preset["voi"] == voi
    assert rows * columns == len(slots)
    viewports = []
    for slot in slots:
        study, *tokens = slot.split("_")
        plane = "coronal" if "coronal" in tokens else "axial"
        match = {"modality": modality, "plane": plane}
        details = [t for t in tokens if t != plane]
        if details:
            match["description_tokens"] = details
        viewports.append({"study": study, "match": match, "voi": preset["voi"]})
    protocol = {"name": name, "version": 2, "study_match": {"modality": modality},
                "prior": {"selector": preset.get("prior", "none")},
                "sync": {"scroll": preset["scroll_sync"], "voi": False},
                "layout": {"rows": rows, "columns": columns}, "viewports": viewports}
    validator = schema_validator("hanging-protocol.v2.schema.json")
    validator.validate(protocol)
    for field in ("study_instance_uid", "series_instance_uid", "callback"):
        invalid = copy.deepcopy(protocol)
        invalid["viewports"][0]["match"][field] = "2.25.100" if field.endswith("uid") else "onApply"
        assert not validator.is_valid(invalid)
    assert not validator.is_valid({**protocol, "callback": "onApply"})


@pytest.mark.live
@pytest.mark.parametrize("name", WAVS)
def test_transcribe(service, client, repo_root, name):
    path = repo_root / "data/replay/wav" / name
    reply = client.post(service("asr") + "/v1/transcribe", content=path.read_bytes(),
                        headers={"Content-Type": "audio/wav"})
    body = json_response(reply)
    assert body["text"].strip()
    assert 0 <= body["duration_ms"] < 12000
    assert "asr" in reply.headers["Server-Timing"].lower()


@pytest.mark.live
def test_case_d_hanging(service, client, schema_validator):
    response = client.post(service("radiologist") + "/r/v1/hanging/interpret", json={
        "text": "Hang liver MRI multiphasic with prior", "accession": "SYN-ACC-D002", "modality": "MR"})
    body = json_response(response)
    protocol = body["params"]["protocol"]
    assert body["command"] == "openpacs.applyHangingProtocol"
    schema_validator("hanging-protocol.v2.schema.json").validate(protocol)
    assert protocol["layout"] == {"rows": 2, "columns": 2}
    assert protocol["prior"]["selector"] == "most_recent_matching"
    assert [(v["study"], v["voi"]) for v in protocol["viewports"]] == [
        (study, "series_default") for study in ("current", "current", "prior", "prior")]
    for viewport, phase in zip(protocol["viewports"], ("arterial", "portal") * 2, strict=True):
        assert phase in viewport["match"]["description_tokens"]


@pytest.mark.live
def test_us_rejects_ct_window(service, client):
    response = client.post(service("radiologist") + "/r/v1/hanging/interpret", json={
        "text": "Liver window", "accession": "SYN-ACC-A001", "modality": "US"})
    assert response.status_code in (200, 400, 422)
    assert response.json()["error"]["code"] == "INVALID_PARAMS"
