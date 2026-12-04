"""T13 acceptance coverage for the three official tumor board harnesses."""

import ast
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from hilum.agents.tumor_board import (
    CoordinatorHarness, RadiologistContext, RadiologistHarness, SidecarEvidence, SubmitterHarness,
)
from hilum.agents.tumor_board.common import ArsenalToolRegistry, compute_deadline_at
from hilum_core.egress import EgressDeniedError
from hilum_core.grounding import V1V9Context
from hilum_core.jcs import subject_hash
from hilum_core.tumor_board.coordinator import VERDICT_MODE

ROOT = Path(__file__).resolve().parents[4]
CORE_SRC = ROOT / "packages/hilum-core/src"
ROLES = (SubmitterHarness, CoordinatorHarness, RadiologistHarness)
ROLE_FILES = ["_family.yaml", *(f"{role.role_id}.yaml" for role in ROLES)]
ALLOWED = (
    {"form.check_required", "calendar.cutoff_status", "request.duplicate_check", "request.status_render",
     "proposal.create"},
    {"deadlines.compute", "needs_you.build", "import.preview_diff", "clarification.template_fill",
     "episode.duplicate_candidates", "export.preflight_check", "proposal.create"},
    {"evidence.timeline_build", "citation.resolve_to_pin", "kos.import_proposals", "since_last_board.diff",
     "preflight.run", "proposal.create"},
)
HUMAN_TOOLS = {
    "gate.approve_review_attestation", "gate.confirm_identity", "gate.publish_agenda",
    "order.draft_service_request", "order.sign", "finding.notify_accountable_lip",
    "patient.message", "patient.disclose_result", "ack.close_accountable_receipt", "ehr.write",
}
DENIED = {"error": "TOOL_NOT_PERMITTED"}
INVALID = {"error": "INVALID_TOOL_ARGUMENTS"}
ABSTAINED = {"status": "abstained", "origin": "model"}
BOARD, PATIENT, AUTHORITY, EPISODE, APPEARANCE = ("a" * 64, "b" * 64, "c" * 64, "d" * 64, "e" * 64)
DATE = "2026-11-02"
LOCAL_URL = "http://127.0.0.1:11434"
CELL = ("lesion-1", "size", DATE, "episode-1")
DICOM = {"study_uid": "1.2.826.1", "series_uid": "1.2.826.1.1", "sop_uid": "1.2.826.1.1.1", "frame": 4}
DICOM_KEY = tuple(DICOM.values())
TEXT = "RUL/LLL — 4 × 2 mm."
REPORT = f"Synthetic report. {TEXT} End of report."
SUBJECT = {"board_ref_hash": BOARD, "appearance_ref_hash": APPEARANCE, "manifest_revision": 3}


@pytest.fixture(autouse=True)
def local_provider(monkeypatch):
    monkeypatch.setenv("OPENPACS_PHI_EGRESS_ALLOW", "ollama")


@pytest.fixture
def context():
    return V1V9Context("confirmed", "confirmed", SUBJECT, subject_hash(SUBJECT))


@pytest.fixture
def row():
    start = REPORT.index(TEXT)
    return {
        "lesion_id": CELL[0], "column": CELL[1], "study_date": CELL[2], "episode_id": CELL[3],
        "cell_value": TEXT, "status": "verified", "addendum_checked": True, "dicom_ref": DICOM.copy(),
        "verbatim_span": {
            "unit_id": "report-1", "raw_start": start, "raw_end": start + len(TEXT),
            "text": TEXT, "sha256": sha256(TEXT.encode("utf-8")).hexdigest(),
        },
    }


@pytest.fixture
def radiology_context(context, row):
    span = row["verbatim_span"]
    binding = SidecarEvidence(span["unit_id"], span["raw_start"], span["raw_end"], DICOM_KEY)
    return RadiologistContext(
        context.identity_status, context.episode_status, context.subject, context.expected_subject_hash,
        source_units={"report-1": REPORT}, case_dicom_index=frozenset({DICOM_KEY}),
        sidecar_cells={CELL: (binding,)},
    )


