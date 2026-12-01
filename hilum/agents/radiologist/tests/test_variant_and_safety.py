"""Red-to-green tests for Seed #5 live-HAPI 3A isolation, N3 VariantStore, N11 fail-closed, and consult/relay hardening."""

import json
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest

from hilum.agents.radiologist import consult
from hilum.agents.radiologist.relay import Relay, RoleWorker
from hilum.agents.radiologist.sources import OUTSIDE_REFS, ROOT, Sources
from hilum.llm import LLMProviderError, LLMResponse, ToolCall
from hilum.relay import crypto
from hilum.sdk.py import sign_envelope, verify_envelope_or_raise

from .conftest import PROVIDER, RAD
from .test_events import envelope

OUTSIDE_DR = "DiagnosticReport/syn-dr-d-outside-onc"
OUTSIDE_DOC = "DocumentReference/syn-doc-d-outside-onc"
PACS_PATH = "/r/v1/pacs-agent/turn"


def llm(text="", *calls):
    return LLMResponse(
        text,
        [ToolCall(f"c{i}", name, args) for i, (name, args) in enumerate(calls, 1)],
        "openai",
        "gpt-6.2-sol",
        15,
        {"service_tier": "priority"},
    )


def _outside_resources():
    path = ROOT / "data/seed/variants/d-outside-report.fhir.json"
    return {
        f"{e['resource']['resourceType']}/{e['resource']['id']}": e["resource"]
        for e in json.loads(path.read_bytes())["entry"]
    }


async def test_seed5_versioned_outside_refs_never_hit_hapi_or_leak_into_3b():
    outside_docs = _outside_resources()
    hapi_hits = []

    def mock_hapi(req):
        hapi_hits.append(str(req.url))
        path = req.url.path.removeprefix("/fhir/")
        if path == OUTSIDE_DR + "/_history/1":
            return httpx.Response(200, json={**outside_docs[OUTSIDE_DR], "meta": {"versionId": "1"}})
        return httpx.Response(404, json={"resourceType": "OperationOutcome"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_hapi)) as http:
        src = Sources(http, fhir="http://hapi-fhir:8080/fhir", orthanc="", seed_allowed=True)
        # 3A unversioned resolves cleanly from cached variant fixture without touching HAPI.
        res = await src.resource(OUTSIDE_DR, scenario_variant="3A", strict=True)
        assert res["id"] == "syn-dr-d-outside-onc"
        assert hapi_hits == []

        # 3A versioned ref must NOT fall through to HAPI (raises ValueError on unversioned fixture).
        with pytest.raises(ValueError, match="version"):
            await src.resource(OUTSIDE_DR + "/_history/1", scenario_variant="3A", strict=True)
        assert hapi_hits == []

        # 3B versioned ref must NEVER bypass OUTSIDE_REFS even if HAPI erroneously serves it with 200.
        with pytest.raises(ValueError, match="Outside report"):
            await src.resource(OUTSIDE_DR + "/_history/1", scenario_variant="3B", strict=True)
        assert hapi_hits == []


