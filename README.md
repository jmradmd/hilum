# <img src="docs/assets/hilum-mark.svg" width="36" height="36" align="absmiddle" alt="Hilum logo" /> Hilum + OpenPACS

**Open interoperability protocol for closed-loop clinical communication across human-led, role-specific AI agents.**

*DICOM* decoupled medical imaging from scanner vendors. *FHIR* decoupled medical records from EHR vendors. **Hilum** applies the same separation to clinical AI: an open-source, **app-agnostic, LLM-agnostic, and institution-agnostic** wire protocol where each clinical role runs its own tool-scoped assistant while a named human stays accountable for every clinical action. **OpenPACS** is the working research reference deployment. It closes the critical-results loop across Orthanc/OHIF, WintEHR, SIIM, and a patient's phone, and the entire life-safety path keeps working with every AI model unplugged.

![OpenPACS + Hilum 3-Pane RSNA V3 Live Stage Cockpit](docs/pitch/deck/v3/stage-live-v3.png)

> **Apps host the agents, the hospital owns the rules, and the Hilum wire enforces them.**
>
> **Regulatory and Data Notice:** Not FDA-cleared. Research and evaluation use only. Every clinical chart, accession, patient screen, and scenario in this repository uses **100% synthetic charts and identifiers** (`SYNTHETIC DATA`) paired with public, de-identified research imaging (`0/1,155` burned-in pixel PHI across all prepared instances; see [`THIRD_PARTY.md`](THIRD_PARTY.md)). Institution names are fictional; demo addresses and phone numbers are placeholders, not real care destinations.
>
> **Clinical and Engineering Contributors:** **Jacob Mandel, MD**; **Elizabeth M. Hecht, MD** (Weill Cornell Medicine); **Jacob Kazam, MD**; **Norio Nakata, MD, PhD**.
>
> **RSNA Chicago Build Transparency:** Compare the minimal `v0.1.0` starter PACS baseline (`0d2ee56`) against the complete RSNA `v0.3.0` build at **[`github.com/jmradmd/hilum/compare/v0.1.0...v0.3.0`](https://github.com/jmradmd/hilum/compare/v0.1.0...v0.3.0)**.

### 60-Second Judge and Evaluator Entry Point

| Check | Command or Artifact | What It Shows |
| :--- | :--- | :--- |
| **Offline replay verifier** | `python3 -B scripts/preflight_stage.py --offline-only --expect-mode replay` | Runs on a clean clone with zero API keys; verifies all `25` SHA-256 replay assets, zero pixel/`data_b64` leaks, and loopback `.env` posture |
| **Live V3 stage view** | [`docs/pitch/deck/v3/stage-live-v3.png`](docs/pitch/deck/v3/stage-live-v3.png) | Captured 3-pane cockpit (OpenPACS OHIF v3, Clinician Inbox + `AgentWire`, and Patient Care Portal) |
| **5-slide Theater 1 deck** | [`docs/pitch/deck/hilum-rsna-2026-v3-5slide.pdf`](docs/pitch/deck/hilum-rsna-2026-v3-5slide.pdf) | Concise RSNA Theater 1 architecture and clinical impact deck |
| **Timed stage script** | [`docs/pitch/DEMO_SCRIPT_V3.md`](docs/pitch/DEMO_SCRIPT_V3.md) | Step-by-step live walkthrough across Cases A-D and panic-drill fallbacks |

---

## 1. Why Two Layers Exist: `Hilum` Protocol and `OpenPACS` Reference Build

Hospitals are adopting point AI tools inside isolated radiology viewers, EHRs, scheduling queues, and patient portals. Single-vendor assistants break down in two predictable ways:

1. **Cross-vendor tool silos:** An ordering clinician's EHR assistant cannot inspect imaging series, and a radiologist's PACS assistant cannot check longitudinal charts or draft orders. Connecting them usually means brittle point-to-point glue.
2. **Model failure on life-safety paths:** When an LLM hallucinates a citation, times out, or goes offline, critical findings stall in hold queues and patient triage degrades.

### The Protocol Layer (`hilum/`, `contract_version: "1.1.0"`, closed JSON Schemas)

- **Bidirectional peer-to-peer A2A with isolated tools:** Each clinical role runs an isolated assistant with strictly scoped tools. When an ordering clinician asks *"Which ultrasound clip confirms the DVT?"*, the provider agent (`:8120`, FHIR tools only) sends an Ed25519-signed `question` envelope to the **Hilum Radiologist Agent** (`:8110`, DICOMweb and viewer tools only) and receives a separately signed, citation-checked `answer` without ever gaining raw PACS access. In the reverse direction, when a radiologist in OpenPACS asks *"What's the clinical history?"* before dispatching a finding, `:8110` queries `:8120` over signed A2A (`radiologist_kid != provider_kid`) and receives a grounded 2 to 3 sentence chart summary with zero phantom inbox threads.
- **Verifier-unlocked signing (`ClinicalGroundingGate`):** Models never hold signing keys. They return an `UnsignedTurnDraft`. In the reference agents, only the deterministic gate holds the clinical signing handle, re-fetching every cited FHIR and DICOM resource before unlocking Ed25519 signature generation; the relay verifies the signature and trace hash binding on admission, and `GET /v1/audit/verify` flags any missing or mismatched traces.
- **Zero-LLM life-safety spine:** `hilum/relay/` (`:8100`) and `hilum/agents/patient/gateway.py` (`:8140`) carry **zero LLM or outbound HTTP client imports** (AST-enforced). Client-side `<10 ms` `Call 911 now` display, atomic Category 1 escalation, accountable human receipt, and append-only SHA-256 audit verification all execute deterministically even when every AI worker is switched off (`LLM_CHAOS_OFFLINE=1`).

### The Research Reference Deployment (`openpacs/`, `apps/`)

OpenPACS runs Hilum across four live surfaces:

- **OpenPACS Radiology Cockpit (`:3000`):** OHIF v3 + Orthanc opens full-width on load. Clicking the bottom-right Hilum launcher toggles the **Hilum Radiologist Agent** (`radiologist-agent`) sidebar on demand, with multimodal WADO-RS navigation and Cornerstone `CinePlayer` backed by 1-click Undo (20-entry stack).
- **Clinician Inbox, `/stage` AgentWire, and Navigator (`:3100`):** Daylight clinician shell pairing above-the-fold clinical chat, the `/stage` 3-pane `AgentWire` coordination feed, Level 0 accession lookup, the Care Navigator workspace, and the 7-family role directory.
- **Patient Care Portal (`:3200`):** Mobile web check-in and emergency safety net with above-the-fold state-gated Care Companion chat.
- **Live EHR and Sandbox Interoperability:** Local WintEHR / HAPI FHIR R4 (`:3400` / `:8888`) and the SIIM hackathon cloud sandbox.

### Built for Community, Rural, and Low-Resource Health Systems (LMICs)

Large academic medical centers can license multi-million-dollar proprietary PACS and EHR AI suites. Community hospitals, rural clinics, and low-resource global health systems (LMICs) cannot. Hilum ships under Apache-2.0 on free Orthanc/OHIF and standard FHIR/HL7v2, and runs small on-premises models (`ollama`, `vllm`, `mlx`) when cloud APIs are unaffordable or restricted. Its deterministic `<10 ms` emergency rails hold when connectivity drops, and patients check in through a mobile web link with no app download. Any hospital or informatics team can evaluate closed-loop clinical communication on this research reference deployment without vendor lock-in.

---

## 2. Clinical Problem: Closing the Loop on Actionable Findings (`Mashar et al., JACR 2025`)

Accurate image interpretation does not guarantee timely follow-through. In **Mashar et al. (*J Am Coll Radiol.* 2025;22(8):912-916; DOI: `10.1016/j.jacr.2025.04.030`; PMID: `40320190`)**, **lack of closed-loop communication accounted for `69/302 (22.8%)` of communication errors across `285` radiology safety incidents**. The ACR Actionable Findings framework (Larson et al., *JACR* 2014;11(6):552-558; DOI: `10.1016/j.jacr.2013.12.016`; PMID: `24485759`) defines urgency-tiered handoff categories, and Joint Commission **NPG.01.02.01 (formerly NPSG.02.03.01)** requires timely reporting and documentation of critical results.

Hilum targets four clinical communication archetypes developed with **Elizabeth M. Hecht, MD** (Weill Cornell Medicine): acute emergent handoff, actionable incidental protocoling and loop closure, context-sensitive known versus new malignancy communication, and direct patient safety-net screening. The `69/302 (22.8%)` figure across `285` incidents is strictly Mashar et al.'s aggregate closed-loop statistic; no per-archetype percentages are attributed to Mashar. Across these four workflows, the protocol enforces four operational guarantees:

| Clinical Communication Failure Point | Traditional Workflow Failure Mode | Deterministic Hilum Protocol Guarantee |
| :--- | :--- | :--- |
| **1. Wrong or unreachable recipient** | Paging the wrong service, unmonitored inboxes, or stalled outpatient handoffs | Thread-pinned role registry (`roles.json`) routes to the named ordering or covering clinician; server-side Category 1-3 timers escalate automatically (`ordering_provider` -> `covering_provider` -> `department_on_call` -> `care_navigator`) and never auto-drop an unacknowledged finding |
| **2. Acknowledgment never captured** | Voicemails, informal chat messages, or non-LIP intermediaries treated as closure | **Accountable-receipt enforcement:** While frozen `roles.json` lists `may_acknowledge: true` on `department_on_call`, runtime authorization in `hilum/relay/policy.py` restricts accountable receipt strictly to a named `ordering_provider` or `covering_provider` holding `MD`, `DO`, `PA`, or `NP` credentials. A new Category 1 gate requires its own acknowledgment; radiologist phone readbacks (`rad_noted:`) and Care Navigators (`may_acknowledge: false`) never close a gate |
| **3. Acknowledgment never documented** | Radiologists spending minutes on hold to type who received a critical call | **JWKS-verified report receipt:** Human LIP acknowledgment produces a relay-signed receipt verified in-browser against `/v1/jwks`. That receipt generates the frozen Joint Commission / ACR communication line, inserted into the OpenPACS Report tab after a 2-click human confirmation (`Document in Report`, then `Insert`; post-sign inserts create a human-confirmed `Addendum`). *"Nobody typed it, and no AI wrote it."* |
| **4. Patient at home never reached safely** | Discharged outpatients develop acute symptoms before routine clinic follow-up; generic chatbots risk disclosing unreleased imaging findings or offering false reassurance | Scannable QR/link check-in (`link+dob`), pre-LLM 34-term normalized symptom screen, `<10 ms` client-side `Call 911 now` display, 1-tap non-diagnostic **EMS Dispatcher Summary Card** (`discloses_result: false`), state-gated logistics Care Companion with instant circuit breaker, and separate clinician-approved nearest-ER instruction |

### Synthetic Clinical Evaluation Cohort (`Cases A-D` on `/stage`)

| Case | Synthetic Patient and Study | Clinical Context | Demonstrated Hilum Protocol Path |
| :--- | :--- | :--- | :--- |
| **Case A** | Maribel (`SYN-MRN-000001`, DOB `1958-03-14`); US duplex `SYN-ACC-A001` + follow-up CTPA `SYN-ACC-A002` | POD5 right TKA; enoxaparin stopped POD2 for hematoma (`Hgb 12.4` -> `9.1 g/dL`); moderate iodinated contrast allergy (`SNOMED 293637006` `Contrast media allergy`, chart narrative `diffuse urticaria`) | Outpatient right popliteal DVT (`Cat 2`) -> patient reports chest pain -> `<10 ms` `Call 911 now` + EMS card + atomic `Cat 1` escalation -> named MD receipt -> separate nearest-ER instruction approval and WintEHR CTA PE order review |
| **Case B** | Desmond (`SYN-MRN-000002`); ED CTPA `SYN-ACC-B001` | Acute bilateral central PE (`Cat 1`, `RV/LV = 0.89`); s/p sigmoid colectomy with POD4 self-limited anastomotic GI bleed (`Hgb 13.2` -> `11.2 g/dL`, apixaban stopped) | Acute emergent two-party handoff, technologist ED bay verification, and citation-verified anticoagulant and bleeding-history chart Q&A |
| **Case C** | Corinne (`SYN-MRN-000003`); CT abdomen/pelvis `SYN-ACC-C001` | Indeterminate right adrenal nodule (`Cat 3`); CKD stage 3a, mild claustrophobia, prior iohexol contrast allergy | ACR Incidental Adrenal 2017 follow-up, radiologist-clinician open-bore MRI protocoling, and Care Navigator / Scheduler slot and prior-auth prep |
| **Case D** | Leonard (`SYN-MRN-000004`); Multiphasic liver MRI `SYN-ACC-D002` + 218-day prior `SYN-ACC-D001` | Arterial-phase hyperenhancing hepatic observation (`Cat 2`) in compensated HBV cirrhosis (`Child-Pugh A5`) | Voice/chip Hanging Protocol v2 prior comparison plus **Scenario 3A** (known outside oncology care: clinician-approved patient-summary `disclosure`) vs **Scenario 3B** (first-time suspected cancer: draft hold awaiting direct clinician contact) |

---

## 3. Architecture and Cryptographic Safety Spine

```mermaid
flowchart TB
  subgraph Surfaces["Powered by Hilum Protocol: Clinical and Patient Surfaces"]
    PACS[":3000 OpenPACS Cockpit<br/>OHIF v3 + Orthanc + WADO-RS Vision + Whisper ASR (:8150) + Bridge (:8130)"]
    CLIN[":3100 Clinician Inbox, /stage AgentWire, and Navigator<br/>Level 0 Lookup · 7-Family Role Directory"]
    PAT[":3200 Patient Care Portal<br/>DOB Check-In · Sub-10 ms 911 + EMS Card"]
  end

  subgraph Spine["Deterministic Safety Spine (Zero LLM Imports: AST Enforced)"]
    RELAY[":8100 Hilum Relay<br/>hilum/protocol/v1 (v1.1.0) · JCS + Ed25519<br/>Timers · Authz Matrix · Append-Only SHA-256 Audit"]
    PGW[":8140 Patient Gateway (gateway.py)<br/>34-Term Pre-LLM Red-Flag Screen · Circuit Breaker"]
  end

  subgraph Harnesses["Asymmetric Role Agent Harnesses (UnsignedTurnDraft -> ClinicalGroundingGate)"]
    RAD[":8110 Hilum Radiologist Agent (radiologist-agent)<br/>DICOMweb + Hanging v2 + CinePlayer + 3 Guidelines + Preliminary SR"]
    PROV[":8120 Ordering Provider Agent<br/>FHIR R4 Chart Tools + RxNorm 0.2.0 + Selective Draft Orders"]
    NAV[":8160 Care Navigator and Technologist Agent<br/>Slot/Prior-Auth Prep + ED Bay Checks + Exam Milestones + Role Arsenal"]
    COMP["State-Gated Care Companion (companion.py)<br/>discloses_result: false · Muted on Red Flag or Chaos"]
  end

  subgraph Interop["Hospital EHR, PACS and Standards Interoperability (Levels 0 to 3)"]
    ADAPT[":8170 and :2575 Adapters Gateway<br/>SMART PKCE · Sub-2 s CDS Hooks · HL7v2 MLLP · FHIRcast · IID"]
    EHR["WintEHR (:3400 / :8000) + HAPI FHIR R4 (:8888)<br/>and SIIM Sandbox (FHIR R4/R5 + DICOMweb up to 10 req/s)"]
  end

  PACS <--> RELAY
  PACS <--> RAD
  CLIN <--> RELAY
  CLIN <--> PROV
  CLIN <--> NAV
  PAT <--> PGW
  PGW <--> RELAY
  PGW -. "blocked when circuit_breaker_open or chaos" .-> COMP
  RAD <-->|"WS /v1/ws/role (Ed25519 kid_rad)"| RELAY
  PROV <-->|"WS /v1/ws/role (Ed25519 kid_prov)"| RELAY
  NAV <-->|"WS /v1/ws/role (Ed25519 kid_nav)"| RELAY
  PROV <--> EHR
  ADAPT <--> EHR
  ADAPT <--> RELAY
```

### Core Safety and Protocol Invariants

1. **Verifier-unlocked signing (`hilum/agents/runner.py`):** A 341-LOC Python 3.12 async ReAct loop (`max_turns=3`, `max_peer_hops=1`, `8 s` per-call and `14 s` total budget) runs behind a single-method `AgentRuntime.run_turn()` seam, returns an `UnsignedTurnDraft`, and holds **no private keys**. In the reference agents, `ClinicalGroundingGate` re-fetches every cited FHIR and DICOM reference, rejects `entered-in-error` records, checks the fail-closed 16-concept NIH/NLM RxNav anticoagulant value set (`urn:openpacs:valueset:anticoagulants|0.2.0`), records `grounding_gate: UNLOCKED`, and only then signs with Ed25519. Unverifiable or forged citations fail closed.
2. **Relay admission verification and trace hash binding (`tr:<hash32>:<trig16>`):** Private tool-execution receipts (`agent_traces`, streamed over SSE to authorized clinicians and returning `403` to patients) bind cryptographically to each signed agent message via `idempotency_key = tr:<sha256(JCS(trace_hashes))[:32]>:<trigger_id[:16]>`. The relay verifies the Ed25519 signature and trace hash binding on admission, and `GET /v1/audit/verify` flags missing or mismatched traces against PostgreSQL triggers that enforce immutability on `relay_audit` and `agent_traces` (blocking `DELETE`, `TRUNCATE`, and arbitrary `UPDATE`).
3. **Zero-LLM emergency rail and Cures Act triage scoping:** `gateway.py` checks every patient input against a 34-term Unicode-normalized symptom list (`suppress_negation: false`) *before* calling the companion. Tapping a red-flag symptom displays `Call 911 now` on the phone in `<10 ms`, opens `circuit_breaker_open = True`, and surfaces a 1-tap **EMS Dispatcher Summary Card** containing verified non-diagnostic chart facts only. Free-text red flags immediately mute the companion and prompt a 1-tap urgent symptom confirmation before mounting `Call 911 now`. `discloses_result: false` scopes only emergency check-in and 911 triage so acute triage never leaks an unreleased clinical result; routine patient portal result release follows institutional EHR policy and applicable law.
4. **Separate version-bound human approvals and emergent allergy safety:** Approving a patient instruction (`instr.go_to_ed_now`), approving a Case D Scenario 3A patient-summary `disclosure`, and signing an EHR order (`CTA Pulmonary Arteries`) are separate human actions, each bound to `sha256(JCS(subject))` and exact FHIR `_history` version (`409 SUBJECT_CHANGED` on stale drafts). For Case A's prior moderate iodinated contrast reaction (`SNOMED 293637006` `Contrast media allergy`; chart narrative `diffuse urticaria`), the ordering clinician reviews urgency and institutional IV emergency premedication protocol with radiology or evaluates a V/Q scan alternative before signing, rather than delaying emergent PE evaluation for a 13-hour oral prednisone regimen.
5. **Privacy-by-default model agnosticism:** Hilum runs across `openai`, `anthropic`, `gemini`, `ollama`, `vllm`, and `mlx` in `DEMO_MODE=live|local|replay`, with `AGENT_RUNTIME=replay` overriding `DEMO_MODE` to surface the `REPLAY` badge (switchable in `<15 s`). `.env.example`, `hilum/llm/egress.py`, and `scripts/gen_env.py` (`make env`) default `OPENPACS_PHI_EGRESS_ALLOW` strictly to on-premises `ollama,vllm,mlx` with local-host validation on local providers and never auto-enable cloud PHI egress. Cloud egress fails closed unless explicitly opted in (for example `OPENPACS_PHI_EGRESS_ALLOW=openai,anthropic` during synthetic evaluation).

### Repository Layout

| Directory | Responsibility |
| :--- | :--- |
| `hilum/protocol/v1/` | Frozen `contract_version: "1.1.0"` JSON Schemas, canonical `roles.json`, `rxnorm-anticoagulants.json`, and signed test vectors |
| `hilum/relay/` | Deterministic zero-LLM relay (`:8100`): JCS + Ed25519 verification, `policy.py` authz matrix, escalation timers, immutable SHA-256 audit |
| `hilum/agents/` | Role agent harnesses (`radiologist`, `provider`, `navigator`, `patient`), `runner.py`, `ClinicalGroundingGate`, and zero-LLM `patient/gateway.py` |
| `hilum/llm/` & `hilum/sdk/` | Provider-agnostic LLM adapters, local-only PHI egress policy, replay runtime, and Python / TypeScript (`@hilum/sdk`) signing SDKs |
| `openpacs/` | OHIF v3 extension (`openpacs/extension/`), viewer config (`openpacs/viewer/`), Hanging Protocol v2, Viewer Bridge WS (`:8130`), Whisper ASR (`:8150`) |
| `apps/` | Clinician Inbox & `/stage` (`apps/clinician/`, `:3100`), Patient Care Portal (`apps/patient/`, `:3200`), and generated frozen `apps/shared/clinical-strings.ts` |
| `integrations/` | Adapters gateway (`:8170` / `:2575`: SMART PKCE, CDS Hooks 2.0, HL7v2 MLLP, FHIRcast, IHE IID, RSNA MIRA), WintEHR, and SIIM clients |
| `config/`, `data/`, `scripts/`, `tests/` | Single-source clinical copy (`config/question-library/core.v1.yaml`), 3 guidelines, 3 ordersets, 28 role YAMLs, synthetic seeds, replay bundle, preflight/lint scripts, and pytest + Playwright suites |

---

## 4. Seven-Family Healthcare Role Harness Taxonomy

Hilum stores roles as declarative registry data. `hilum/protocol/v1/roles.json` defines `10` canonical wire roles (pinned per thread via `role_registry_hash` at `/.well-known/agent-card.json`), while [`config/roles/arsenal/`](docs/roles/README.md) organizes **`7` role families across `27` role harness specs** (`7` family parents + `20` subspecialty harnesses, plus `index.yaml` = `28` registry YAML files).

On `/stage`, the top-bar **Harness Wizard** opens the full-viewport **`Hilum | Role-Harness Wizard`** page overlay (`Back to Live Stage`). It pairs a numbered **`25`-role directory** (`22` clinical and operations harnesses from `config/roles/arsenal/` plus `3` hospital operational templates: Patient Care Advocate, Transporter, and Reading Room Coordinator) and **`+ Create Custom Role Harness`** with a three-section workbench (`01 Model Backend`, `02 Capabilities`, `03 Escalation`) and a dark **`Enforced on the Hilum Wire`** rail that renders live `harness.yaml` previews with WebCrypto SHA-256 digests.

The live **7-Family Healthcare Role Harness Arsenal** also runs at `:3100/?view=directory`, and hospitals can register new subspecialty or service roles via `POST /v1/directory/agents` without changing the frozen `v1.1.0` envelope schema. A standalone static **Hilum Role Studio** HTML walkthrough lives at [`docs/pitch/role-wizard/index.html`](docs/pitch/role-wizard/index.html).

| # | Healthcare Role Family | Subspecialty / Modality Harnesses | Protocol Capabilities and Human Gate Boundaries |
| :-: | :--- | :--- | :--- |
| **1** | **Radiologist (`Hilum Radiologist Agent`)** | `Abdominal`, `Chest`, `Neuro`, `MSK`, `IR`, `Breast` *(study protocoling built into every Radiologist harness; wire ID `radiologist-agent`)* | Built-in study protocoling, voice/chip/typed Hanging Protocol v2, multimodal WADO-RS navigation and Cornerstone `CinePlayer` with 1-click Undo, DICOMweb and guideline grounding, unsigned preliminary DICOM SR export (accepted numeric measurements decodable), non-closing phone readback (`may_acknowledge: false`) |
| **2** | **MD / DO (Ordering and Covering Physician)** | `ED`, `Hospitalist`, `Ortho`, `Oncology`, `PCP` | Accountable LIP critical-result receipt (`may_acknowledge: true`), FHIR chart Q&A + 1-hop radiology A2A, separate version-bound instruction and EHR order signing |
| **3** | **NP / PA (Specialty Clinician)** | `ED`, `Ortho`, `Hospitalist`, `Oncology`, `Primary Care` | Accountable LIP critical-result receipt (`may_acknowledge: true`), specialty clinical follow-up, separate version-bound order and instruction approvals |
| **4** | **Radiology Technologist** | `CT`, `US`, `MRI`, `X-Ray/Fluoro` | Modality safety and contrast prep checklist, delegated handoff acceptance, `arrived` -> `exam_started` -> `exam_completed` milestones (`status.scan_complete` emitted only after `exam_completed`; `may_acknowledge: false`) |
| **5** | **Scheduler** | `Diagnostic Scheduling` | Outpatient and urgent follow-up slot coordination (`appointment_booked`, `no_show`; `may_acknowledge: false`) |
| **6** | **Patient Care Coordinator / Navigator** | `Care Navigation & Barrier Support` *(plus 3 operational templates in Harness Wizard: Patient Care Advocate, Transporter, Reading Room Coordinator)* | `:8160` 4th-party harness; wakes on non-emergency patient free text to extract clinician-only **Patient Advocate** barriers (transport, mobility, caregiving, contrast worry; may raise `possible_red_flag`, never clear it; `may_acknowledge: false`) |
| **7** | **Patient / Patient Proxy** | `Patient`, `Authorized Proxy` | `link+dob` check-in (`discloses_result: false`), `<10 ms` deterministic 911 card + EMS Dispatcher Summary Card, state-gated plain-English logistics Care Companion |

---

## 5. Quickstart and Hospital Deployment Ladder

**Prerequisites:** Python 3.12+, Node.js 22+, `make`, `gitleaks` (for `make scan-secrets` / `make check-gates`), local Homebrew PostgreSQL binaries (for `hilum/relay/tests/`), and Docker with Compose v2 (required only when booting containers).

### Option A: Verify Committed Replay Assets and Offline Gates (Clean Clone, Zero Keys)

A fresh clone needs **zero cloud API keys**, **zero external EHR**, and **zero prepared DICOM cache** to verify the committed replay bundle (`data/replay/manifest.json`: `25` SHA-256 verified assets, `23` JSON cassettes + `2` WAV voice fixtures, `0` pixel/`data_b64` payloads) and execute the offline pre-merge gate (mirroring `.github/workflows/ci.yml`):

```bash
# 1. Verify committed replay assets and loopback posture immediately (stdlib Python only, zero installs)
python3 -B scripts/preflight_stage.py --offline-only --expect-mode replay

# 2. Install Python and JS/TS packages (CI-mirrored setup; auto-detected by Makefile)
python3 -m venv .venv
.venv/bin/pip install . av numpy python-multipart
for d in openpacs/extension apps/clinician apps/patient hilum/sdk/ts; do npm --prefix "$d" install --no-package-lock; done

# 3. Run the complete offline gate (ui-lint, clinical strings, anti-stub, dist parity, JS/TS, pytest, gitleaks)
make check-gates
```

`hilum/relay/tests/conftest.py` invokes local Homebrew PostgreSQL binaries (`/opt/homebrew/bin/{initdb,pg_ctl}`) and `make scan-secrets` requires `gitleaks`. On Linux or hosts without Homebrew PostgreSQL or `gitleaks`, run `make ui-lint check-clinical-strings check-anti-stub check-dist test-js && .venv/bin/python -m pytest -q -rs -m "not live" --ignore=hilum/relay/tests`.

To boot the containerized stage on a bare clean clone in zero-key replay mode (uploading the bundled 30-instance `data/sample-study` when no prepared DICOM cache or external WintEHR `:8888` is present):

```bash
make fetch-assets   # Cache offline faster-whisper-base.en weights (and prepared DICOM if present)
make env            # Generate local Postgres/Orthanc passwords + local-only .env defaults (chmod 600)
DEMO_MODE=replay AGENT_RUNTIME=replay docker compose -f docker-compose.yml -f docker-compose.v2.yml --env-file .env --profile wave2 up -d --wait
make seed           # Upload bundled 30-instance sample study (plus prepared DICOM and WintEHR FHIR when present)
make smoke-v2 && python3 scripts/probe_staging_wiring.py --wave 2
# Open http://localhost:3100/stage in a browser (confirm the REPLAY badge)
```

### Option B: Prepared Demo Host (`13` Long-Running Services + `hilum-db-init`)

Running the full 4-case live or replay stage with fail-closed `make preflight` and `make test-golden-path` requires three prepared-host dependencies:

1. **`OPENPACS_PREPARED_DICOM_SRC`** pointing to the `7` clinical manifest studies (copied into `.cache/dicom-prepared` by `make fetch-assets`).
2. **Local WintEHR / HAPI FHIR R4** serving Cases A-D on `:8888` (UI `:3400`, API `:8000`).
3. **Offline Whisper weights** cached by `make fetch-assets` (plus either a local `ollama`/`vllm`/`mlx` model, or `OPENAI_API_KEY`/`ANTHROPIC_API_KEY` with an explicit `OPENPACS_PHI_EGRESS_ALLOW` opt-in for synthetic live evaluation; omit cloud keys when running with `DEMO_MODE=replay AGENT_RUNTIME=replay`).

```bash
# 1. Cache offline faster-whisper-base.en ASR weights and prepared DICOM studies
make fetch-assets

# 2. Generate local .env secrets (chmod 600) and start the Wave 2 stack
make up-v2
# Explicit Compose equivalent:
# make env && docker compose -f docker-compose.yml -f docker-compose.v2.yml --env-file .env --profile wave2 up -d --wait

# 3. Seed all synthetic studies/FHIR, run fail-closed stage preflight, and execute golden-path integration + E2E tests
make seed && make preflight && make test-golden-path
```

`make preflight` passes `--expect-mode "${DEMO_MODE:-live}"` to `scripts/preflight_stage.py`, verifying service health, `/v1/audit/verify`, all `7` manifest studies in Orthanc, and WintEHR HAPI FHIR (`:8888`) landmarks (run `DEMO_MODE=replay make preflight` for full prepared-host replay verification). Once seeded, run `make preflight` or `make test-golden-path` standalone (install Playwright dependencies once with `npm --prefix tests/e2e install --no-package-lock`).

### Prepared Imaging Cache and Seeded Studies

- **`OPENPACS_PREPARED_DICOM_SRC` (optional):** Point this variable (or pass `--dicom-src`) to a local directory of prepared DICOM studies so `scripts/fetch_assets.py` populates `.cache/dicom-prepared`. An existing populated cache is reused automatically. Without a prepared cache, `make seed` uploads only the bundled 30-instance `data/sample-study`.
- **Seeded studies:** With the prepared cache present, local Orthanc holds **`8` synthetic DICOM studies (`1,046` instances)**. `data/seed/manifest.json` declares `7` studies (`6` clinical demo studies across Cases A-D plus **`Case E`**, `SYN-ACC-E001`, a reserve DICOM-only abdominal CT with `fhir_bundle: null`), and `data/sample-study` provides the eighth study (`30` instances). `make preflight` verifies all `7` manifest studies are present. The alternate negative Case A CTPA (`139` instances in `alternate_studies`) loads only when running `scripts/seed_sample.py --include-negative`.

### Progressive Hospital Deployment Ladder (`Level 0` to `Level 3`)

| Level | Hospital IT Footprint | Standards and Interfaces | Production PHI Egress Default (`.env.example` / `egress.py`) |
| :--- | :--- | :--- | :--- |
| **Level 0** | **Zero EHR interface work** (runs beside any PACS/EHR tomorrow) | Standalone accession URL (`:3100/?accession=...`) + scannable patient QR code | Local-only (`ollama,vllm,mlx` unless explicitly opted in) |
| **Level 1** | **Standard HL7v2 feed** | MLLP TCP `:2575` (`ADT^A04` arrival, `ORM^O01`/`OMI^O23` orders, `ORU^R01` reports) | Local-only (`ollama,vllm,mlx`) |
| **Level 2** | **Embedded EHR launch and advisory cards** | SMART on FHIR OAuth2/PKCE (`S256`) + `<2 s` cached CDS Hooks 2.0 (`hilum-patient-view`, `hilum-order-sign`; `0` sync LLM calls) + HMAC FHIR Subscriptions | Local-only unless hospital sets `OPENPACS_PHI_EGRESS_ALLOW` |
| **Level 3** | **Real-time context sync and structured reporting** | FHIRcast (`409` `versionId` guard), IHE IID (`RAD-106`), unsigned preliminary DICOM SR (`PARTIAL` / `UNVERIFIED` / `PRELIMINARY`; accepted numeric measurements decodable) | Local-only unless hospital sets `OPENPACS_PHI_EGRESS_ALLOW` |

### Live Cockpit URLs and Service Ports

| Port | Service | Purpose |
| :--- | :--- | :--- |
| **`http://localhost:3000`** | **OpenPACS Viewer** | OHIF v3 (`ohif/app:v3.12.17`, MIT) + **Hilum Radiologist Agent** dark-slate cockpit extension (full-width viewport on load, on-demand Hilum launcher, WADO-RS navigation, `CinePlayer` 1-click Undo) + Orthanc `26.11.0` DICOMweb proxy |
| **`http://localhost:3100`** | **Clinician Inbox and `/stage`** | Daylight clinician EHR shell (`Inbox` with above-the-fold clinical chat, `/stage` `AgentWire` 3-pane coordination stage, `Level 0 Lookup`, `Navigator`, `Agents` 7-family directory, `Harness Wizard`) |
| **`http://localhost:3200`** | **Patient Care Portal** | Mobile check-in (`/l/<token>`, Case A DOB `1958-03-14`), `<10 ms` 911 safety net, EMS Dispatcher Summary Card, above-the-fold state-gated Care Companion |
| `127.0.0.1:8100` | **Hilum Relay** | Signed envelope store, authz matrix, escalation timers, `/v1/jwks`, `/v1/audit/verify` (zero LLM imports) |
| `127.0.0.1:8110` | **Hilum Radiologist Agent** | Wire ID `radiologist-agent`; DICOMweb, WADO-RS navigation, Hanging Protocol v2 DSL, 3 trimmed guidelines, unsigned preliminary DICOM SR export |
| `127.0.0.1:8120` | **Provider Agent** | FHIR R4 chart tools, NIH RxNav anticoagulant check, 1-hop peer A2A, selective versioned order drafts |
| `127.0.0.1:8130` | **Viewer Bridge WS** | *(Wave 2 profile)* Schema-validated `openpacs.viewer/1` WebSocket command bridge |
| `127.0.0.1:8140` | **Patient Gateway** | AST-enforced zero-LLM `gateway.py` + fenced Wave 2 `companion.py` |
| `127.0.0.1:8150` | **Whisper ASR Sidecar** | Offline `faster-whisper-base.en` int8 in-RAM radiology dictation (`0` disk writes) |
| `127.0.0.1:8160` | **Navigator and Tech Agent** | *(Wave 2 profile)* Dual Care Navigator and Technologist personas: slot/prior-auth prep, ED bay checks, Patient Advocate barriers, exam milestones, 7-family Role Arsenal |
| `127.0.0.1:8170` / `2575` | **Adapters Gateway** | *(Wave 2 profile)* SMART PKCE, `<2 s` cached CDS Hooks 2.0, HL7v2 MLLP, FHIRcast, IHE IID, RSNA MIRA |
| `127.0.0.1:8042` / `4242` | **Orthanc Server** | Unmodified `orthancteam/orthanc:26.11.0` DICOMweb / HTTP API (`:8042`) and DIMSE (`:4242`) |
| `127.0.0.1:5532` | **PostgreSQL 16** | Local datastore for Orthanc index (`orthanc`) and immutable Hilum audit tables (`hilum`: `relay_audit`, `agent_traces`) |

---

## 6. Verification, Governance, and Licensing

```bash
python3 -B scripts/preflight_stage.py --offline-only --expect-mode replay  # Clean-clone replay asset & posture check (25 verified)
make test-unit                                       # Offline Python unit suite, pytest -m "not live" (1,500 passed)
make test-js                                         # JS/TS typecheck, builds, and unit tests (215: 77 OpenPACS + 86 Clinician + 39 Patient + 13 @hilum/sdk)
python3 -m pytest -q tests/pytest                    # Live/replay golden-path integration against a prepared running stack (220 passed)
npm --prefix tests/e2e test                          # Playwright browser E2E golden paths (26/26 in both Offline Replay and Live AI modes)
make preflight                                       # Prepared-host stage gate: replay bundle hashes, mode/chaos, 7 manifest studies, WintEHR HAPI, /v1/audit/verify
make ui-lint                                         # Clinical copy and daylight surface check (0 violations)
make check-clinical-strings                          # Verify byte-identical frozen clinical copy (config/generate_clinical_strings.py --check)
make scan-secrets                                    # gitleaks git + working tree scan (0 leaks)
make check-gates                                     # Full offline pre-merge gate: ui-lint, check-clinical-strings, check-anti-stub, check-dist, test-js, test-unit, scan-secrets
```

`make test-unit` executes only the offline Python suite. `make check-gates` runs the full offline pre-merge gate listed above; it does not start containers or run `make preflight` or the two stack-dependent golden-path suites (`make test-golden-path` runs `tests/pytest` and Playwright E2E together on a prepared demo host).

| Verified Artifact | Verified Count |
| :--- | :--- |
| Python offline unit tests (`make test-unit`) | `1,500` passed |
| Golden-path integration pytest (`tests/pytest`) | `220` passed |
| JS/TS unit tests (`make test-js`) | `215` (`77` OpenPACS OHIF extension, `86` Clinician app, `39` Patient app, `13` `@hilum/sdk`) |
| Playwright E2E (`tests/e2e`) | `26/26` passed in Offline Replay and Live AI modes |
| Role-Harness Wizard directory | `25` built-in role harnesses in `/stage` Harness Wizard (`7` families, `28` YAML files in `config/roles/arsenal/`, `10` wire roles in `roles.json`) |
| Replay bundle (`data/replay/manifest.json`) | `25` SHA-256 verified assets (`23` JSON cassettes + `2` WAV voice fixtures), `0` pixel/`data_b64` leaks |
| Local Orthanc seed | `8` synthetic DICOM studies (`1,046` instances: `7` manifest studies + `data/sample-study`) |

- **Zero Real PHI and Ethical Sandbox Use:** All patient records are 100% synthetic charts and identifiers (`SYN-MRN-000001` through `SYN-MRN-000005`), paired with audited public, de-identified research imaging: **CC BY 4.0** (`FUMPE`, `ThrombUS+`, `Adrenal-ACC-Ki67-Seg`) and **CC BY 3.0** (`TCGA-LIHC`) via TCIA (`Clark et al., 2013`). Shared SIIM hackathon servers are accessed strictly at `<=10 req/s` and are never scanned or load-tested. See [`SECURITY.md`](SECURITY.md) for local binding and vulnerability reporting rules.
- **License and Third-Party Notices:** All OpenPACS + Hilum code in this repository is licensed under the **[Apache License 2.0](LICENSE)**. Orthanc runs strictly as an unmodified official container image (`orthancteam/orthanc:26.11.0`, GPLv3 core + AGPLv3 official plugins) inside its own process and network boundary; OHIF v3 (`ohif/app:v3.12.17`) and `faster-whisper` run under MIT; WintEHR runs under Apache-2.0. Complete dataset citations and license attributions live in **[`THIRD_PARTY.md`](THIRD_PARTY.md)**.