def test_t13_role_yaml_is_packaged_byte_for_byte():
    repo = ROOT / "config/roles/tumor_board"
    package = files("hilum_core").joinpath("roles", "tumor_board")
    expected = set(ROLE_FILES) | {"index.yaml"}
    assert {entry.name for entry in repo.iterdir()} == expected
    assert {entry.name for entry in package.iterdir() if entry.name.endswith(".yaml")} == expected
    for name in expected:
        raw = (repo / name).read_bytes()
        assert package.joinpath(name).read_bytes() == raw
        assert b"relevance_hint" not in raw
    assert yaml.safe_load((repo / "index.yaml").read_bytes())["files"] == ROLE_FILES
    family = yaml.safe_load((repo / "_family.yaml").read_bytes())
    assert family["role_id"] == "tumor_board.family"
    assert family["human_gates"] == ["review_attestation", "identity_confirmation", "agenda_publication"]
    assert HUMAN_TOOLS <= set(family["forbidden_tools"])
    assert not family["protocoling_builtin"] and family["may_acknowledge"] is False
    assert family["llm"] == {"enabled": False}


@pytest.mark.parametrize(("harness_type", "allowed"), tuple(zip(ROLES, ALLOWED, strict=True)))
async def test_t13_policy_defaults_and_tool_denial(harness_type, allowed):
    audit, handler = Mock(), AsyncMock()
    harness = harness_type(audit_hook=audit)
    registry = harness.registry
    assert isinstance(registry, ArsenalToolRegistry)
    assert harness.llm_enabled is False
    assert {spec.name for spec in registry.specs} == allowed
    yaml_doc = yaml.safe_load((ROOT / "config/roles/tumor_board" / f"{harness.role_id}.yaml").read_bytes())
    assert yaml_doc["role_id"] == yaml_doc["wire_role"] == harness.role_id
    assert yaml_doc["may_acknowledge"] is False and yaml_doc["llm"]["enabled"] is False
    foreign = set.union(*ALLOWED) - allowed
    assert registry.policy.forbidden_tools >= HUMAN_TOOLS | foreign
    for name in sorted(HUMAN_TOOLS | foreign | {"unlisted.tool"}):
        with pytest.raises(PermissionError):
            registry.register(SimpleNamespace(name=name, parameters={}), handler)
        assert await harness.call_tool(name, {}) == DENIED
    assert [call.args[0]["stage"] for call in audit.call_args_list] == ["register", "call"] * (
        len(HUMAN_TOOLS | foreign) + 1
    )
    handler.assert_not_called()
    assert await harness.call_tool("proposal.create", {
        "kind": "publish_agenda", "subject_hash": APPEARANCE, "human_gate": "agenda_publication",
    }) == INVALID