def test_seed5_live_hapi_3a_unlocks_and_3b_strips_hapi_outside_leak(service, relay):
    relay.thread.update(accession="SYN-ACC-D002", patient_ref="Patient/syn-patient-cased")
    outside_docs = _outside_resources()
    seed_resources = {}
    for path in sorted((ROOT / "data/seed").glob("case-*-fhir.json")):
        for entry in json.loads(path.read_bytes())["entry"]:
            r = entry["resource"]
            seed_resources[f"{r['resourceType']}/{r['id']}"] = r
    hapi_outside_hits = []

    def transport(req):
        if req.url.host == "hapi-fhir":
            path = req.url.path.removeprefix("/fhir/")
            if any(path.startswith(ref) for ref in OUTSIDE_REFS):
                hapi_outside_hits.append(path)
                return httpx.Response(404, json={"resourceType": "OperationOutcome"})
            if "/" in path:
                r = seed_resources.get(path)
                return httpx.Response(200, json=r) if r else httpx.Response(404)
            # Intentionally include OUTSIDE_REFS in HAPI search bundle to prove 3B strips them!
            entries = [
                {"resource": r}
                for r in [*seed_resources.values(), *outside_docs.values()]
                if r["resourceType"] == path
                and (r.get("subject") or r.get("patient") or {}).get("reference") == "Patient/syn-patient-cased"
            ]
            return httpx.Response(200, json={"resourceType": "Bundle", "type": "searchset", "entry": entries})
        return relay.request(req)

    class Model:
        async def complete(self, req):
            if req.messages[-1].role != "tool":
                return llm("", ("query_patient_chart", {"question": "Outside cancer history?"}))
            records = json.loads(req.messages[-1].content)["records"]
            known = OUTSIDE_DR in records
            ref = OUTSIDE_DR if known else "ImagingStudy/syn-img-d001"
            kind = "request_disclosure" if known else "hold_in_draft"
            return llm(
                json.dumps(
                    {
                        "reply_text": "Known outside oncology report reviewed." if known else "No outside oncology report.",
                        "cited_refs": [ref],
                        "proposed_actions": [{"kind": kind, "label": kind, "text": "Coordinate review.", "source_refs": [ref]}],
                    }
                )
            )

    with service(
        router=Model(),
        fhir_base="http://hapi-fhir:8080/fhir",
        transport=httpx.MockTransport(transport),
    ) as client:
        headers = {"Authorization": relay.token()}
        # 3A unlocks via ClinicalGroundingGate with live HAPI up and 0 HAPI reads for OUTSIDE_REFS.
        res_3a = client.post(
            PACS_PATH,
            headers=headers,
            json={"accession": "SYN-ACC-D002", "thread_id": relay.tid, "scenario_variant": "3A", "text": "Any cancer history?"},
        ).json()
        assert res_3a["ok"] and res_3a["grounding_gate"] == "UNLOCKED"
        assert OUTSIDE_DR in res_3a["cited_refs"]
        assert hapi_outside_hits == []

        # 3B strips OUTSIDE_REFS even when HAPI search bundle erroneously includes them.
        res_3b = client.post(
            PACS_PATH,
            headers=headers,
            json={"accession": "SYN-ACC-D002", "thread_id": relay.tid, "scenario_variant": "3B", "text": "Any cancer history?"},
        ).json()
        assert res_3b["ok"] and res_3b["grounding_gate"] == "UNLOCKED"
        assert OUTSIDE_DR not in res_3b["cited_refs"] and OUTSIDE_DOC not in res_3b["cited_refs"]
        assert hapi_outside_hits == []


def test_n3_threadless_3a_never_leaks_to_fresh_thread_and_3b_rejects_client_3a(service, relay):
    relay.thread.update(accession="SYN-ACC-D002", patient_ref="Patient/syn-patient-cased")
    observed_outside = []

    class Model:
        async def complete(self, req):
            if req.messages[-1].role != "tool":
                return llm("", ("query_patient_chart", {"question": "Any cancer history?"}))
            records = json.loads(req.messages[-1].content)["records"]
            known = OUTSIDE_DR in records
            observed_outside.append(known)
            ref = OUTSIDE_DR if known else "ImagingStudy/syn-img-d001"
            return llm(json.dumps({"reply_text": "Reviewed chart.", "cited_refs": [ref], "proposed_actions": []}))

    with service(router=Model()) as client:
        headers = {"Authorization": relay.token()}
        # Thread-less 3A write MUST NOT leak to an explicit fresh thread_id.
        assert client.post(
            "/r/v1/demo/scenario-variant",
            headers=headers,
            json={"accession": "SYN-ACC-D002", "variant": "3A", "policy_preset": "NY"},
        ).status_code == 200
        res = client.post(
            PACS_PATH,
            headers=headers,
            json={"accession": "SYN-ACC-D002", "thread_id": relay.tid, "text": "Any cancer history?"},
        ).json()
        assert res["ok"] and OUTSIDE_DR not in res["cited_refs"]
        assert observed_outside == [False]

        # Persist 3B on relay.tid; stale client sending scenario_variant="3A" MUST fail closed (409).
        assert client.post(
            "/r/v1/demo/scenario-variant",
            headers=headers,
            json={"thread_id": relay.tid, "accession": "SYN-ACC-D002", "variant": "3B", "policy_preset": "TX"},
        ).status_code == 200
        conflict_pacs = client.post(
            PACS_PATH,
            headers=headers,
            json={"accession": "SYN-ACC-D002", "thread_id": relay.tid, "scenario_variant": "3A", "text": "History?"},
        )
        assert conflict_pacs.status_code == 409
        conflict_qa = client.post(
            "/r/v1/chart-qa",
            headers=headers,
            json={"accession": "SYN-ACC-D002", "thread_id": relay.tid, "scenario_variant": "3A", "question": "Cancer?"},
        )
        assert conflict_qa.status_code == 409


