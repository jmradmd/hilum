# SPDX-License-Identifier: Apache-2.0
"""Tests for the YAML-backed 7-family Healthcare Role Harness Arsenal & Ad-Hoc Scenario Sandbox."""

import ast
import json
import shutil

import httpx
import pytest
import yaml

from hilum.agents.navigator import app as nav_app_mod, arsenal, relay as nav_relay


@pytest.fixture
def nav_app(monkeypatch):
    monkeypatch.delenv("RELAY_URL", raising=False)
    monkeypatch.delenv("HILUM_DB_URL", raising=False)
    monkeypatch.delenv("NAVIGATOR_STATE_DIR", raising=False)
    monkeypatch.setenv("APP_PROFILE", "test")
    return nav_app_mod.create_app(service=nav_relay.Service())


async def test_arsenal_seven_family_taxonomy_and_builtin_protocoling(nav_app):
    transport = httpx.ASGITransport(app=nav_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        resp = await http.get("/nav/v1/arsenal/roles")
        assert resp.status_code == 200
        body = resp.json()
        families = body["families"]
        assert set(families) == {
            "radiologist",
            "ordering_provider",
            "np_pa",
            "technologist",
            "scheduler",
            "care_navigator",
            "patient",
        }
        assert len(body["roles"]) == 7
        assert {row["family_id"] for row in body["roles"]} == set(families)

        # Protocoling is built into EVERY radiologist harness; NEVER a standalone chest_rad_protocoling role.
        serialized = json.dumps(body).lower()
        assert "chest_rad_protocoling" not in serialized
        assert "chest rad protocoling" not in serialized

        rad = families["radiologist"]
        assert rad["protocoling_builtin"] is True
        assert "protocoling" in rad["built_in_capabilities"]
        assert rad["may_acknowledge"] is False
        assert set(rad["sub_harnesses"]) == {"abdominal", "chest", "neuro", "msk", "ir", "breast"}
        assert len(rad["sub_harnesses"]) == 6
        for sub_name, sub_spec in rad["sub_harnesses"].items():
            assert sub_spec["protocoling_builtin"] is True, sub_name
            assert "protocoling" in sub_spec["built_in_capabilities"], sub_name
            assert sub_spec["may_acknowledge"] is False, sub_name

        # Exclusivity: protocoling_builtin must be False on EVERY non-radiologist family and sub-harness.
        for fam_name, fam_spec in families.items():
            if fam_name == "radiologist":
                continue
            assert fam_spec["protocoling_builtin"] is False, fam_name
            assert "protocoling" not in fam_spec["built_in_capabilities"], fam_name
            for sub_name, sub_spec in fam_spec["sub_harnesses"].items():
                assert sub_spec["protocoling_builtin"] is False, f"{fam_name}/{sub_name}"
                assert "protocoling" not in sub_spec["built_in_capabilities"], f"{fam_name}/{sub_name}"

        # Exact sub-harnesses, credentials, and accountable-receipt capabilities across families.
        assert set(families["ordering_provider"]["sub_harnesses"]) == {"ed", "hospitalist", "ortho", "oncology", "pcp"}
        assert families["ordering_provider"]["may_acknowledge"] is True
        assert families["ordering_provider"]["credentials"] == ["MD", "DO"]
        assert families["ordering_provider"]["yaml_family"] == "md-do"

        assert set(families["np_pa"]["sub_harnesses"]) == {"ed", "ortho", "hospitalist", "oncology", "primary_care"}
        assert families["np_pa"]["may_acknowledge"] is True
        assert families["np_pa"]["credentials"] == ["NP", "PA"]
        assert families["np_pa"]["yaml_family"] == "np-pa"

        assert set(families["technologist"]["sub_harnesses"]) == {"ct", "us", "mri", "xray_fluoro"}
        assert families["technologist"]["may_acknowledge"] is False
        assert families["technologist"]["yaml_family"] == "rad-tech"

        assert families["scheduler"]["may_acknowledge"] is False
        assert families["care_navigator"]["may_acknowledge"] is False
        assert families["care_navigator"]["yaml_family"] == "navigator"
        assert families["patient"]["may_acknowledge"] is False
        assert families["patient"]["agent_actor_allowed"] is False


def test_arsenal_loads_every_yaml_on_disk_as_single_source_of_truth(tmp_path):
    disk_yamls = sorted(
        p for p in arsenal.ARSENAL_DIR.rglob("*.yaml") if p.name != "index.yaml"
    )
    assert len(disk_yamls) == 27  # 7 _family.yaml + 20 sub-harness YAMLs
    assert len(arsenal.HARNESSES) == len(disk_yamls)

    # Every disk YAML role_id is loaded and its protocoling_builtin matches radiologist exclusivity.
    rad_subs = 0
    for path in disk_yamls:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        role_id = raw["role_id"]
        assert role_id in arsenal.HARNESSES
        assert "chest_rad_protocoling" not in path.read_text(encoding="utf-8").lower()
        if raw["family"] == "radiologist":
            assert raw["protocoling_builtin"] is True
            if raw["sub_harness"] is not None:
                rad_subs += 1
        else:
            assert raw["protocoling_builtin"] is False
    assert rad_subs == 6

    # Prove dynamic loading from YAML (not a hardcoded Python family dict) using a mutated temp copy.
    temp_arsenal = tmp_path / "arsenal"
    shutil.copytree(arsenal.ARSENAL_DIR, temp_arsenal)
    chest_path = temp_arsenal / "radiologist/chest.yaml"
    chest_doc = yaml.safe_load(chest_path.read_text(encoding="utf-8"))
    chest_doc["display_name"] = "Radiologist - Chest Dynamic Proof"
    chest_path.write_text(yaml.safe_dump(chest_doc, sort_keys=False), encoding="utf-8")

    loaded_families, loaded_harnesses, version = arsenal.load_arsenal(temp_arsenal)
    assert version == arsenal.ARSENAL_VERSION
    assert len(loaded_harnesses) == len(disk_yamls)
    assert loaded_families["radiologist"]["sub_harnesses"]["chest"]["display_name"] == "Radiologist - Chest Dynamic Proof"

    # Static AST check: arsenal.py uses yaml.safe_load and does not hardcode sub-harness specialty tuples.
    source = (arsenal.ROOT / "hilum/agents/navigator/arsenal.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    string_literals = {
        node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    for sub in ("abdominal", "neuro", "msk", "breast", "hospitalist", "oncology", "xray_fluoro"):
        assert sub not in string_literals, f"Hardcoded sub-harness literal {sub!r} found in arsenal.py"


def test_arsenal_fails_closed_on_policy_mismatch_or_forbidden_role(tmp_path):
    temp_arsenal = tmp_path / "arsenal_bad_ack"
    shutil.copytree(arsenal.ARSENAL_DIR, temp_arsenal)
    nav_path = temp_arsenal / "navigator/_family.yaml"
    nav_doc = yaml.safe_load(nav_path.read_text(encoding="utf-8"))
    nav_doc["may_acknowledge"] = True
    nav_path.write_text(yaml.safe_dump(nav_doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(ValueError, match="may_acknowledge mismatch"):
        arsenal.load_arsenal(temp_arsenal)

    temp_proto = tmp_path / "arsenal_bad_proto"
    shutil.copytree(arsenal.ARSENAL_DIR, temp_proto)
    chest_path = temp_proto / "radiologist/chest.yaml"
    chest_doc = yaml.safe_load(chest_path.read_text(encoding="utf-8"))
    chest_doc["role_id"] = "chest_rad_protocoling"
    chest_path.write_text(yaml.safe_dump(chest_doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(ValueError, match="Forbidden standalone protocoling role"):
        arsenal.load_arsenal(temp_proto)


def test_dockerfile_packages_config_roles_arsenal_and_pyyaml():
    dockerfile = (arsenal.ROOT / "hilum/agents/navigator/Dockerfile").read_text(encoding="utf-8")
    assert "pyyaml" in dockerfile
    assert "COPY config config" in dockerfile
    assert arsenal.ARSENAL_DIR == arsenal.ROOT / "config/roles/arsenal"


async def test_spawn_sandbox_supports_unscripted_combos_and_yaml_aliases(nav_app):
    transport = httpx.ASGITransport(app=nav_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        # String shorthand + sub_harnesses dict (wire contract #73).
        resp = await http.post(
            "/nav/v1/arsenal/spawn-sandbox",
            json={
                "roles": ["radiologist", "np_pa", "technologist", "scheduler", "patient_proxy"],
                "sub_harnesses": {"radiologist": "neuro", "np_pa": "oncology", "technologist": "mri"},
                "accession": "SYN-ACC-ADHOC1",
                "category": 2,
                "scenario_id": "adhoc.neuro-mri-coord",
            },
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["ok"] is True
        assert data["sandbox_id"] == data["thread_id"]
        assert len(data["participants"]) == 5
        assert len(data["harnesses"]) == 5
        rad_binding = next(b for b in data["harnesses"] if b["family"] == "radiologist")
        assert rad_binding["sub_harness"] == "neuro"
        assert rad_binding["role_id"] == "radiologist.neuro"
        assert rad_binding["protocoling_builtin"] is True
        assert "protocoling" in rad_binding["built_in_capabilities"]
        np_binding = next(b for b in data["harnesses"] if b["family"] == "np_pa")
        assert np_binding["role"] == "ordering_provider"
        assert np_binding["role_id"] == "np-pa.oncology"
        assert np_binding["protocoling_builtin"] is False
        assert np_binding["may_acknowledge"] is True
        proxy_binding = next(b for b in data["harnesses"] if b["role"] == "patient_proxy")
        assert proxy_binding["family"] == "patient"
        assert proxy_binding["protocoling_builtin"] is False
        assert proxy_binding["may_acknowledge"] is False

        # YAML family aliases (md-do, np-pa, rad-tech, navigator) and YAML sub-harness aliases (pcp, xray-fluoro).
        yaml_resp = await http.post(
            "/nav/v1/arsenal/spawn-sandbox",
            json={
                "roles": ["md-do", "np-pa", "rad-tech", "navigator"],
                "sub_harnesses": {"md-do": "ed", "np-pa": "pcp", "rad-tech": "xray-fluoro"},
                "accession": "SYN-ACC-YAML1",
                "category": 3,
            },
        )
        assert yaml_resp.status_code == 201
        ydata = yaml_resp.json()
        by_fam = {b["family"]: b for b in ydata["harnesses"]}
        assert by_fam["ordering_provider"]["role_id"] == "md-do.ed"
        assert by_fam["np_pa"]["sub_harness"] == "primary_care"
        assert by_fam["np_pa"]["role_id"] == "np-pa.pcp"
        assert by_fam["technologist"]["sub_harness"] == "xray_fluoro"
        assert by_fam["technologist"]["role_id"] == "rad-tech.xray-fluoro"
        assert by_fam["care_navigator"]["role_id"] == "navigator.general"

        # Rejecting non-existent standalone chest_rad_protocoling role.
        rejected = await http.post(
            "/nav/v1/arsenal/spawn-sandbox",
            json={"roles": ["chest_rad_protocoling"]},
        )
        assert rejected.status_code == 422

        # Rejecting patient agent actor (patients are human-only in roles.json).
        bad_actor = await http.post(
            "/nav/v1/arsenal/spawn-sandbox",
            json={"roles": [{"family": "patient", "actor_type": "agent"}]},
        )
        assert bad_actor.status_code == 422