async def test_submitter_t13_tools_and_zero_llm():
    harness = SubmitterHarness()
    transport = Mock()
    with pytest.raises(PermissionError, match="^tb-submitter disables all LLM calls$"):
        SubmitterHarness(llm_enabled=True)
    with pytest.raises(PermissionError, match="^tb-submitter disables all LLM calls$"):
        harness.llm_slot({"question": "Synthetic question"}, transport=transport)
    transport.assert_not_called()
    call = harness.call_tool
    submission = {"board_ref_hash": BOARD, "patient_ref_hash": PATIENT, "assigning_authority_hash": AUTHORITY,
                  "question": "Review imaging"}
    assert await call("form.check_required", {"submission": submission}) == {
        "complete": True, "missing": [], "invalid": [],
    }
    assert await call("form.check_required", {"submission": submission | {"question": " "}}) == {
        "complete": False, "missing": ["MISSING_QUESTION"], "invalid": [],
    }
    assert await call("form.check_required", {"submission": submission | {"relevance_hint": "ignored"}}) == INVALID
    cutoff = {"meeting_start": "2026-03-09T09:00:00-04:00", "tzid": "America/New_York", "cutoff_offset": "-P1D"}
    assert await call("calendar.cutoff_status", cutoff | {"now": "2026-03-08T12:59:59Z"}) == {
        "status": "open", "cutoff_at": "2026-03-08T13:00:00Z",
    }
    assert (await call("calendar.cutoff_status", cutoff | {"now": "2026-03-08T13:00:00Z"}))["status"] == "closed"
    assert await call("request.duplicate_check", {"request_key": PATIENT, "submissions": [
        {"request_key": PATIENT, "request_id": "request-z", "status": "submitted"},
        {"request_key": PATIENT, "request_id": "request-a", "status": "withdrawn"},
        {"request_key": BOARD, "request_id": "request-b", "status": "submitted"},
    ]}) == {"duplicate": True, "pending_request_ids": ["request-z"]}
    view = {"request_id": "request-z", "status": "scheduled"}
    assert await call("request.status_render", view) == view
    assert await call("request.status_render", view | {"diagnosis": "Private synthetic diagnosis"}) == INVALID
    proposal = {"kind": "submit_for_review", "subject_hash": APPEARANCE}
    assert await call("proposal.create", proposal) == (
        proposal | {"quarantined": True, "advisory": True, "origin": "deterministic"}
    )


@pytest.mark.parametrize(("anchor", "offset", "due"), [
    ("2026-03-09T02:45:12.25-04:00", "-P1D", "2026-03-08T07:00:00Z"),
    ("2026-11-02T01:30:15.25-05:00", "-P1D", "2026-11-01T05:30:15.250000Z"),
    ("2026-03-09T09:00:00-04:00", "-P2D", "2026-03-07T14:00:00Z"),
    ("2026-03-09T09:00:00-04:00", "-P1D", "2026-03-08T13:00:00Z"),
    ("2026-03-08T09:00:00Z", "-PT4H", "2026-03-08T05:00:00Z"),
    ("2026-03-09T09:00:00-04:00", "-P1DT4H", "2026-03-08T09:00:00Z"),
])
async def test_coordinator_pr5_deadline_parity(anchor, offset, due):
    assert await CoordinatorHarness().call_tool("deadlines.compute", {
        "anchor_at": anchor, "tzid": "America/New_York", "offsets": [offset],
    }) == {"deadlines": [{"offset": offset, "due_at": due}]}


@pytest.mark.parametrize(("anchor", "offset"), [
    ("2026-03-09T09:00:00-05:00", "-P1D"), ("2026-03-09T09:00:00Z", "-PT0S"),
])
def test_deadline_rejects_wrong_time_zone_offset_and_zero(anchor, offset):
    with pytest.raises(ValueError):
        compute_deadline_at(anchor, "America/New_York", offset)