async def test_n3_variant_store_persists_to_postgres_across_restarts(monkeypatch, relay):
    from hilum.agents.radiologist.delivery import VariantStore

    relay.thread.update(accession="SYN-ACC-D002", patient_ref="Patient/syn-patient-cased")
    pg_rows = {}
    sql_log = []

    class FakeCursor:
        def __init__(self, row):
            self._row = row

        async def fetchone(self):
            return self._row

    class FakeConn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        @asynccontextmanager
        async def transaction(self):
            yield

        async def execute(self, sql, params=None):
            sql_log.append(sql)
            if "INSERT INTO radiologist_scenario_variants" in sql:
                tid, acc, var, preset = params
                pg_rows[tid] = (acc, var, preset)
                return FakeCursor(None)
            if "SELECT accession, variant, policy_preset FROM radiologist_scenario_variants" in sql:
                return FakeCursor(pg_rows.get(params[0]))
            return FakeCursor(None)

    async def fake_connect(_url):
        return FakeConn()

    monkeypatch.setattr("hilum.agents.radiologist.delivery.psycopg.AsyncConnection.connect", fake_connect)

    store_1 = VariantStore("postgresql://fake/hilum")
    await store_1.set(relay.tid, "SYN-ACC-D002", "3B", "TX")
    assert any("CREATE TABLE IF NOT EXISTS radiologist_scenario_variants" in s for s in sql_log)

    # Simulate container restart with a brand-new VariantStore instance (empty in-memory dict).
    store_2 = VariantStore("postgresql://fake/hilum")
    assert await store_2.get(relay.tid, "SYN-ACC-D002") == ("3B", "TX")
    assert await store_2.get(str(uuid4()), "SYN-ACC-D002") is None


def test_n11_chart_qa_fails_closed_without_patient_or_study_context(service, relay):
    for profile in ("demo", "prod"):
        with service(profile=profile) as client:
            headers = {"Authorization": relay.token()}
            response = client.post("/r/v1/chart-qa", headers=headers, json={"question": "What was the creatinine?"})
            assert response.status_code == 422, f"Expected 422 in {profile}, got {response.status_code}: {response.text}"


