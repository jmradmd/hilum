import json
import sqlite3
from uuid import uuid4

import pytest
from jsonschema import ValidationError

from openpacs.hanging import (
    CANONICAL_HANGING_PRESETS,
    CT_WINDOW_PRESETS,
    ProtocolStore,
    ViewerCommandError,
    compile_hanging_protocol,
    get_canonical_preset,
    interpret_utterance,
    make_command_failure,
    make_viewer_command,
    preview_hanging_protocol,
    resolve_window_preset,
    select_prior_study,
    validate_hanging_protocol,
    validate_viewer_command,
)

WINDOWS = {
    "liver": (150, 60),
    "lung": (1500, -600),
    "bone": (2000, 500),
    "soft_tissue": (400, 40),
    "pe": (700, 100),
    "abdomen": (400, 50),
    "mediastinum": (350, 50),
    "angio": (700, 200),
    "brain": (80, 40),
    "stroke": (40, 40),
    "subdural": (200, 80),
}
US_ERROR = {
    "code": "INVALID_PARAMS",
    "message": "CT Hounsfield window presets are not valid on US studies",
    "retryable": False,
}


@pytest.mark.parametrize(("preset", "window"), WINDOWS.items())
def test_ct_windows(preset, window):
    assert CT_WINDOW_PRESETS == WINDOWS
    assert resolve_window_preset(preset, modality="CT") == window
    with pytest.raises(ViewerCommandError) as caught:
        resolve_window_preset(preset, modality="us")
    assert vars(caught.value) == US_ERROR

    utterance = f'{preset.replace("_", " ")} window'
    command = interpret_utterance(utterance, "CT")
    validate_viewer_command(command)
    assert command["params"] == {"preset": preset}
    failure = interpret_utterance(utterance, "US")
    validate_viewer_command(failure)
    assert failure == make_command_failure("setWindowPreset", **US_ERROR)


@pytest.mark.parametrize("preset", ["default", "series_default"])
def test_defaults_preserve_dicom_voi_on_us(preset):
    assert resolve_window_preset(preset, modality="US") == (None, None)
    assert resolve_window_preset(preset, "US", window_width=[850, 600], window_center="20\\50") == (850, 20)
    command = interpret_utterance(f"{preset} window", "US")
    validate_viewer_command(command, modality="US")
    assert command["params"] == {"preset": "default"}


def test_numeric_hu_guard_on_build_and_execution():
    params = {"window_width": 120, "window_center": 50}
    command = make_viewer_command("setWindowPreset", params, modality="CT")
    assert resolve_window_preset(params, modality="CT") == (120, 50)
    with pytest.raises(ViewerCommandError) as build:
        make_viewer_command("setWindowPreset", params, modality="us")
    with pytest.raises(ViewerCommandError) as execute:
        validate_viewer_command(command, modality="US")
    assert vars(build.value) == vars(execute.value) == US_ERROR


@pytest.mark.parametrize(
    ("key", "rows", "columns", "scroll", "slots"),
    [
        ("cta-pe", 1, 2, False, ["current", "current"]),
        ("abdomen-ct-prior", 1, 2, True, ["current", "prior"]),
        ("liver-mri-multiphasic-prior", 2, 2, True, ["current", "current", "prior", "prior"]),
    ],
)
def test_canonical_presets(key, rows, columns, scroll, slots):
    assert set(CANONICAL_HANGING_PRESETS) == {
        "cta-pe", "abdomen-ct-prior", "liver-mri-multiphasic-prior",
    }
    default = get_canonical_preset(key)
    linked = get_canonical_preset(key, linked=True)
    for protocol in (default, linked):
        validate_hanging_protocol(protocol)
        assert json.loads(json.dumps(protocol)) == protocol
        assert protocol["layout"] == {"rows": rows, "columns": columns}
        assert [viewport["study"] for viewport in protocol["viewports"]] == slots
    assert default["sync"] == {"scroll": scroll, "voi": False}
    assert linked["sync"] == {"scroll": scroll, "voi": scroll}
    linked["viewports"][0]["match"]["description_tokens"].clear()
    assert get_canonical_preset(key) == default


@pytest.mark.parametrize("value", ["Protocol with 2.25.99 embedded", "UID:1.2.840.10008.1", lambda: 1])
def test_protocol_rejects_uids_and_callbacks(value):
    protocol = get_canonical_preset("cta-pe")
    protocol["viewports"][0]["match"]["description_tokens"].append(value)
    with pytest.raises(ValidationError):
        validate_hanging_protocol(protocol)
    with pytest.raises(ValidationError):
        make_viewer_command("openpacs.applyHangingProtocol", {"protocol": protocol})