async def test_coordinator_t13_deterministic_tools():
    call = CoordinatorHarness().call_tool
    assert await call("needs_you.build", {
        "identity_status": "unmatched", "episode_status": "ambiguous",
        "imaging_available": False, "approaching_cutoff": True,
    }) == {"items": ["MISSING_IDENTITY", "UNCONFIRMED_EPISODE", "NEEDS_IMAGING", "CUTOFF_AT_RISK"]}
    entry = {"appearance_ref_hash": APPEARANCE, "episode_ref_hash": EPISODE, "status": "pending", "order_index": 1}
    assert await call("import.preview_diff", {
        "incoming_manifest": [entry | {"order_index": 2}, entry | {"appearance_ref_hash": BOARD}],
        "current_manifest": [entry, entry | {"appearance_ref_hash": PATIENT}],
    }) == {"added": [BOARD], "removed": [PATIENT],
           "changed": [{"appearance_ref_hash": APPEARANCE, "fields": ["order_index"]}]}
    assert await call("import.preview_diff", {"incoming_manifest": [entry, entry], "current_manifest": []}) == {
        "error": "DUPLICATE_APPEARANCE",
    }
    template = {"template_id": "missing_identity", "slots": {"appearance_ref_hash": APPEARANCE}}
    assert await call("clarification.template_fill", template) == {
        "template_id": "missing_identity", "clarification_code": "MISSING_IDENTITY", "parameters": template["slots"],
    }
    assert await call("clarification.template_fill", template | {"template_id": "custom"}) == INVALID
    assert await call("clarification.template_fill", template | {"slots": template["slots"] | {"text": "x"}}) == INVALID
    episode = {"episode_ref_hash": EPISODE, "patient_ref_hash": PATIENT, "assigning_authority_hash": AUTHORITY,
               "diagnosis_code": "C34", "site_code": "RUL"}
    assert await call("episode.duplicate_candidates", {"episode": episode, "candidates": [
        episode | {"episode_ref_hash": APPEARANCE}, episode | {"patient_ref_hash": BOARD},
        episode | {"episode_ref_hash": BOARD, "site_code": "LLL"}, episode,
    ]}) == {"candidate_episode_ref_hashes": [EPISODE, APPEARANCE]}
    preflight = {"identity_status": "confirmed", "episode_status": "single", "imaging_verified": True,
                 "review_attested": True}
    assert await call("export.preflight_check", preflight) == {"ready": True, "blockers": [], "advisory": True}
    assert await call("export.preflight_check", preflight | {"review_attested": False}) == {
        "ready": False, "blockers": ["REVIEW_NOT_ATTESTED"], "advisory": True,
    }
    proposal = {"kind": "review_duplicate", "subject_hash": APPEARANCE}
    assert await call("proposal.create", proposal) == proposal | {"advisory": True, "origin": "deterministic"}


@pytest.mark.parametrize("harness_type", (CoordinatorHarness, RadiologistHarness))
def test_model_requires_explicit_provider_endpoint_and_transport(harness_type):
    with pytest.raises(ValueError, match="explicit provider, endpoint_url, and transport"):
        harness_type(llm_enabled=True, endpoint_url=LOCAL_URL, transport=Mock())
    with pytest.raises(ValueError, match="explicit provider, endpoint_url, and transport"):
        harness_type(llm_enabled=True, provider="ollama", transport=Mock())
    with pytest.raises(ValueError, match="explicit provider, endpoint_url, and transport"):
        harness_type(llm_enabled=True, provider="ollama", endpoint_url=LOCAL_URL)


async def test_coordinator_disjoint_modes_and_exact_minimization(context):
    episode = replace(context, episode_status="ambiguous")
    transport = AsyncMock(return_value={"episode_verdict": "single_episode"})
    harness = CoordinatorHarness(llm_enabled=True, provider="ollama", endpoint_url=LOCAL_URL, transport=transport)
    allowed = {"question": "Review eligibility", "history": "Synthetic history", "diagnosis": "Code C34",
               "coordinator_notes": "Clarify the episode"}
    request = allowed | {
        "report_text": REPORT, "study_uid": DICOM["study_uid"], "dicom_refs": [DICOM],
        "mrn": "SYN-4816", "units": [{"report_text": REPORT, "relevance_hint": "priority"}],
        "relevance_hint": "priority", "extra": "discard",
    }
    with pytest.raises(PermissionError):
        await harness.llm_slot(request, context=episode)
    transport.assert_not_called()
    assert await harness.llm_slot(request, context=episode, mode=VERDICT_MODE) == {
        "episode_verdict": "single_episode", "origin": "model",
    }
    transport.assert_awaited_once_with(LOCAL_URL, allowed)
    transport.reset_mock()
    transport.return_value = {"episode_verdict": "single_episode", "flags": ["NEEDS_IMAGING"]}
    assert await harness.llm_slot(request, context=episode, mode=VERDICT_MODE) == ABSTAINED
    transport.assert_awaited_once_with(LOCAL_URL, allowed)

    for disallowed in (context, replace(context, episode_status="single")):
        transport.reset_mock()
        with pytest.raises(PermissionError):
            await harness.llm_slot(request, context=disallowed, mode=VERDICT_MODE)
        transport.assert_not_called()

    transport.return_value = {"flags": ["NEEDS_IMAGING"]}
    transport.reset_mock()
    assert await harness.llm_slot(request, context=context) == {"flags": ["NEEDS_IMAGING"], "origin": "model"}
    transport.assert_awaited_once_with(LOCAL_URL, allowed | {"mode": "ordinary_triage"})
    transport.return_value = {"flags": ["NEEDS_IMAGING"], "episode_verdict": "single_episode"}
    assert await harness.llm_slot(request, context=context) == ABSTAINED
    transport.return_value = '{"flags":[],"flags":["NEEDS_IMAGING"]}'
    assert await harness.llm_slot(request, context=context) == ABSTAINED