def test_rad04_chart_qa_forwards_scenario_variant_locally_and_over_a2a(service, relay, monkeypatch):
    relay.thread.update(accession="SYN-ACC-D002", patient_ref="Patient/syn-patient-cased")
    monkeypatch.delenv("PROVIDER_AGENT_URL", raising=False)

    class SelectorRouter:
        mode = "live"

        async def complete(self, req):
            raw = req.messages[-1].content
            if not raw.startswith("{"):
                return LLMResponse("NONE", [], "openai", "gpt-6.2-sol", 10, {})
            data = json.loads(raw)
            choice = OUTSIDE_DR if OUTSIDE_DR in data["records"] else "NONE"
            return LLMResponse(choice, [], "openai", "gpt-6.2-sol", 10, {})

    with service(router=SelectorRouter()) as client:
        headers = {"Authorization": relay.token()}
        # Persist 3A on relay.tid -> /r/v1/chart-qa resolves and unlocks outside oncology report.
        assert client.post(
            "/r/v1/demo/scenario-variant",
            headers=headers,
            json={"thread_id": relay.tid, "accession": "SYN-ACC-D002", "variant": "3A"},
        ).status_code == 200
        res_3a = client.post(
            "/r/v1/chart-qa",
            headers=headers,
            json={"thread_id": relay.tid, "question": "Is there an outside oncology report?"},
        ).json()
        assert res_3a["grounding_gate"] == "UNLOCKED"
        assert res_3a["fhir_refs"] == [OUTSIDE_DR]

        # Narrow to 3B -> outside oncology report is excluded.
        res_3b = client.post(
            "/r/v1/chart-qa",
            headers=headers,
            json={"thread_id": relay.tid, "scenario_variant": "3B", "question": "Is there an outside oncology report?"},
        ).json()
        assert res_3b["fhir_refs"] == []

    # Verify A2A path embeds variant:3A in signed question_envelope.body.context_items.
    captured_a2a = []
    monkeypatch.setenv("PROVIDER_AGENT_URL", "http://provider.test")
    prov_key = relay.provider

    def transport(req):
        if req.url.host == "provider.test" and req.url.path == "/pr/v1/a2a/chart-qa":
            body = json.loads(req.content)
            captured_a2a.append(body)
            q_env = body["question_envelope"]
            ans = sign_envelope(
                {
                    **envelope(
                        relay,
                        PROVIDER,
                        "answer",
                        {
                            "answered_by": "agent_proposed",
                            "text": "Outside oncology report confirms known neuroendocrine malignancy.",
                            "context_items": [{"fhir_refs": [OUTSIDE_DR]}],
                        },
                    ),
                    "thread_id": q_env["thread_id"],
                    "in_reply_to": q_env["message_id"],
                    "idempotency_key": f"tr:{'a' * 32}:{q_env['message_id'][:16]}",
                },
                prov_key,
            )
            return httpx.Response(200, json={"answer_envelope": ans, "provider_kid": prov_key.kid, "record_matches": []})
        return relay.request(req)

    class A2ARouter:
        mode = "live"

        async def complete(self, req):
            return LLMResponse("Any outside oncology reports?", [], "openai", "gpt-6.2-sol", 12, {})

    with service(router=A2ARouter(), transport=httpx.MockTransport(transport)) as client:
        headers = {"Authorization": relay.token()}
        res = client.post(
            "/r/v1/chart-qa",
            headers=headers,
            json={"accession": "SYN-ACC-D002", "scenario_variant": "3A", "question": "Outside oncology report?"},
        )
        assert res.status_code == 200, res.text
        assert len(captured_a2a) == 1
        ctx_items = captured_a2a[0]["question_envelope"]["body"].get("context_items", [])
        assert any(item.get("label") == "variant:3A" for item in ctx_items)


async def test_consult_fenced_json_one_shot_repair_callback_window_and_degraded_model(service, relay):
    # 1. callback_window_from_role reads FHIR extension, availabilityExceptions, and falls back cleanly.
    assert consult.callback_window_from_role(
        {"telecom": [{"system": "phone", "value": "555-0198", "extension": [{"url": consult.CALLBACK_WINDOW_EXTENSION, "valueString": "2:00-4:00 PM CT"}]}]}
    ) == "2:00-4:00 PM CT"
    assert consult.callback_window_from_role({"availabilityExceptions": "3:00-5:00 PM CT"}) == "3:00-5:00 PM CT"
    assert consult.callback_window_from_role({}) == "1:00-3:00 PM CT"

    # 2. Fenced JSON parses in 1 shot; bad line count repairs in 1 bounded shot; degraded stamps model="deterministic".
    relay.thread.update(accession="SYN-ACC-D002", patient_ref="Patient/syn-patient-cased", category=2)
    finding = crypto.sign(
        envelope(relay, RAD, "finding", {"accession": "SYN-ACC-D002", "category": 2, "summary": "Hepatic mass."}),
        relay.key,
        "hilum-relay",
    )
    relay.messages.append(finding)

    class FencedThenRepairRouter:
        mode = "live"

        def __init__(self):
            self.calls = 0

        async def complete(self, req):
            self.calls += 1
            if self.calls == 1:
                payload = json.dumps(
                    {
                        "text": "The referrer requested a callback.\nReview the current report before release.",
                        "cited_refs": ["ImagingStudy/syn-img-d002"],
                    }
                )
                return LLMResponse(f"```json\n{payload}\n```", [], "openai", "gpt-6.2-sol", 18, {})
            if self.calls == 2:
                # Wrong line count (1 line instead of 2) triggers 1-shot repair.
                return LLMResponse(
                    json.dumps({"text": "Single line summary only.", "cited_refs": ["ImagingStudy/syn-img-d002"]}),
                    [],
                    "openai",
                    "gpt-6.2-sol",
                    18,
                    {},
                )
            return LLMResponse(
                json.dumps(
                    {
                        "text": "Repaired line one.\nRepaired line two.",
                        "cited_refs": ["ImagingStudy/syn-img-d002"],
                    }
                ),
                [],
                "openai",
                "gpt-6.2-sol",
                12,
                {},
            )

    router = FencedThenRepairRouter()
    with service(router=router, profile="demo") as client:
        turns = client.app.state.turns
        reminder_1 = crypto.sign(
            envelope(relay, consult.SYSTEM_SENDER, "status", {"code": "reminder", "note": "milestone:+3h|outcome:callback_window -- Simulated elapsed"}),
            relay.key,
            "hilum-relay",
        )
        task = consult.Task("cancer_3b_callback", "Write a two-line summary.")
        env1 = await consult.compose(
            turns, reminder_1, finding, 1, finding["authn"], "Patient/syn-patient-cased",
            task=task, variant="3B", policy="TX", history=[],
        )
        verify_envelope_or_raise(env1, relay.rad.public_jwk())
        assert router.calls == 1

        reminder_2 = crypto.sign(
            envelope(relay, consult.SYSTEM_SENDER, "status", {"code": "reminder", "note": "milestone:+6h|outcome:callback_window -- Simulated elapsed"}),
            relay.key,
            "hilum-relay",
        )
        env2 = await consult.compose(
            turns, reminder_2, finding, 2, finding["authn"], "Patient/syn-patient-cased",
            task=task, variant="3B", policy="TX", history=[],
        )
        verify_envelope_or_raise(env2, relay.rad.public_jwk())
        assert router.calls == 3 and "Repaired line two." in env2["body"]["summary"]

        reminder_3 = crypto.sign(
            envelope(relay, consult.SYSTEM_SENDER, "status", {"code": "reminder", "note": "milestone:+24h|outcome:no_response -- Simulated elapsed"}),
            relay.key,
            "hilum-relay",
        )
        deg = await consult.degraded(
            turns, reminder_3, finding, 3, finding["authn"], "Patient/syn-patient-cased", hops=6
        )
        verify_envelope_or_raise(deg, relay.rad.public_jwk())
        traces = await turns.traces.list_for_thread(relay.tid)
        hop_rows = [r for r in traces if r.tool_name == "hop_limit"]
        assert hop_rows and hop_rows[-1].model == "deterministic"


