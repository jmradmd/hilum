"""C5 cross-service contract suite: real frontend TS payload builders vs 5 FastAPI services.

Validates every captured frontend HTTP verb and request body from `apps/clinician/src/`,
`openpacs/extension/src/`, and `apps/patient/src/` against the live FastAPI OpenAPI route
tables and strict `extra="forbid"` Pydantic models across:
  - :8100 relay (`hilum.relay.app` + `hilum.relay.consents`)
  - :8110 radiologist (`hilum.agents.radiologist.app` + `pacs_agent` + `sr_export`)
  - :8120 provider (`hilum.agents.provider.app`)
  - :8140 patient-gateway (`hilum.agents.patient.app`)
  - :8160 navigator (`hilum.agents.navigator.app` + `arsenal`)
"""

from contextlib import contextmanager
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from pydantic import ValidationError

import hilum


@contextmanager
def _ephemeral_nav_state():
    needs_dir = bool(os.getenv("RELAY_URL")) and not (
        os.getenv("NAVIGATOR_STATE_DIR")
        or os.getenv("NAVIGATOR_SIGNING_JWK_FILE")
        or os.getenv("TECHNOLOGIST_SIGNING_JWK_FILE")
    )
    if not needs_dir:
        yield
        return
    with TemporaryDirectory(prefix="hilum-seams-nav-") as tmp_dir:
        os.environ["NAVIGATOR_STATE_DIR"] = tmp_dir
        try:
            yield
        finally:
            os.environ.pop("NAVIGATOR_STATE_DIR", None)


with _ephemeral_nav_state():
    from hilum.agents.navigator.app import (
        AdvocateRequest,
        EventRequest,
        Milestone,
        ReadinessRequest,
        create_app as create_nav_app,
    )
from hilum.agents.navigator.arsenal import Harness, Sandbox
from hilum.agents.patient.app import (
    Answer,
    CompanionRequest,
    VerifyDOB,
    create_app as create_pat_app,
)
from hilum.agents.provider.app import (
    A2AChartQARequest,
    ActivateRequest,
    AskRequest,
    ConsultRequest,
    DraftRequest,
    ReferrerRequest,
    SchedulingRequest,
    VariantRequest as ProviderVariant,
    create_app as create_prov_app,
)
from hilum.agents.radiologist.app import (
    Chaos,
    ChartQuestion,
    DocumentationCheck,
    FindingRequest,
    HangingRequest,
    ModelSelection,
    ReportRequest,
    Skill,
    StudyContext,
    create_app as create_rad_app,
)
from hilum.agents.radiologist.pacs_agent import (
    Action as PacsAction,
    ChartReply,
    PacsRequest,
    VariantRequest as RadVariant,
    ViewerState,
)
from hilum.agents.radiologist.sr_export import MeasurementInput
from hilum.relay.app import (
    Action,
    Advance,
    Login,
    NearMiss,
    Registration,
    ThreadInput,
    TimeWarp,
    app as relay_app,
)
from hilum.relay.consents import Consent, Enrollment, Redemption

REPO_ROOT = Path(hilum.__file__).resolve().parents[1]
THREAD = "68cdc304-431e-4e1b-afe1-30baf90997ef"
HEX64 = "a" * 64


def _openapi_methods():
    with _ephemeral_nav_state():
        apps = (
            relay_app,
            create_rad_app(),
            create_prov_app(),
            create_pat_app(),
            create_nav_app(),
        )
    table: dict[str, set[str]] = {}
    for app in apps:
        for path, ops in app.openapi()["paths"].items():
            norm = re.sub(r"\{[^}]+\}", "{param}", path)
            methods = table.setdefault(norm, set())
            for verb in ops:
                if verb.lower() in {"get", "post", "put", "patch", "delete"}:
                    methods.add(verb.upper())
    return table


OPENAPI_METHODS = _openapi_methods()