@pytest.mark.parametrize("change", [
    {"identity_status": "unmatched"}, {"identity_revoked": True}, {"case_withdrawn": True},
    {"expected_subject_hash": "f" * 64},
])
async def test_coordinator_both_modes_require_identity_and_subject_before_egress(context, change):
    transport = Mock()
    coordinator = CoordinatorHarness(llm_enabled=True, provider="ollama", endpoint_url=LOCAL_URL, transport=transport)
    for mode, episode in (("ordinary_triage", "confirmed"), (VERDICT_MODE, "ambiguous")):
        with pytest.raises(PermissionError):
            await coordinator.llm_slot({}, context=replace(context, episode_status=episode, **change), mode=mode)
    transport.assert_not_called()


async def test_coordinator_blocks_reembedded_sensitive_values_and_provider_switching(context):
    episode = replace(context, episode_status="ambiguous", source_units={"report-1": REPORT})
    transport = Mock()
    harness = CoordinatorHarness(llm_enabled=True, provider="ollama", endpoint_url=LOCAL_URL, transport=transport)
    for request in ({"history": REPORT}, {"question": "MRN SYN-4816"}, {"question": DICOM["study_uid"]},
                    {"history": {"report_text": REPORT}}, {"history": "SYN-4816", "mrn": "SYN-4816"}):
        with pytest.raises(PermissionError):
            await harness.llm_slot(request, context=episode, mode=VERDICT_MODE)
    always_fails = Mock(side_effect=RuntimeError("transport failed"))
    failing = CoordinatorHarness(llm_enabled=True, provider="ollama", endpoint_url=LOCAL_URL, transport=always_fails)
    with pytest.raises(RuntimeError, match="transport failed"):
        await failing.llm_slot({}, context=episode, mode=VERDICT_MODE)
    always_fails.assert_called_once()
    denied = CoordinatorHarness(llm_enabled=True, provider="gemini", endpoint_url="https://generativelanguage.googleapis.com", transport=transport)
    with pytest.raises(EgressDeniedError):
        await denied.llm_slot({}, context=episode, mode=VERDICT_MODE)
    transport.assert_not_called()