async def test_rad9_relay_listen_isolates_per_event_model_errors(relay, monkeypatch):
    handled = []

    async def fail_on_reconnect(_delay):
        raise AssertionError("Relay.listen tore down WebSocket and entered reconnect backoff")

    monkeypatch.setattr("hilum.agents.radiologist.relay.asyncio.sleep", fail_on_reconnect)

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def list_agents(self):
            return {"agents": [{"participant_id": "radiologist-agent", "role": "radiologist", "actor_type": "agent", "agent_id": "radiologist-agent", "agent_card": {"participant_id": "radiologist-agent", "role": "radiologist", "actor_type": "agent", "agent_id": "radiologist-agent", "contract_version": "1.1.0", "service": "radiologist-agent"}, "public_jwk": relay.rad.public_jwk()}]}

        async def subscribe_role(self):
            e1 = envelope(relay, PROVIDER, "question", {"text": "Q1", "context_items": [{"label": "to:radiologist", "fhir_refs": []}]})
            e2 = envelope(relay, PROVIDER, "question", {"text": "Q2", "context_items": [{"label": "to:radiologist", "fhir_refs": []}]})
            yield {"type": "message_emitted", "thread_id": relay.tid, "envelope": e1}
            yield {"type": "message_emitted", "thread_id": relay.tid, "envelope": e2}
            raise KeyboardInterrupt  # stop listen loop after verifying both events ran on same socket

    class StubTurns:
        sender = {"participant_id": "radiologist-agent", "role": "radiologist", "actor_type": "agent"}
        public = relay.rad.public_jwk()
        session_authn = None

    class StubWorker:
        turns = StubTurns()

        def question(self, obj):
            return RoleWorker.question(obj)

        async def handle(self, _client, env, _authn):
            handled.append(env["body"]["text"])
            if env["body"]["text"] == "Q1":
                raise LLMProviderError("transient error")

    class StubRelay(Relay):
        async def agent_session(self, _sender):
            return "tok", {"issuer": "hilum-relay"}

        def client(self, _token):
            return FakeClient()

    r = StubRelay(None, "http://relay", "demo")
    with pytest.raises(KeyboardInterrupt):
        await r.listen(StubWorker())
    assert handled == ["Q1", "Q2"]
