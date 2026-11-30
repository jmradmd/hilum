# SPDX-License-Identifier: Apache-2.0
"""Tests for the 7-family Healthcare Role Harness Arsenal & Ad-Hoc Scenario Sandbox."""

import json

import httpx
import pytest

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

        # Protocoling is built into EVERY radiologist harness; NEVER a standalone chest_rad_protocoling role.
        serialized = json.dumps(body).lower()
        assert "chest_rad_protocoling" not in serialized
        rad = families["radiologist"]
        assert "protocoling" in rad["built_in_capabilities"]
        assert rad["may_acknowledge"] is False
        assert set(rad["sub_harnesses"]) == {"abdominal", "chest", "neuro", "msk", "ir", "breast"}
        for sub_name, sub_spec in rad["sub_harnesses"].items():
            assert "protocoling" in sub_spec["built_in_capabilities"], sub_name

        # Exact sub-harnesses and accountable-receipt capabilities across families.
        assert set(families["ordering_provider"]["sub_harnesses"]) == {"ed", "hospitalist", "ortho", "oncology", "pcp"}
        assert families["ordering_provider"]["may_acknowledge"] is True
        assert set(families["np_pa"]["sub_harnesses"]) == {"ed", "ortho", "hospitalist", "oncology", "primary_care"}
        assert families["np_pa"]["may_acknowledge"] is True
        assert set(families["technologist"]["sub_harnesses"]) == {"ct", "us", "mri", "xray_fluoro"}
        assert families["technologist"]["may_acknowledge"] is False
        assert families["scheduler"]["may_acknowledge"] is False
        assert families["care_navigator"]["may_acknowledge"] is False
        assert families["patient"]["may_acknowledge"] is False
        assert families["patient"]["agent_actor_allowed"] is False


async def test_spawn_sandbox_supports_unscripted_combos_and_string_shorthand(nav_app):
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
        assert "protocoling" in rad_binding["built_in_capabilities"]
        np_binding = next(b for b in data["harnesses"] if b["family"] == "np_pa")
        assert np_binding["role"] == "ordering_provider"
        assert np_binding["may_acknowledge"] is True
        proxy_binding = next(b for b in data["harnesses"] if b["role"] == "patient_proxy")
        assert proxy_binding["family"] == "patient"
        assert proxy_binding["may_acknowledge"] is False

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