ROUTE_MODELS = [
    (re.compile(r"^/v1/dev/login$"), "/v1/dev/login", Login),
    (re.compile(r"^/v1/threads$"), "/v1/threads", ThreadInput),
    (re.compile(r"^/v1/human/actions$"), "/v1/human/actions", Action),
    (re.compile(r"^/v1/enrollments$"), "/v1/enrollments", Enrollment),
    (re.compile(r"^/v1/demo/time-warp$"), "/v1/demo/time-warp", TimeWarp),
    (re.compile(r"^/v1/demo/near-misses$"), "/v1/demo/near-misses", NearMiss),
    (re.compile(r"^/r/v1/demo/scenario-variant$"), "/r/v1/demo/scenario-variant", RadVariant),
    (re.compile(r"^/r/v1/pacs-agent/turn(?:\?.*)?$"), "/r/v1/pacs-agent/turn", PacsRequest),
    (
        re.compile(r"^/r/v1/threads/[^/]+/communication-summary$"),
        "/r/v1/threads/{param}/communication-summary",
        None,
    ),
    (
        re.compile(r"^/r/v1/threads/[^/]+/forgotten-doc-check$"),
        "/r/v1/threads/{param}/forgotten-doc-check",
        DocumentationCheck,
    ),
    (re.compile(r"^/r/v1/reports/[^/]+/export$"), "/r/v1/reports/{param}/export", ReportRequest),
    (re.compile(r"^/pr/v1/demo/scenario-variant$"), "/pr/v1/demo/scenario-variant", ProviderVariant),
    (re.compile(r"^/pr/v1/threads/[^/]+/draft-orders$"), "/pr/v1/threads/{param}/draft-orders", DraftRequest),
    (
        re.compile(r"^/pr/v1/threads/[^/]+/request-scheduling$"),
        "/pr/v1/threads/{param}/request-scheduling",
        SchedulingRequest,
    ),
    (re.compile(r"^/nav/v1/arsenal/spawn-sandbox$"), "/nav/v1/arsenal/spawn-sandbox", Sandbox),
    (
        re.compile(r"^/nav/v1/threads/[^/]+/handoff-accept$"),
        "/nav/v1/threads/{param}/handoff-accept",
        EventRequest,
    ),
    (re.compile(r"^/nav/v1/threads/[^/]+/status$"), "/nav/v1/threads/{param}/status", Milestone),
    (re.compile(r"^/p/v1/link/[^/]+/verify-dob$"), "/p/v1/link/{param}/verify-dob", VerifyDOB),
    (re.compile(r"^/p/v1/link/[^/]+/answer$"), "/p/v1/link/{param}/answer", Answer),
    (re.compile(r"^/p/v1/link/[^/]+/companion$"), "/p/v1/link/{param}/companion", CompanionRequest),
]


STRICT_MODELS = [
    # :8100 relay
    Login,
    Registration,
    ThreadInput,
    Action,
    TimeWarp,
    NearMiss,
    Advance,
    Enrollment,
    Redemption,
    Consent,
    # :8110 radiologist
    Chaos,
    ChartQuestion,
    DocumentationCheck,
    FindingRequest,
    HangingRequest,
    ModelSelection,
    ReportRequest,
    Skill,
    StudyContext,
    PacsRequest,
    RadVariant,
    ViewerState,
    PacsAction,
    ChartReply,
    MeasurementInput,
    # :8120 provider
    A2AChartQARequest,
    ActivateRequest,
    AskRequest,
    ConsultRequest,
    DraftRequest,
    ReferrerRequest,
    SchedulingRequest,
    ProviderVariant,
    # :8140 patient-gateway
    VerifyDOB,
    Answer,
    CompanionRequest,
    # :8160 navigator
    AdvocateRequest,
    EventRequest,
    Milestone,
    ReadinessRequest,
    Harness,
    Sandbox,
]


@pytest.mark.parametrize("model", STRICT_MODELS, ids=lambda m: f"{m.__module__.split('.')[-2]}.{m.__name__}")
def test_all_five_services_enforce_extra_forbid(model):
    assert model.model_config.get("extra") == "forbid", (
        f"{model.__module__}.{model.__name__} must declare ConfigDict(extra='forbid')"
    )
    with pytest.raises(ValidationError) as exc_info:
        model.model_validate({"__unexpected_seam_key__": True})
    assert any(err["type"] == "extra_forbidden" for err in exc_info.value.errors())


def test_typed_pacs_turn():
    series = "2.25.123"
    state = {
        "active_series_uid": series,
        "sop_instance_uid": "2.25.124",
        "frame1": 8,
        "layout": {"rows": 1, "columns": 1},
        "window": {"width": 256, "center": 128},
    }
    body = {
        "text": "open the right great saphenous vein",
        "origin": "typed",
        "study_instance_uid": "2.25.122",
        "accession": "SYN-ACC-A001",
        "thread_id": THREAD,
        "current_modality": "US",
        "scenario_variant": None,
        "viewer_state": state,
        "viewer_series": [
            {
                "series_number": 2,
                "series_instance_uid": series,
                "modality": "US",
                "description": "R great saphenous junction",
                "num_instances": 1,
                "num_frames": 100,
            }
        ],
    }
    assert PacsRequest.model_validate(body).model_dump(mode="json", exclude_unset=True) == body
    with pytest.raises(ValidationError, match="slice_count"):
        PacsRequest.model_validate({**body, "viewer_state": {**state, "slice_count": 100}})