def test_protocol_rejects_extra_keys():
    protocol = get_canonical_preset("cta-pe")
    protocol["viewports"][0]["callback"] = "apply"
    with pytest.raises(ValidationError):
        validate_hanging_protocol(protocol)


def series(number, description, **metadata):
    return {"series_instance_uid": f"2.25.{number}", "description": description, "series_number": number, **metadata}


def study(number, *series_list, modality="CT", description="CTA chest", study_date="20261005", **metadata):
    return {
        "study_instance_uid": f"2.25.100{number}", "patient_id": "SYN-P1",
        "modality": modality, "description": description, "study_date": study_date,
        "series": series_list, **metadata,
    }


def test_cta_mip_fallback_and_mip_precedence():
    protocol = get_canonical_preset("cta-pe")
    angio = series(1, "Angio", image_orientation_patient=[1, 0, 0, 0, 1, 0])
    lung = series(2, "Lung Axial")
    mip = series(3, "MIP", orientation="1\\0\\0\\0\\0\\1")
    plan = compile_hanging_protocol(protocol, study(1, angio, lung))
    left, right = plan["viewports"]
    assert plan["ready"]
    assert (left["series_instance_uid"], left["voi"]) == (angio["series_instance_uid"], "pe")
    assert right == {
        "slot": 1, "status": "matched", "study_instance_uid": "2.25.1001",
        "series_instance_uid": lung["series_instance_uid"], "voi": "lung", "voi_mode": "preset",
        "window_width": 1500, "window_center": -600, "fallback_applied": True,
    }
    right = preview_hanging_protocol(protocol, study(1, angio, lung, mip))["viewports"][1]
    assert right["series_instance_uid"] == mip["series_instance_uid"]
    assert right["voi"] == "pe" and not right["fallback_applied"]
    assert compile_hanging_protocol(protocol, study(1, angio))["ready"]


def test_ambiguous_match_is_not_resolved_by_series_number():
    protocol = get_canonical_preset("cta-pe")
    plan = compile_hanging_protocol(protocol, study(1, series(1, "Axial Angio"), series(2, "Axial CTPA")))
    assert not plan["ready"]
    assert plan["viewports"][0]["status"] == "ambiguous"
    assert plan["viewports"][0]["series_instance_uid"] is None
    assert plan["viewports"][0]["window_width"] is None


def test_case_d_four_unique_phase_matches_and_series_voi():
    protocol = get_canonical_preset("liver-mri-multiphasic-prior")
    def liver_study(number, accession, study_date):
        return study(
            number,
            series(number * 10 + 1, "T1 FLASH arterial", plane="axial", window_width=415, window_center=207),
            series(number * 10 + 2, "T1 FLASH portal", orientation=[1, 0, 0, 0, 1, 0]),
            series(number * 10 + 3, "T1 FLASH delayed", plane="axial"),
            modality="MR", description="MRI Liver", study_date=study_date, accession=accession,
        )

    current = liver_study(2, "SYN-ACC-D002", "2026-10-05")
    prior = liver_study(1, "SYN-ACC-D001", "2026-03-01")
    plan = compile_hanging_protocol(protocol, current, (prior,))
    assert plan["ready"]
    assert [slot["series_instance_uid"] for slot in plan["viewports"]] == [
        "2.25.21", "2.25.22", "2.25.11", "2.25.12",
    ]
    assert [(slot["window_width"], slot["window_center"]) for slot in plan["viewports"]] == [
        (415, 207), (None, None), (415, 207), (None, None),
    ]
    for slot in plan["viewports"]:
        assert (slot["status"], slot["voi"], slot["voi_mode"]) == ("matched", "series_default", "series_default")
        assert not slot["fallback_applied"]


def test_mri_fallback_and_missing_prior():
    protocol = get_canonical_preset("liver-mri-multiphasic-prior")
    current = study(1, series(1, "Axial T1"), series(2, "Axial T2"), modality="MR", description="Liver MRI")
    plan = preview_hanging_protocol(protocol, current)
    assert not plan["ready"]
    assert [slot["status"] for slot in plan["viewports"]] == ["matched", "matched", "missing", "missing"]
    assert [slot["fallback_applied"] for slot in plan["viewports"]] == [True, True, False, False]
    assert [slot["series_instance_uid"] for slot in plan["viewports"]] == ["2.25.1", "2.25.2", None, None]