async def test_model_harnesses_enforce_destination_pin_and_mtls_before_dispatch(
    monkeypatch, context, radiology_context, row,
):
    monkeypatch.setenv("HILUM_EGRESS_MTLS_REQUIRED", "1")
    monkeypatch.setenv("HILUM_EGRESS_PINNED_HOSTS", "llm.hospital.internal:8443")
    coord_transport = Mock(return_value={"flags": ["NEEDS_IMAGING"]})
    rad_transport = Mock(return_value={"rows": [row]})

    unverified_coord = CoordinatorHarness(
        llm_enabled=True, provider="ollama", endpoint_url="https://llm.hospital.internal:8443",
        transport=coord_transport, mtls_verified=False,
    )
    unverified_rad = RadiologistHarness(
        llm_enabled=True, provider="ollama", endpoint_url="https://llm.hospital.internal:8443",
        transport=rad_transport, mtls_verified=False,
    )
    unpinned_rad = RadiologistHarness(
        llm_enabled=True, provider="ollama", endpoint_url="https://evil.example:8443",
        transport=rad_transport, mtls_verified=True,
    )
    with pytest.raises(EgressDeniedError):
        await unverified_coord.llm_slot({}, context=context)
    with pytest.raises(EgressDeniedError):
        await unverified_rad.llm_slot({}, context=radiology_context)
    with pytest.raises(EgressDeniedError):
        await unpinned_rad.llm_slot({}, context=radiology_context)
    coord_transport.assert_not_called()
    rad_transport.assert_not_called()

    verified_rad = RadiologistHarness(
        llm_enabled=True, provider="ollama", endpoint_url="https://llm.hospital.internal:8443",
        transport=rad_transport, mtls_verified=True,
    )
    assert await verified_rad.llm_slot({}, context=radiology_context) == {
        "status": "verified", "rows": [row], "origin": "model",
    }
    rad_transport.assert_called_once()
    assert rad_transport.call_args.args[0] == "https://llm.hospital.internal:8443"

    # A transport whose own endpoint_url or mtls_verified disagrees with the checked config is denied.
    mismatched_transport = Mock(return_value={"rows": [row]})
    mismatched_transport.endpoint_url = "https://evil.example:8443"
    mismatched_rad = RadiologistHarness(
        llm_enabled=True, provider="ollama", endpoint_url="https://llm.hospital.internal:8443",
        transport=mismatched_transport, mtls_verified=True,
    )
    with pytest.raises(EgressDeniedError):
        await mismatched_rad.llm_slot({}, context=radiology_context)
    mismatched_transport.assert_not_called()

    unverified_transport = Mock(return_value={"rows": [row]})
    unverified_transport.mtls_verified = False
    overridden_rad = RadiologistHarness(
        llm_enabled=True, provider="ollama", endpoint_url="https://llm.hospital.internal:8443",
        transport=unverified_transport, mtls_verified=True,
    )
    with pytest.raises(EgressDeniedError):
        await overridden_rad.llm_slot({}, context=radiology_context)
    unverified_transport.assert_not_called()


