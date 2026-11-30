"""Verify committed multi-turn data/replay/ cassettes and manifest integrity."""
import hashlib
import json

import pytest

from hilum.llm import LLMRequest, Message, ReplayMissError, ToolSpec
from hilum.llm.replay import ReplayStore


def test_replay_manifest_hashes_and_no_pending_cassettes(repo_root):
    replay_dir = repo_root / "data/replay"
    manifest = json.loads((replay_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "1.0.0"

    for wav in manifest["wav"]:
        path = replay_dir / wav["path"]
        assert path.is_file(), f"Missing WAV asset {wav['path']}"
        assert hashlib.sha256(path.read_bytes()).hexdigest() == wav["sha256"]

    cassettes = {c["path"]: c for c in manifest["cassettes"]}
    required = {
        "cassettes/hero.dvt-pe.medication.json",
        "cassettes/hero.dvt-pe.imaging.json",
        "cassettes/hero.dvt-pe.companion.json",
    }
    assert required <= set(cassettes.keys())

    for rel, row in cassettes.items():
        assert row["status"] == "recorded", f"Cassette {rel} is still {row['status']}"
        assert isinstance(row["sha256"], str) and len(row["sha256"]) == 64
        target = replay_dir / rel
        assert target.is_file(), f"Missing cassette file {rel}"
        raw = target.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == row["sha256"]
        data = json.loads(raw)
        assert data["exchanges"], f"Cassette {rel} has no recorded exchanges"

    # Medication and Imaging cassettes must contain multi-turn (Turn 1 tool call + Turn 2 answer) exchanges.
    for rel, expected_tool in (
        ("cassettes/hero.dvt-pe.medication.json", "read_chart"),
        ("cassettes/hero.dvt-pe.imaging.json", "ask_radiologist_agent"),
    ):
        exchanges = json.loads((replay_dir / rel).read_bytes())["exchanges"].values()
        has_tool_turn = any(
            any(tc["name"] == expected_tool for tc in ex["response"]["tool_calls"])
            for ex in exchanges
        )
        has_final_turn = any(
            not ex["response"]["tool_calls"] and bool(ex["response"]["text"].strip())
            for ex in exchanges
        )
        assert has_tool_turn, f"{rel} missing Turn-1 {expected_tool} tool call"
        assert has_final_turn, f"{rel} missing Turn-2 final answer"


def test_replay_store_hits_presets_and_raises_miss_on_unseen_question(repo_root):
    store = ReplayStore(repo_root / "data/replay")
    empty = {"type": "object", "properties": {}, "additionalProperties": False}
    tools = [
        ToolSpec("read_chart", "Read verified facts from the current patient's chart.", empty),
        ToolSpec("ask_radiologist_agent", "Delegate the current imaging question once.", empty),
    ]

    med_req = LLMRequest(
        messages=[
            Message("system", "Use read_chart for verified chart facts. Do not make treatment decisions."),
            Message("user", "Why was anticoagulation stopped?"),
        ],
        tools=tools,
        cassette_name="hero.dvt-pe.medication",
    )
    med_res = store.replay(med_req)
    assert med_res.from_replay is True
    assert med_res.tool_calls and med_res.tool_calls[0].name == "read_chart"

    img_req = LLMRequest(
        messages=[
            Message("system", "Use ask_radiologist_agent for imaging finding details and cite the verified clip."),
            Message("user", "Which ultrasound clip confirms the DVT?"),
        ],
        tools=tools,
        cassette_name="hero.dvt-pe.imaging",
    )
    img_res = store.replay(img_req)
    assert img_res.from_replay is True
    assert img_res.tool_calls and img_res.tool_calls[0].name in {"read_chart", "ask_radiologist_agent"}

    unseen = LLMRequest(
        messages=[
            Message("system", "Use read_chart for verified chart facts. Do not make treatment decisions."),
            Message("user", "Should we anticoagulate?"),
        ],
        tools=tools,
        cassette_name="provider.custom",
    )
    with pytest.raises(ReplayMissError):
        store.replay(unseen)