@pytest.mark.parametrize(
    ("model", "payload", "obsolete"),
    [
        (DocumentationCheck, {"communication_documented": False}, {"report_has_communication": False}),
        (
            RadVariant,
            {"thread_id": THREAD, "accession": "SYN-ACC-D002", "variant": "3A", "policy_preset": "ACR"},
            {"thread_id": THREAD, "variant": "3A"},
        ),
        (
            ProviderVariant,
            {"thread_id": THREAD, "scenario_variant": "3B"},
            {"thread_id": THREAD, "scenario_variant": "3B", "policy": "ACR"},
        ),
        # The current UI posts the human answer only. Explicit consult clients use topic, not a request ID.
        (ConsultRequest, {"topic": "adrenal"}, {"client_request_id": THREAD}),
        (SchedulingRequest, {"policy_preset": "NY"}, {"policy": "NY"}),
        (ReferrerRequest, {"mode": "callback_window"}, {"outcome": "callback_window"}),
        (
            ActivateRequest,
            {"approval_id": THREAD, "target_id": "cta_pe", "subject_hash": HEX64},
            {"approval_id": THREAD, "subject_hash": HEX64, "order_key": "cta_pe"},
        ),
        (AskRequest, {"client_request_id": "req-1", "question": "Why held?"}, {"question": "Why held?", "extra": 1}),
        (
            VerifyDOB,
            {"dob": "1958-03-14"},
            {"dob": "1958-03-14", "token": "leaked-extra"},
        ),
        (
            CompanionRequest,
            {"text": "Where do I park?"},
            {"text": "Where do I park?", "discloses_result": True},
        ),
        (
            Sandbox,
            {
                "roles": ["radiologist", "ordering_provider"],
                "sub_harnesses": {"radiologist": "chest"},
                "category": 2,
                "create_relay_thread": True,
            },
            {"roles": ["radiologist"], "unexpected": True},
        ),
        (
            ThreadInput,
            {
                "thread_id": THREAD,
                "accession": "SYN-ACC-D002",
                "scenario_id": "followup.incidental",
                "patient_ref": "Patient/syn-patient-cased",
                "category": 2,
                "participants": [{"participant_id": "demo-radiologist", "role": "radiologist", "actor_type": "human"}],
            },
            {
                "thread_id": THREAD,
                "accession": "SYN-ACC-D002",
                "scenario_id": "followup.incidental",
                "patient_ref": "Patient/syn-patient-cased",
                "category": 2,
                "study_instance_uid": "2.25.122",
                "participants": [{"participant_id": "demo-radiologist", "role": "radiologist", "actor_type": "human"}],
            },
        ),
    ],
)
def test_clinical_controls(model, payload, obsolete):
    parsed = model.model_validate(payload)
    assert parsed is not None
    with pytest.raises(ValidationError):
        model.model_validate(obsolete)


def _run_node(script: str):
    out = subprocess.check_output(
        ["node", "--input-type=module", "-e", script],
        cwd=REPO_ROOT,
        text=True,
    )
    return json.loads(out)


def _assert_captured_call(call: dict):
    url, method, body = call["url"], call["method"].upper(), call["body"]
    for pattern, openapi_path, model in ROUTE_MODELS:
        if pattern.match(url):
            allowed = OPENAPI_METHODS.get(openapi_path, set())
            assert method in allowed, f"{method} {url} rejected by FastAPI OpenAPI (allowed: {sorted(allowed)})"
            if model is not None:
                model.model_validate(body)
            return
    raise AssertionError(f"Unmapped captured frontend request: {method} {url}")