def test_prior_strictly_earlier_matching_and_patient_guard():
    protocol = get_canonical_preset("abdomen-ct-prior")
    metadata = {"description": "CT abdomen"}
    current = study(1, series(1, "Axial Portal"), **metadata)
    best = study(2, series(2, "Axial Soft"), study_date="20261004", **metadata)
    old = study(3, study_date="20260801", **metadata)
    future = study(4, study_date="20261006", **metadata)
    same_day = study(5, **metadata)
    irrelevant = study(6, study_date="20261004")
    plan = compile_hanging_protocol(protocol, current, (future, same_day, irrelevant, old, best))
    assert plan["ready"]
    assert plan["viewports"][1]["study_instance_uid"] == best["study_instance_uid"]
    with pytest.raises(ViewerCommandError) as caught:
        select_prior_study(
            current, (best, {**old, "patient_id": "SYN-OTHER"}), protocol["prior"], protocol["study_match"],
        )
    assert caught.value.code == "PATIENT_MISMATCH"
    assert not caught.value.retryable


@pytest.mark.parametrize(
    ("text", "modality", "key", "linked"),
    [
        ("hang chest CT PE 1 by 2, axial angio and coronal MIP linked", "CT", "cta-pe", False),
        ("pull up PE layout", None, "cta-pe", False),
        ("CTA PE", None, "cta-pe", False),
        ("abdominal CT with prior linked", "CT", "abdomen-ct-prior", True),
        ("abdomen CT with prior unlinked", "CT", "abdomen-ct-prior", False),
        ("hang liver MRI multiphasic with prior", None, "liver-mri-multiphasic-prior", False),
        ("prior compare, VOI sync", "MR", "liver-mri-multiphasic-prior", True),
        ("compare with prior", "mr", "liver-mri-multiphasic-prior", False),
    ],
)
def test_interpreter_hanging_requests(text, modality, key, linked):
    command = interpret_utterance(text, modality)
    validate_viewer_command(command)
    assert command["command"] == "openpacs.applyHangingProtocol"
    assert command["params"]["protocol"] == get_canonical_preset(key, linked=linked)


@pytest.mark.parametrize(
    ("text", "command_name", "params"),
    [
        ("2 by 2", "setLayout", {"rows": 2, "columns": 2}),
        ("one by two", "setLayout", {"rows": 1, "columns": 2}),
        ('Save hanging protocol as "My Layout"', "saveHangingProtocol",
         {"name": "My Layout", "scope": "user", "overwrite": False}),
    ],
)
def test_interpreter_layout_and_save(text, command_name, params):
    command = interpret_utterance(text)
    validate_viewer_command(command)
    assert command["command"] == command_name
    assert command["params"] == params


def test_undo_and_unrecognized_utterances():
    command_id = str(uuid4())
    undo = interpret_utterance("undo", last_command_id=command_id)
    validate_viewer_command(undo)
    assert undo["command"] == "openpacs.undo"
    assert undo["params"] == {"command_id": command_id}
    failure = interpret_utterance("undo")
    validate_viewer_command(failure)
    assert failure["error"]["code"] == "INVALID_PARAMS"
    assert interpret_utterance("compare with prior", "US") is None


@pytest.mark.parametrize("use_file", [False, True])
def test_store_confirmation_duplicate_and_validation(tmp_path, use_file):
    path = tmp_path / "workspace.sqlite" if use_file else ":memory:"
    store = ProtocolStore(path)
    protocol = get_canonical_preset("cta-pe")
    try:
        with pytest.raises(PermissionError, match="HUMAN_GATE_REQUIRED"):
            store.save_protocol("My CTA", protocol)
        assert store.load_protocol("My CTA") is None

        store.save_protocol("My CTA", protocol, human_confirmed=True)
        assert store.load_protocol("My CTA") == {**protocol, "name": "My CTA"}
        with pytest.raises(sqlite3.IntegrityError):
            store.save_protocol("My CTA", protocol, human_confirmed=True)
        with pytest.raises(PermissionError, match="HUMAN_GATE_REQUIRED"):
            store.save_protocol("My CTA", protocol, overwrite=True)
        with pytest.raises(ValidationError):
            store.save_protocol("2.25.99", protocol, human_confirmed=True)
        with pytest.raises(ValueError):
            store.save_protocol("My CTA", protocol, scope="system", human_confirmed=True)
        replacement = get_canonical_preset("abdomen-ct-prior")
        store.save_protocol("My CTA", replacement, overwrite=True, human_confirmed=True)
        assert store.load_protocol("My CTA") == {**replacement, "name": "My CTA"}
    finally:
        store.close()
    if use_file:
        reopened = ProtocolStore(path)
        try:
            assert reopened.load_protocol("My CTA") == {**replacement, "name": "My CTA"}
        finally:
            reopened.close()