async def test_radiologist_t13_deterministic_tools(radiology_context, row):
    call = RadiologistHarness(context=radiology_context).call_tool
    study = {"unit_id": "study-1", "kind": "study", "study_date": DATE}
    old = {"unit_id": "report-1", "kind": "report", "study_date": "2026-10-12"}
    addendum = {"unit_id": "addendum-1", "kind": "addendum", "study_date": "2026-10-12", "event_date": DATE}
    lesion = {"unit_id": "lesion-1", "kind": "lesion", "study_date": DATE}
    assert await call("evidence.timeline_build", {"units": [study, lesion, addendum, old]}) == {
        "timeline": [old, addendum, lesion, study],
    }
    assert await call("evidence.timeline_build", {"units": [old | {"relevance_hint": "priority"}]}) == INVALID
    assert await call("since_last_board.diff", {"units": [study, lesion, addendum, old],
                                               "prior_board_date": "2026-10-20"}) == {
        "new_studies": [study], "new_addenda": [addendum], "new_lesions": [lesion],
    }
    span = row["verbatim_span"]
    pin = {key: value for key, value in span.items() if key != "text"}
    assert await call("citation.resolve_to_pin", {"verbatim_span": pin, "dicom_ref": DICOM}) == {
        "status": "verified", "verbatim_span": span, "dicom_ref": DICOM,
    }
    assert await call("citation.resolve_to_pin", {"verbatim_span": pin | {"sha256": BOARD}}) == {
        "error": "UNVERIFIED_CITATION",
    }
    assert await call("citation.resolve_to_pin", {"dicom_ref": DICOM | {"frame": 99}}) == {
        "error": "UNVERIFIED_CITATION",
    }
    assert await call("kos.import_proposals", {"dicom_refs": [DICOM]}) == {
        "proposals": [{"dicom_ref": DICOM, "advisory": True, "origin": "deterministic"}],
    }
    assert await call("kos.import_proposals", {"dicom_refs": [DICOM, DICOM | {"frame": 99}]}) == {
        "error": "UNVERIFIED_DICOM_REFERENCE",
    }
    args = {"report_unit_ids": ["report-1"], "dicom_refs": [DICOM]}
    assert await call("preflight.run", args) == {"ready": True, "blockers": [], "superseded_units": []}
    superseded = replace(radiology_context, superseded_units={"report-1": "addendum-1"})
    assert await RadiologistHarness(context=superseded).call_tool("preflight.run", args) == {
        "ready": False, "blockers": ["SUPERSEDING_ADDENDUM_MISSING"], "superseded_units": ["report-1"],
    }
    proposal = {"kind": "key_image", "subject_hash": APPEARANCE}
    assert await call("proposal.create", proposal | {"opt_in": False}) == {"error": "OPT_IN_REQUIRED"}
    assert await call("proposal.create", proposal | {"opt_in": True}) == (
        proposal | {"opt_in": True, "advisory": True, "origin": "deterministic"}
    )


@pytest.mark.parametrize("change", [
    {"episode_status": "ambiguous"}, {"identity_status": "unconfirmed"},
    {"identity_revoked": True}, {"case_withdrawn": True}, {"expected_subject_hash": "f" * 64},
    {"episode_status": "ambiguous", "slot_mode": VERDICT_MODE},
])
async def test_radiologist_zero_egress_firewall(radiology_context, change):
    transport = Mock()
    harness = RadiologistHarness(llm_enabled=True, provider="ollama", endpoint_url=LOCAL_URL, transport=transport)
    with pytest.raises(PermissionError):
        await harness.llm_slot({}, context=replace(radiology_context, **change))
    assert transport.call_count == 0


async def test_radiologist_verbatim_sidecar(radiology_context, row):
    transport = Mock(return_value={"rows": [row]})
    harness = RadiologistHarness(llm_enabled=True, provider="ollama", endpoint_url=LOCAL_URL, transport=transport)
    assert await harness.llm_slot({}, context=replace(radiology_context, identity_status="matched")) == {
        "status": "verified", "rows": [row], "origin": "model",
    }
    dispatched_url, request = transport.call_args.args
    assert dispatched_url == LOCAL_URL
    assert request["cells"][0]["candidates"][0]["verbatim_span"]["text"].encode("utf-8") == TEXT.encode("utf-8")
    assert "relevance_hint" not in str(request)
    assert "relevance_hint" not in str(await harness.llm_slot({}, context=radiology_context))
    for changes in (
        {"lesion_id": "lesion-2"}, {"column": "invented"}, {"study_date": "2026-10-01"},
        {"episode_id": "episode-2"}, {"cell_value": TEXT.replace("—", "-")},
        {"verbatim_span": row["verbatim_span"] | {"text": TEXT.replace("/", " and ")}},
        {"verbatim_span": row["verbatim_span"] | {"sha256": BOARD}},
        {"dicom_ref": DICOM | {"frame": 5}},
        {"dicom_ref": DICOM | {"relevance_hint": "hidden"}}, {"addendum_checked": False},
    ):
        transport.return_value = {"rows": [row | changes]}
        assert await harness.llm_slot({}, context=radiology_context) == ABSTAINED

    other_ref = DICOM | {"frame": 5}
    case_with_more_images = replace(radiology_context, case_dicom_index=frozenset({DICOM_KEY, tuple(other_ref.values())}))
    transport.return_value = {"rows": [row | {"dicom_ref": other_ref}]}
    assert await harness.llm_slot({}, context=case_with_more_images) == ABSTAINED