def test_real_clinician_ts_builders_match_fastapi_and_pydantic():
    """C5: invoke real apps/clinician/src/{wire,api,approvals}.ts builders via Node fetch capture."""
    script = """
import { registerAppHooks } from './apps/clinician/tests/app-hooks.mjs';
const calls = [];
globalThis.location = globalThis.window.location;
globalThis.fetch = async (url, init = {}) => {
  const method = (init.method || 'GET').toUpperCase();
  let body = null;
  try { body = init.body ? JSON.parse(init.body) : null; } catch { body = init.body; }
  calls.push({ url: String(url), method, body });
  return new Response(
    JSON.stringify({
      ok: true,
      thread_id: '68cdc304-431e-4e1b-afe1-30baf90997ef',
      message_id: '68cdc304-431e-4e1b-afe1-30baf90997ef',
      token: 'tok',
      ack_id: '68cdc304-431e-4e1b-afe1-30baf90997ef',
      milestones: [],
    }),
    { status: 200, headers: { 'Content-Type': 'application/json' } },
  );
};
const hooks = registerAppHooks();
const wire = await import('./apps/clinician/src/wire.ts');
const api = await import('./apps/clinician/src/api.ts');
const { createStageThread, STAGE_CASES } = await import('./apps/clinician/src/cases.ts');
const approvals = await import('./apps/clinician/src/approvals.ts');
const { computeSubjectHash } = await import('./apps/shared/jcs.ts');
hooks.deregister();

const tid = '68cdc304-431e-4e1b-afe1-30baf90997ef';
const proposal = {
  message_id: '11111111-1111-4111-8111-111111111111',
  thread_id: tid,
  type: 'proposal',
  sender: { participant_id: 'provider-agent', role: 'ordering_provider', actor_type: 'agent' },
  body: {},
};
// Exercise the exported factory explicitly. Opening a Stage case must never invoke it.
for (const spec of STAGE_CASES) await createStageThread('tok', spec);
await wire.postAnswer('tok', tid, proposal, 'Stage non-contrast adrenal MRI directly');
await wire.draftOnly('tok', tid, 'adrenal_incidentaloma', 'adrenal_mri_chemical_shift');
await wire.postInterject('tok', tid, 'Hold for call', 'radiologist');
await wire.logCourseCorrection('tok', tid, 'radiologist', 'Radiologist adjusted plan');
await wire.timeWarp('tok', tid, '+3h', 'callback_window');
await wire.setScenarioVariant('tok', tid, 'SYN-ACC-D002', '3B', 'ACR');
await wire.setScenarioVariant('tok', tid, 'SYN-ACC-C001', null, 'NY');
await api.acceptHandoff('tok', tid);
await api.postMilestone('tok', tid, 'appointment_booked');
await api.createHero('tok', api.personas[0]);
const draftBody = {
  order_key: 'cta_pe',
  display: 'CTA Chest PE',
  status: 'draft',
  intent: 'proposal',
  fhir_draft_ref: 'ServiceRequest/syn-sr-1/_history/1',
  cautions: ['Consider V/Q scan if contrast contraindicated'],
};
const orderHash = await computeSubjectHash(draftBody);
await approvals.signOrder(
  'tok',
  tid,
  { gate_id: 'g1', gate_type: 'order_draft', target_id: 'cta_pe', subject_hash: orderHash, status: 'OPEN' },
  draftBody,
);
await approvals.sendInstruction('tok', tid, 'ep1', undefined, false, false);
const disclosureSubject = {
  version: 1,
  study_instance_uid: '2.25.100',
  text: 'Known outside report reviewed.',
  source_refs: ['DiagnosticReport/syn-dr-d-outside'],
};
const disclosureHash = await computeSubjectHash(disclosureSubject);
await approvals.approveDisclosure(
  'tok',
  tid,
  {
    gate_id: 'g2',
    gate_type: 'disclosure',
    target_id: 'disclosure:2.25.100',
    subject_hash: disclosureHash,
    status: 'OPEN',
  },
  disclosureSubject.text,
  disclosureSubject.study_instance_uid,
  disclosureSubject.source_refs,
);
console.log(JSON.stringify(calls));
"""
    calls = _run_node(script)
    factory_calls = calls[:4]
    assert [call["body"]["accession"] for call in factory_calls] == [
        "SYN-ACC-A001", "SYN-ACC-B001", "SYN-ACC-C001", "SYN-ACC-D002",
    ]
    assert all(call["url"] == "/v1/threads" and call["method"] == "POST" for call in factory_calls)
    assert all("study_instance_uid" not in call["body"] for call in factory_calls)
    assert len(calls[4:]) == 16
    for call in calls:
        _assert_captured_call(call)
    # Seed #1 clinician disclosure approval must carry exact gate_type, target_id, and subject_hash
    disclosure_approve = calls[-1]["body"]
    assert disclosure_approve["action"] == "approve"
    assert disclosure_approve["gate_type"] == "disclosure"
    assert disclosure_approve["target_id"] == "disclosure:2.25.100"
    assert re.fullmatch(r"[0-9a-f]{64}", disclosure_approve["subject_hash"])


def test_real_patient_outbox_and_ohif_measurement_builders_match_pydantic():
    """C5: invoke real apps/patient/src/outbox.ts and openpacs/extension/src/api.ts builders."""
    script = """
import { readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import ts from './openpacs/extension/node_modules/typescript/lib/typescript.js';

const hooks = registerHooks({
  load(url, context, nextLoad) {
    if (url.endsWith('.ts')) {
      const { outputText } = ts.transpileModule(readFileSync(new URL(url), 'utf8'), {
        compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
      });
      return { format: 'module', source: outputText, shortCircuit: true };
    }
    return nextLoad(url, context);
  },
});

const calls = [];
globalThis.window = {
  location: { href: 'http://localhost:3200/', origin: 'http://localhost:3200', hostname: 'localhost', protocol: 'http:' },
  addEventListener() {},
  removeEventListener() {},
  sessionStorage: { getItem() { return null; }, setItem() {} },
};
globalThis.location = globalThis.window.location;
const mockFetch = async (url, init = {}) => {
  const method = (init.method || 'GET').toUpperCase();
  const body = init.body ? JSON.parse(init.body) : null;
  calls.push({ url: String(url), method, body });
  return new Response(
    JSON.stringify({ ok: true, receipts: [{ message_id: 'msg-seam-' + calls.length }] }),
    { status: 202, headers: { 'Content-Type': 'application/json' } },
  );
};

const { serializeMeasurements } = await import('./openpacs/extension/src/api.ts');
const { OutboxQueue } = await import('./apps/patient/src/outbox.ts');
hooks.deregister();

const measurements = serializeMeasurements([
  { id: 'm1', tool: 'Length', world_points: [[0, 0, 0], [12.34, 0, 0]], origin: 'human', referenced_sop_instance_uid: '1.2.840.1', frame_number: 1 },
  { id: 'm2', label: 'Adrenal nodule', value: 18, unit: 'mm', origin: 'agent_proposed', accepted: false },
  { id: 'm3', label: 'Bad tracking uid', value: 5.5, unit: 'mm', origin: 'human', tracking_uid: 'not-a-dicom-uid' },
  { id: 'm4', label: 'Bad ref sop uid', value: 5.5, unit: 'mm', origin: 'human', referenced_sop_instance_uid: 'bad-uid', frame_number: 2 },
  { id: 'm5', label: 'Leading zero uid', value: 21.5, unit: 'mm', origin: 'human', referenced_sop_instance_uid: '1.2.840.1.01', frame_number: 2 },
]);

const q = new OutboxQueue('demo-token-1234', mockFetch);
q.start();
q.enqueue({ item_id: 'pe.symptom_check', selected_option_id: 'chest_pain', red_flag: true }, 'chest_pain');
q.enqueue({
  item_id: 'pe.symptom_check',
  type: 'symptom_report',
  text: 'I feel short of breath',
  possible_red_flag: true,
  matched_terms: ['short of breath'],
}, 'free-1');
await new Promise((r) => setTimeout(r, 30));
q.stop();
console.log(JSON.stringify({ measurements, calls }));
"""
    result = _run_node(script)
    assert len(result["calls"]) == 2
    for call in result["calls"]:
        _assert_captured_call(call)
    # F10-5: accepted measurements (with non-OID UIDs stripped) pass ReportRequest without 422;
    # unaccepted agent_proposed measurements fail closed at MeasurementInput validation.
    assert len(result["measurements"]) == 5
    accepted = [m for m in result["measurements"] if m["accepted"]]
    unaccepted = [m for m in result["measurements"] if not m["accepted"]]
    assert len(accepted) == 4 and len(unaccepted) == 1
    ReportRequest.model_validate(
        {
            "findings": "Synthetic finding.",
            "impression": "Synthetic impression.",
            "measurements": accepted,
            "include_dicom_sr": True,
        }
    )
    with pytest.raises(ValidationError, match="explicit human acceptance"):
        ReportRequest.model_validate(
            {
                "findings": "Synthetic finding.",
                "impression": "Synthetic impression.",
                "measurements": unaccepted,
                "include_dicom_sr": True,
            }
        )


def test_report_communication_summary_posts_empty_object():
    report_src = (REPO_ROOT / "openpacs/extension/src/Report.tsx").read_text(encoding="utf-8")
    summary_call = re.search(
        r"api\(\s*'/r/v1/threads/'\s*\+\s*encodeURIComponent\(thread\)\s*\+\s*'/communication-summary',\s*(?P<arg>[^,\n]+)",
        report_src,
    )
    assert summary_call is not None, "Expected /communication-summary call in Report.tsx"
    assert summary_call.group("arg").strip() == "{}", (
        "Report.tsx must POST {} to /communication-summary (GET returns HTTP 405)"
    )
    assert OPENAPI_METHODS["/r/v1/threads/{param}/communication-summary"] == {"POST"}