async def test_radiologist_superseding_addenda_and_clean_abstention(radiology_context, row):
    addendum = "RUL/LLL — 6 × 2 mm."
    key = (CELL[0], "addendum", CELL[2], CELL[3])
    case = replace(
        radiology_context, source_units=radiology_context.source_units | {"addendum-1": addendum},
        superseded_units={"report-1": "addendum-1"},
        sidecar_cells=radiology_context.sidecar_cells | {key: (SidecarEvidence("addendum-1", 0, len(addendum), DICOM_KEY),)},
    )
    transport = Mock(return_value={"rows": [row]})
    harness = RadiologistHarness(llm_enabled=True, provider="ollama", endpoint_url=LOCAL_URL, transport=transport)
    assert await harness.llm_slot({}, context=case) == ABSTAINED
    amended_row = row | {"column": "addendum", "cell_value": addendum, "verbatim_span": {
        "unit_id": "addendum-1", "raw_start": 0, "raw_end": len(addendum),
        "text": addendum, "sha256": sha256(addendum.encode("utf-8")).hexdigest(),
    }}
    clean = {name: row[name] for name in ("lesion_id", "column", "study_date", "episode_id")} | {
        "status": "abstained", "cell_value": None, "verbatim_span": None, "dicom_ref": None, "addendum_checked": False,
    }
    transport.return_value = {"rows": [row, amended_row]}
    assert await harness.llm_slot({}, context=case) == {
        "status": "verified", "origin": "model", "rows": [clean, amended_row],
    }
    transport.return_value = {"rows": [row, clean | {"column": "addendum"}]}
    assert await harness.llm_slot({}, context=case) == ABSTAINED | {"rows": [clean, clean | {"column": "addendum"}]}
    transport.return_value = {"rows": [row | {"status": "abstained"}]}
    assert await harness.llm_slot({}, context=case) == ABSTAINED | {"rows": [clean]}
    transport.return_value = {"rows": [deepcopy(row)]}
    ambiguous = replace(case, sidecar_cells={CELL: (*case.sidecar_cells[CELL], *case.sidecar_cells[key])})
    assert await harness.llm_slot({}, context=ambiguous) == ABSTAINED | {"rows": [clean]}


def test_zero_daemon_subprocess_and_declared_imports(tmp_path):
    allowed_core = {"jcs", "crypto", "grounding", "replay", "tool_policy", "egress"}
    for module in (CORE_SRC / "hilum_core/tumor_board").glob("*.py"):
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = ([f"hilum_core.{alias.name}" for alias in node.names]
                         if node.module == "hilum_core" else [node.module])
            else:
                continue
            for name in names:
                root = name.split(".")[0]
                assert (root in sys.stdlib_module_names or root in {"jsonschema", "yaml"}
                        or name in {f"hilum_core.{item}" for item in allowed_core}), (module.name, name)

    script = """
import sys
sys.path.insert(0, sys.argv[1])
from importlib.resources import files
from hilum_core.tumor_board import CoordinatorHarness, RadiologistHarness, SubmitterHarness

resources = files("hilum_core").joinpath("roles", "tumor_board")
for cls in (CoordinatorHarness, RadiologistHarness, SubmitterHarness):
    harness = cls()
    assert harness.registry.role_id == cls.role_id
    assert resources.joinpath(f"{cls.role_id}.yaml").is_file()
blocked = {"hilum", "fastapi", "psycopg", "uvicorn", "httpx", "pydicom", "openai", "anthropic", "google"}
assert not {name.partition(".")[0] for name in sys.modules} & blocked
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", script, str(CORE_SRC)], cwd=tmp_path,
                            text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
