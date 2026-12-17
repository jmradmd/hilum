# <img src="docs/assets/hilum-mark.svg" width="36" height="36" align="absmiddle" alt="Hilum logo" /> Hilum + OpenPACS

**Open interoperability protocol for closed-loop clinical communication across human-led, role-specific AI agents.**

*DICOM* decoupled medical imaging from scanner vendors. *FHIR* decoupled medical records from EHR vendors. **Hilum** brings that same separation to clinical AI: an open, vendor-neutral wire protocol across any clinical application, model backend, or hospital stack. In **Mashar et al. (*JACR* 2025)**, missing closed-loop follow-through accounted for **`69/302 (22.8%)`** of communication errors across `285` radiology safety incidents.

**OpenPACS** is the working research reference deployment across Orthanc/OHIF, WintEHR, SIIM, and a patient's mobile phone. When an outpatient with a leg DVT taps `Chest pain` in an active check-in, the phone inserts the `Call 911 now` card into the local DOM in `<10 ms` (with visibility asserted separately in E2E while delivery is held) and submits the symptom response. Once delivered, the relay opens a fresh Category 1 gate, Dr. Rostova acknowledges it in `Clinical Inbox`, and the OpenPACS viewer mirrors the verified receipt into the unsigned radiology report. The viewer helps navigate, the radiologist interprets, and the named clinician signs. The entire life-safety path keeps working with every AI model unplugged.

> **Apps host the agents, the hospital owns the rules, and the Hilum wire enforces them.**

**[Hilum Protocol Specification & Documentation (hilum.net)](https://hilum.net)** · **[Watch the Live RSNA 2026 Demo Video (YouTube)](https://youtu.be/AM0qH3uA-sE)** · **[RSNA Chicago Build Diff (`v0.1.0...v0.3.1`)](https://github.com/jmradmd/hilum/compare/v0.1.0...v0.3.1)** · **[Latest Release (`v0.3.1`)](https://github.com/jmradmd/hilum/releases/tag/v0.3.1)**

[![OpenPACS + Hilum RSNA V3 Live Stage Cockpit](docs/pitch/deck/v3/stage-live-v3.png)](https://youtu.be/AM0qH3uA-sE)

*Prepared Live AI capture of `/stage`: OpenPACS OHIF v3 with the `Hilum Radiologist Agent` sidebar, `Coordination feed` (`3 of 3 signatures verified`), Patient Care Portal, and Clinical Inbox.*

- **Regulatory and Data Notice:** Not FDA-cleared. Research and evaluation use only. Every clinical chart, accession, patient screen, and scenario uses **100% synthetic charts and identifiers** (`SYNTHETIC DATA`) paired with public, de-identified research imaging (`0/1,155` DICOM headers with `BurnedInAnnotation=YES`, `0/1,155` with `OverlayData`, plus visual contact-sheet review; see [`THIRD_PARTY.md`](THIRD_PARTY.md)). Institution names are fictional; patient-facing emergency destinations (`100 Synthetic Medical Plaza, Chicago, IL 60699`) and demo phone numbers (`555-01xx`) are synthetic placeholders, not real care destinations.
- **Clinical and Engineering Contributors:** **Jacob Mandel, MD**; **Elizabeth M. Hecht, MD** (Weill Cornell Medicine); **Jacob Kazam, MD**; **Norio Nakata, MD, PhD**.
- **RSNA Chicago Build Transparency:** Compare the `v0.1.0` starter PACS baseline (`0d2ee56`) against current `HEAD` in any local checkout with `git diff v0.1.0 HEAD` and `git log --oneline v0.1.0..HEAD`. On GitHub, the full RSNA Chicago diff resolves at **[`compare/v0.1.0...v0.3.1`](https://github.com/jmradmd/hilum/compare/v0.1.0...v0.3.1)**, **[`compare/v0.1.0...v0.3.0`](https://github.com/jmradmd/hilum/compare/v0.1.0...v0.3.0)**, and **[`compare/v0.1.0...main`](https://github.com/jmradmd/hilum/compare/v0.1.0...main)**.

## 60-Second Judge and Evaluator Entry Point

| Check | Command or Artifact | What It Shows |
| :--- | :--- | :--- |
| **Live demo video (YouTube)** | **[https://youtu.be/AM0qH3uA-sE](https://youtu.be/AM0qH3uA-sE)** | End-to-end RSNA 2026 live `/stage` walkthrough: OpenPACS WADO-RS + Cine, bidirectional signed A2A, `<10 ms` patient `Call 911 now` rail, named MD receipt, and WintEHR readback |
| **Offline replay verifier** (`Python 3.12+`; min `3.10+`) | `python3 -B scripts/preflight_stage.py --offline-only --expect-mode replay` | Runs on a clean clone with zero API keys or installs; prints `PREFLIGHT PASS (mode=replay, ..., checks={'replay_assets_verified': 25})` after verifying all `25` SHA-256 replay hashes, cassette pixel/`data_b64` sentinels, and `PATIENT_BIND` PIN posture |
| **Live V3 stage capture** | [`docs/pitch/deck/v3/stage-live-v3.png`](docs/pitch/deck/v3/stage-live-v3.png) | Prepared 4-panel `/stage` cockpit (OpenPACS OHIF v3, `Coordination feed`, Patient Care Portal, Clinical Inbox) |
| **5-slide Theater 1 deck** | [`docs/pitch/deck/hilum-rsna-2026-v3-5slide.pdf`](docs/pitch/deck/hilum-rsna-2026-v3-5slide.pdf) | Concise RSNA Theater 1 architecture and clinical impact deck |
| **Timed stage script** | [`docs/pitch/DEMO_SCRIPT_V3.md`](docs/pitch/DEMO_SCRIPT_V3.md) | Click-by-click 5-minute walkthrough across Cases A-D and fallback drills |

---

## 1. Two Layers: `Hilum` Protocol and `OpenPACS` Reference Build

Hospitals are deploying isolated point AI tools inside radiology viewers, EHRs, scheduling queues, and patient portals. Single-vendor assistants fail in two predictable ways:

1. **Cross-vendor tool silos:** An ordering clinician's EHR assistant cannot inspect imaging series, and a radiologist's PACS assistant cannot draft orders or coordinate clinic schedules. Bridging them usually requires brittle point-to-point glue.
2. **Model failure on life-safety paths:** When an LLM hallucinates a citation, stalls, or goes offline, critical findings linger in hold queues and patient triage degrades.

### The Protocol Layer (`hilum/`, `contract_version: "1.1.0"`, closed JSON Schemas)

- **Asymmetric peer-to-peer A2A:** Each clinical role runs an isolated assistant with scoped tools. The ordering provider agent (`:8120`) holds FHIR chart tools and versioned draft orders with zero DICOMweb access; when asked *"Which ultrasound clip confirms the DVT?"*, it sends an Ed25519-signed `question` to the **Hilum Radiologist Agent** (`:8110`) and receives a separately signed, citation-checked `answer`. Conversely, `:8110` holds DICOMweb, viewer navigation, and read-only patient-scoped FHIR context (`sources.py`) with zero order writing, and can query `:8120` over signed A2A (`radiologist_kid != provider_kid`) for a grounded 2 to 3 sentence summary without creating phantom inbox threads.
- **Verifier-unlocked signing:** Models never hold signing keys and return only an `UnsignedTurnDraft`. In reference agents, `ClinicalGroundingGate` validates cited FHIR, imaging, and guideline evidence before unlocking Ed25519 signing. Relay admission verifies signatures and rejects mismatched trace bindings when receipts exist; `GET /v1/audit/verify` flags missing or mismatched traces across the full audit chain.
- **Zero-LLM life-safety spine:** `hilum/relay/` (`:8100`) and `hilum/agents/patient/gateway.py` contain zero LLM or outbound HTTP client imports (AST-enforced). On `:8140`, `patient/app.py` executes `gateway.py`'s deterministic check-in and 911 screen ahead of the gated Wave 2 `companion.py`. Local `<10 ms` `Call 911 now` DOM insertion, atomic Category 1 escalation, named human receipt, and SHA-256 audit verification all run with every AI worker off (`LLM_CHAOS_OFFLINE=1`).

### The Reference Deployment (`openpacs/`, `apps/`)

OpenPACS runs Hilum across four live surfaces:

- **OpenPACS Viewer (`:3000`):** Opens `Study List` at root; study routes launch OHIF v3 + Orthanc full-width with the **Hilum Radiologist Agent** (`radiologist-agent`) sidebar closed until toggled from the bottom-right launcher. Includes multimodal WADO-RS navigation and extension-managed Cornerstone cine playback (`CinePlayer`) with 1-click Undo (20-entry stack).
- **Clinical Inbox, `/stage`, and Navigator (`:3100`):** Daylight clinician shell pairing above-the-fold `Hilum Chat`, the `/stage` `Coordination feed` (`AgentWire`), `Lookup` (Level 0 accession URL), `Navigator`, the `Agents` 7-family directory, and `Harness Wizard`.
- **Patient Care Portal (`:3200`):** Mobile web check-in and emergency safety net with above-the-fold state-gated Care Companion chat.
- **EHR and Sandbox Interoperability:** External local WintEHR / HAPI FHIR R4 (`:3400` / `:8888`) and the SIIM hackathon cloud sandbox.

### Built for Community, Rural, and Low-Resource Health Systems

Academic medical centers can license multi-million-dollar proprietary PACS and EHR AI suites. Community hospitals, rural clinics, and low-resource health systems in low- and middle-income countries (LMICs) cannot. Hilum ships under Apache-2.0 on free Orthanc/OHIF and open FHIR/HL7v2 standards, and runs small on-premises models through local inference runtimes (`ollama`, `vllm`, `mlx`) when cloud APIs are unaffordable or restricted. The 911 card mounts locally even when connectivity drops, and patients check in via mobile web link with no app download.

---

## 2. Clinical Problem: Closing the Loop on Actionable Findings

Accurate image interpretation does not guarantee timely clinical action. In **Mashar et al. (*J Am Coll Radiol.* 2025;22(8):912-916; DOI: `10.1016/j.jacr.2025.04.030`; PMID: `40320190`)**, lack of closed-loop communication accounted for **`69/302 (22.8%)`** of communication errors across `285` radiology safety incidents (an aggregate figure not subdivided by workflow). The ACR Actionable Findings framework (Larson et al., *JACR* 2014;11(6):552-558; DOI: `10.1016/j.jacr.2013.12.016`; PMID: `24485759`) defines urgency-tiered handoff categories, and Joint Commission **NPG.01.02.01 (formerly NPSG.02.03.01)** requires timely reporting of critical test results, written procedures, and timeliness evaluation.

To close that gap across the reading room, Hilum implements four clinical communication archetypes developed with **Elizabeth M. Hecht, MD** (Weill Cornell Medicine): acute emergent handoff, actionable incidental protocoling, context-sensitive known versus new malignancy outreach, and direct patient safety-net screening. Across all four workflows, the wire enforces four deterministic guarantees:

| Clinical Failure Point | Traditional Workflow Failure Mode | Deterministic Hilum Protocol Guarantee |
| :--- | :--- | :--- |
| **1. Wrong or unreachable recipient** | Paging the wrong service, unmonitored inboxes, or stalled outpatient follow-up | Threads pin their creation-time `roles.json` registry. Server timers advance escalation levels on the wire (`ordering_provider` -> `covering_provider` -> `department_on_call` for Cat 1 and 2; `ordering_provider` -> `covering_provider` + `care_navigator` in parallel for Cat 3). Exhausted threads enter `EXPIRED` yet stay open and acknowledgeable, with Cat 1 repeating alerts. |
| **2. Acknowledgment never captured** | Voicemails, informal chats, or non-clinician intermediaries treated as closure | Runtime policy (`hilum/relay/policy.py`) limits accountable receipt to a named `ordering_provider` or `covering_provider` holding `MD`, `DO`, `PA`, or `NP` credentials (narrower than `roles.json`, which allows `department_on_call` in schema). Every new Cat 1 gate requires fresh receipt. Verbal consults (`rad_noted:`) and Care Navigators (`may_acknowledge: false`) never close a gate. |
| **3. Acknowledgment never documented** | Radiologists spending minutes on hold and retyping who took a critical call | Named-clinician acknowledgment emits a relay-signed receipt verified in-browser against `/v1/jwks`. Unsigned reports mirror that verified line; clicking `Document in Report` then `Insert` confirms Hilum's frozen communication template into the OpenPACS Report tab (post-sign inserts create a confirmed `Addendum`). *"Nobody typed it, and no AI wrote it."* |
| **4. Outpatient deteriorates at home** | Discharged patients develop acute symptoms before follow-up; chatbots risk disclosing unreleased diagnoses | QR/link check-in (`link+dob`), pre-LLM 34-term normalized symptom screen, `<10 ms` local `Call 911 now` DOM insertion (if disconnected, the phone queues the symptom response in an offline outbox; `"Your care team has been alerted"` waits for delivery confirmation), a `Show / Read to 911 Dispatcher` button that opens the non-diagnostic **EMS Dispatcher Summary Card** on a separate tap (`discloses_result: false`, verified chart facts + patient-reported symptoms only), circuit-broken Care Companion, and separate clinician-approved ER instruction. |

### Synthetic Clinical Evaluation Cohort (`Cases A-D` on `/stage`)

| Case | Synthetic Patient and Study | Clinical Context | Demonstrated Hilum Protocol Path |
| :--- | :--- | :--- | :--- |
| **Case A** | Maribel (`SYN-MRN-000001`, DOB `1958-03-14`); US duplex `SYN-ACC-A001` + follow-up CTPA `SYN-ACC-A002` | POD5 right TKA; enoxaparin stopped POD2 for surgical hematoma (`Hgb 12.4` -> `9.1 g/dL`); prior moderate iodinated contrast reaction with diffuse urticaria | Outpatient right popliteal DVT (`Cat 2`) -> patient taps `Chest pain` -> local `<10 ms` `Call 911 now` DOM insertion (with optional `Show / Read to 911 Dispatcher` EMS card) and queued symptom delivery -> relay opens atomic `Cat 1` gate -> named MD receipt -> separate ER instruction approval and WintEHR CTA PE order review |
| **Case B** | Desmond (`SYN-MRN-000002`); ED CTPA `SYN-ACC-B001` | Acute bilateral central PE (`Cat 1`, `RV/LV = 0.89`); s/p laparoscopic sigmoid colectomy; apixaban stopped 48 hours pre-op, resumption deferred after self-limited POD4 anastomotic GI bleed (`Hgb 13.2` -> `11.2 g/dL`) | Acute emergent two-party handoff, technologist ED CT Bay 2 verification, and citation-verified anticoagulant and bleeding-history chart Q&A |
| **Case C** | Corinne (`SYN-MRN-000003`); CT abdomen/pelvis `SYN-ACC-C001` | Indeterminate right adrenal nodule (`Cat 3`); CKD stage 3a (`eGFR 54`), mild claustrophobia, prior mild iohexol contrast reaction | ACR Incidental Adrenal 2017 follow-up, radiologist-clinician protocoling to open-bore **non-contrast chemical-shift adrenal MRI**, and Care Navigator / Scheduler slot and prior-auth prep |
| **Case D** | Leonard (`SYN-MRN-000004`); Multiphasic liver MRI `SYN-ACC-D002` + 218-day prior `SYN-ACC-D001` | Arterial-phase hyperenhancing hepatic observation (`Cat 2`) in compensated HBV cirrhosis (`Child-Pugh A5`) | Voice/chip Hanging Protocol v2 prior comparison; **Scenario 3A** (known outside oncology care: version-bound `disclosure` approval; unenrolled patient portal stays idle) vs **Scenario 3B** (first-time suspected cancer: radiologist holds the Hilum outreach draft awaiting clinician callback, then logs verbal consult) |

---

## 3. Architecture and Cryptographic Safety Spine

```mermaid
flowchart TB
  subgraph Surfaces["Clinical and Patient Surfaces (Powered by Hilum Protocol)"]
    PACS[":3000 OpenPACS Viewer<br/>OHIF v3 + Orthanc + WADO-RS Vision<br/>Whisper ASR (:8150) + Viewer Bridge (:8130)"]
    CLIN[":3100 Clinical Inbox, /stage Coordination Feed, Navigator<br/>Lookup (Level 0) · 7-Family Agents Directory · Harness Wizard"]
    PAT[":3200 Patient Care Portal<br/>DOB Check-In · Sub-10 ms 911 DOM Rail + EMS Card"]
  end

  subgraph Spine["Deterministic Safety Spine (AST-Enforced Zero-LLM Modules)"]
    RELAY[":8100 Hilum Relay (hilum/relay/)<br/>contract v1.1.0 · JCS + Ed25519 · Timers<br/>Authz Matrix · Append-Only SHA-256 Audit"]
    PGW[":8140 Patient Service (app.py -> gateway.py)<br/>Zero-LLM gateway.py 34-Term Screen + Circuit Breaker"]
  end

  subgraph Harnesses["Asymmetric Role Agent Harnesses (UnsignedTurnDraft -> ClinicalGroundingGate)"]
    RAD[":8110 Hilum Radiologist Agent (radiologist-agent)<br/>DICOMweb + Hanging v2 + CinePlayer + 3 Guidelines<br/>Read-Only FHIR Context + Preliminary SR (No Order Writing)"]
    PROV[":8120 Ordering Provider Agent<br/>FHIR R4 Chart Tools + Pinned Anticoagulant Value Set 0.2.0<br/>Versioned Draft Orders (Zero DICOMweb Access)"]
    NAV[":8160 Care Navigator and Technologist Agent<br/>Slot/Prior-Auth Prep + ED Bay Checks + Exam Milestones"]
    COMP["Fenced Wave 2 Care Companion (companion.py)<br/>discloses_result: false · Muted on Red Flag or Chaos"]
  end

  subgraph Interop["EHR, PACS, and Standards Interoperability (Levels 0 to 3)"]
    ADAPT[":8170 and :2575 Adapters Gateway<br/>SMART PKCE · Cached CDS Hooks · HL7v2 MLLP · FHIRcast · IID"]
    EHR["External WintEHR (:3400 / :8000) + HAPI FHIR R4 (:8888)<br/>and SIIM Sandbox (FHIR R4/R5 + DICOMweb up to 10 req/s)"]
  end

  PACS <--> RELAY
  PACS <--> RAD
  CLIN <--> RELAY
  CLIN <--> PROV
  CLIN <--> NAV
  PAT <--> PGW
  PGW <--> RELAY
  PGW -.->|"blocked on circuit breaker or chaos"| COMP
  RAD <-->|"WS /v1/ws/role (session token) + HTTP POST (Ed25519)"| RELAY
  PROV <-->|"WS /v1/ws/role (session token) + HTTP POST (Ed25519)"| RELAY
  NAV <-->|"WS /v1/ws/role (session token) + HTTP POST (Ed25519)"| RELAY
  RAD <-->|"Read-only FHIR"| EHR
  PROV <--> EHR
  ADAPT <--> EHR
  ADAPT <--> RELAY
```

### Core Safety and Protocol Invariants

1. **Verifier-unlocked signing (`hilum/agents/runner.py`, 341 LOC):** This single module defines both `AgentRunner` (implementing `AgentRuntime.run_turn()` from `hilum/llm/types.py`, holding **no private keys**, and returning an `UnsignedTurnDraft`) and `ClinicalGroundingGate` (which alone holds the clinical Ed25519 signing handle). Runner defaults are `max_turns=3`, `max_peer_hops=1`, `8 s` per call, and `14 s` total; `MAX_AUTONOMOUS_A2A_HOPS=6` halts further autonomous clinical turns along an uninterrupted chain of agent-to-agent replies (allowing one terminal `agent_degraded` status reply at hop 7; a human or system turn resets the chain, and sibling branches count independently), and PACS navigation overrides to `max_turns=6`, `15 s` per call, and `25 s` outer budget. Before unlocking signing, `ClinicalGroundingGate` re-reads cited FHIR resources (from live FHIR, or a configured local seed, proposal, or scenario record in `provider/chart.py`), validates cited DICOM refs (accepting signed peer-vouched imaging refs from `:8110`), checks guideline refs against bundled YAML files, rejects `entered-in-error` records, checks the pinned static 16-RxCUI anticoagulant value set (`13` `IN` + `3` `PIN` members across `12` anticoagulants; OpenPACS value set `urn:openpacs:valueset:anticoagulants|0.2.0`, derived from NIH/NLM RxNav with zero live lookups), and logs `grounding_gate: UNLOCKED`. Unverifiable evidence fails closed.
2. **Relay admission, trace binding, and append-only audit (`tr:<hash32>:<trig16>`):** Role agent services store tool receipts in `agent_traces`: `/r/v1/threads/{id}/traces?stream=1` and `/pr/v1/threads/{id}/traces?stream=1` stream over SSE to authorized clinicians, whereas `/n/v1/threads/{id}/traces` returns a JSON snapshot (`403` to non-members on all three). Every envelope produced through `ClinicalGroundingGate` and published to the relay binds its executor receipts via `idempotency_key = tr:<sha256(JCS(trace_hashes))[:32]>:<trigger_id[:16]>`, submitted over HTTP `POST` (`hilum/sdk/py/client.py`), while `WS /v1/ws/role` streams thread events to session-authenticated subscribers (closed-thread navigator scheduling-readiness checks return a signed envelope directly without posting to the relay; `agent_traces` persistence is skipped on a fresh read with no matching unanswered trigger, whereas a matching unanswered trigger persists its trace rows and pending envelope). Relay admission verifies the Ed25519 signature and rejects mismatched trace bindings (`422 TRACE_HASH_MISMATCH`) when trace rows are found; untraced envelopes pass admission and are flagged afterward by `GET /v1/audit/verify` alongside any mismatches. PostgreSQL triggers make `relay_audit` and `agent_traces` append-only (`DELETE`, `TRUNCATE`, and arbitrary `UPDATE` blocked; `agent_traces` allows only the one-time `NULL` -> non-`NULL` binding of `message_id` and `kid`), and the SHA-256 hash chain makes mutations tamper-evident.
3. **Zero-LLM emergency rail and Cures Act scope:** On `:8140`, `app.py` runs `gateway.py`'s 34-term NFKC red-flag screen (`suppress_negation: false`) *before* invoking `companion.py`. Tapping a red-flag symptom in an active check-in inserts the `.emergency` `Call 911 now` card into the local DOM in `<10 ms` (with visibility asserted separately in E2E while delivery is held), latches `circuit_breaker_open = True`, and exposes `Show / Read to 911 Dispatcher`; a separate tap on that button opens the printable non-diagnostic EMS Dispatcher Summary Card (demo dialing is simulated by default via `DEMO_SAFE_DIAL=1`). If connectivity drops, the phone queues the symptom response in an offline outbox; `"Your care team has been alerted"` appears only after delivery confirmation. On the portal home screen, free-text red flags surface the urgent 911 path immediately; during active check-in, they mute the companion and prompt a 1-tap confirmation first. `discloses_result: false` scopes emergency triage and the EMS card so acute triage never leaks an unreleased diagnosis. Routine EHR portal release follows institutional policy and law; in Scenario 3B, Hilum holds its own outreach draft for a tracked clinician callback without indefinitely blocking finalized EHR reports.
4. **Separate version-bound human approvals and emergent allergy safety:** Three human actions stay distinct and cryptographically bound: (a) patient instruction approval (`instr.go_to_ed_now`) hashes item ID, curated ER destination, locale, `discloses_result: false`, and rendered text; (b) Case D Scenario 3A patient-summary `disclosure` hashes the versioned summary, study UID, and source references; (c) EHR order signing (`CTA Pulmonary Arteries`) binds both the draft hash and the exact FHIR `_history` revision (`409 SUBJECT_CHANGED` on stale drafts). For Case A's prior moderate iodinated contrast reaction with diffuse urticaria, the ordering clinician reviews urgency and institutional IV emergency premedication with radiology, or considers a V/Q scan alternative, rather than delaying emergent PE evaluation for a 13-hour oral steroid regimen.
5. **Privacy-by-default model agnosticism:** Hilum runs across `openai`, `anthropic`, `gemini`, `ollama`, `vllm`, and `mlx` in `DEMO_MODE=live|local|replay`, with `AGENT_RUNTIME=replay` overriding `DEMO_MODE` to display `REPLAY` (`<15 s` rehearsal swap target). `.env.example`, `hilum/llm/egress.py`, and `scripts/gen_env.py` (`make env`) default `OPENPACS_PHI_EGRESS_ALLOW` to on-premises `ollama,vllm,mlx` with local-host URL validation. Cloud providers fail closed unless opted in (for example `OPENPACS_PHI_EGRESS_ALLOW=openai,anthropic` for synthetic runs).

### Repository Layout

| Directory | Responsibility |
| :--- | :--- |
| `hilum/protocol/v1/` | Frozen `contract_version: "1.1.0"` JSON Schemas, canonical `roles.json`, pinned `rxnorm-anticoagulants.json`, signed test vectors |
| `hilum/relay/` | Zero-LLM relay (`:8100`): JCS + Ed25519 verification, `policy.py` authz matrix, category timers, append-only SHA-256 audit |
| `hilum/agents/` | Role harnesses (`radiologist`, `provider`, `navigator`, `patient`), `runner.py`, `ClinicalGroundingGate`, zero-LLM `patient/gateway.py` |
| `hilum/llm/` & `hilum/sdk/` | Provider-agnostic LLM adapters, local-only PHI egress policy, replay runtime, Python and TypeScript (`@hilum/sdk`) signing SDKs |
| `openpacs/` | OHIF v3 extension (`openpacs/extension/`), viewer config (`openpacs/viewer/`), Hanging Protocol v2, Viewer Bridge WS (`:8130`), Whisper ASR (`:8150`) |
| `apps/` | Clinical Inbox & `/stage` (`apps/clinician/`, `:3100`), Patient Care Portal (`apps/patient/`, `:3200`), frozen `apps/shared/clinical-strings.ts` |
| `integrations/` | Adapters gateway (`:8170` / `:2575`: SMART PKCE, CDS Hooks 2.0, HL7v2 MLLP, FHIRcast, IHE IID, RSNA MIRA), WintEHR, SIIM clients |
| `config/`, `data/`, `scripts/`, `tests/` | Single-source copy (`config/question-library/core.v1.yaml`), `3` scenarios, `3` guidelines, `3` ordersets, `28` role YAMLs, seeds, replay bundle, scripts, pytest + Playwright |

---

## 4. Seven-Family Healthcare Role Harness Taxonomy

Hilum treats roles as declarative registry data. `hilum/protocol/v1/roles.json` defines `10` canonical wire roles: `/.well-known/agent-card.json` advertises the current `role_registry_hash`, while each thread pins its creation-time hash internally. In `config/roles/arsenal/` (documented in [`docs/roles/README.md`](docs/roles/README.md)), **`7` role families** span **`27` harness specs** (`7` `_family.yaml` parents + `20` sub-harnesses, plus `index.yaml` = `28` YAML files).

On `/stage`, **Harness Wizard** opens the full-viewport **`Hilum | Role-Harness Wizard`** overlay (`Back to Live Stage`). Its numbered **`25`-role directory** covers the **`6` staff families** (`20` sub-harnesses + `scheduler/_family.yaml` + `navigator/_family.yaml` = `22` arsenal specs, excluding the 4 parent-only templates and `patient/_family.yaml`, plus `3` hospital operational templates: Patient Care Advocate, Transporter, Reading Room Coordinator) and **`+ Create Custom Role Harness`**.

The workbench exposes three sections (`01 Model backend`, `02 Capabilities, tools & APIs`, `03 Escalation & handoff`) beside the **`Enforced on the Hilum Wire`** rail, rendering client-side `harness.yaml` previews with 8-hex WebCrypto SHA-256 digests (or a labeled non-cryptographic draft tag when WebCrypto is unavailable). The wizard is a non-persisting preview; hospitals register live roles via the separate relay admin API (`POST /v1/directory/agents`) without changing the `v1.1.0` schema. The full 7-family directory (including Patient / Patient Proxy) runs at `:3100/?view=directory`, and a standalone **Hilum Role Studio** lives at [`docs/pitch/role-wizard/index.html`](docs/pitch/role-wizard/index.html).

| # | Healthcare Role Family | Sub-Harness YAMLs / Scope | Protocol Capabilities and Human Gate Boundaries |
| :-: | :--- | :--- | :--- |
| **1** | **Radiologist (`Hilum Radiologist Agent`)** | 6 sub-harnesses: `Abdominal`, `Chest`, `Neuro`, `MSK`, `IR`, `Breast` *(protocoling built into all 6; wire ID `radiologist-agent`)* | Study protocoling, Hanging Protocol v2, WADO-RS navigation and `CinePlayer` with 1-click Undo, read-only FHIR context (no order writing), DICOMweb/guideline grounding, unsigned preliminary DICOM SR export, non-closing verbal consults (`may_acknowledge: false`) |
| **2** | **MD / DO (Ordering and Covering Physician)** | 5 sub-harnesses: `ED`, `Hospitalist`, `Ortho`, `Oncology`, `PCP` | Accountable critical-result receipt (`may_acknowledge: true`), FHIR chart Q&A + 1-hop radiology A2A (zero DICOMweb access), separate version-bound instruction and EHR order signing |
| **3** | **NP / PA (Specialty Clinician)** | 5 sub-harnesses: `ED`, `Hospitalist`, `Ortho`, `Oncology`, `Primary Care` | Accountable critical-result receipt (`may_acknowledge: true`), specialty follow-up, separate version-bound instruction and order approvals |
| **4** | **Radiology Technologist** | 4 sub-harnesses: `CT`, `US`, `MRI`, `X-Ray/Fluoro` | Modality safety and contrast prep checklist, delegated handoff acceptance, `arrived` -> `exam_started` -> `exam_completed` milestones (`status.scan_complete` only after `exam_completed`; `may_acknowledge: false`) |
| **5** | **Scheduler** | Single-file family (`scheduler/_family.yaml`): diagnostic scheduling | Outpatient and urgent follow-up slot coordination (`appointment_booked`, `no_show`; `may_acknowledge: false`) |
| **6** | **Patient Care Coordinator / Navigator** | Single-file family (`navigator/_family.yaml`) *(plus 3 staff templates in Harness Wizard)* | `:8160` 4th-party harness; extracts clinician-only **Patient Advocate** barriers from non-emergency patient text (may raise `possible_red_flag`, never clear it; `may_acknowledge: false`) |
| **7** | **Patient / Patient Proxy** | Single-file family (`patient/_family.yaml`): patient and authorized proxy *(not in staff Wizard)* | `link+dob` check-in (`discloses_result: false`), `<10 ms` local 911 DOM insertion + separate-tap EMS Dispatcher Summary Card, state-gated plain-English logistics Care Companion |

---

## 5. Quickstart and Hospital Deployment Ladder

**Prerequisites:** Python `3.12+` (`3.10+` minimum for `scripts/preflight_stage.py`), Node.js `22.18+` (for native TypeScript `node --test` execution in `@hilum/sdk` and `module.registerHooks` in clinician tests), `make`, `gitleaks` (CI pins `v8.30.1`), Apple Silicon Homebrew PostgreSQL (`/opt/homebrew/bin/{initdb,pg_ctl}` for DB-backed `hilum/relay/tests/`), and Docker with Compose v2 (required only for containers).

### Option A: Clean-Clone Offline Verification and Zero-Key Replay Stage

A clean clone requires **zero cloud API keys**, **zero external EHR**, and **zero prepared DICOM cache** to verify the `25`-asset replay bundle (`data/replay/manifest.json`: `23` JSON cassettes + `2` WAV voice fixtures) and run the offline gates:

```bash
# 1. Verify committed replay assets and PIN posture immediately (stdlib Python 3.10+, zero installs)
python3 -B scripts/preflight_stage.py --offline-only --expect-mode replay

# 2. Install Python and JS/TS packages (CI-mirrored setup; auto-detected by Makefile)
python3 -m venv .venv
.venv/bin/pip install . av numpy python-multipart
for d in openpacs/extension apps/clinician apps/patient hilum/sdk/ts; do npm --prefix "$d" install --no-package-lock; done

# 3. Run the offline pre-merge gate on Apple Silicon macOS with Homebrew Postgres and gitleaks
PYTHONDONTWRITEBYTECODE=1 make check-gates
```

`hilum/relay/tests/conftest.py` invokes `/opt/homebrew/bin/{initdb,pg_ctl}` and `/private/tmp`, and `tests/pytest/test_wave0b_governance.py` carries two `@pytest.mark.postgres` tests against `:5532` (`.github/workflows/ci.yml` filters `-m "not live and not postgres"` without `--ignore=hilum/relay/tests`, which still collects `52` unmarked Homebrew-Postgres fixture tests; `PYTHONDONTWRITEBYTECODE=1` keeps local `.pyc` caches from tripping `gitleaks dir .`). On Linux, Intel macOS, or hosts without Homebrew PostgreSQL or `gitleaks`, run the portable gate plus the `10` standalone relay crypto and zero-LLM AST tests:

```bash
make ui-lint check-clinical-strings check-anti-stub check-dist test-js && \
  PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q -rs -m "not live and not postgres" --ignore=hilum/relay/tests && \
  PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q hilum/relay/tests/test_crypto_vectors.py hilum/relay/tests/test_no_llm_boundary.py
```

To boot the containerized stack on a clean clone in zero-key replay mode, `make seed` uploads the bundled 30-instance phantom (`data/sample-study`), whose single synthetic `StudyInstanceUID` opens from OHIF's **`Study List`** (`http://localhost:3000`). A clean phantom-only stack passes `make smoke-v2` and `probe_staging_wiring.py --wave 2` and serves `Clinical Inbox`, `Agents`, `Harness Wizard`, the Patient Care Portal home screen, and direct relay and gateway APIs. Because `/stage` waits for OpenPACS to dispatch a matching case `StudyInstanceUID` before enrolling the embedded Case A check-in, four-case `/stage` study dispatch and enrolled check-in require the prepared imaging cache in Option B (external WintEHR is required for prepared-host `make preflight` and EHR order readback, not for relay-backed finding dispatch or check-in):

```bash
make fetch-assets   # Downloads faster-whisper-base.en from Hugging Face once (zero keys; needs internet)
make env            # Generates local secrets + local-only .env defaults (DEMO_MODE=live, chmod 600)
DEMO_MODE=replay AGENT_RUNTIME=replay make up-v2
make seed           # Uploads 30-instance phantom (plus prepared DICOM and WintEHR FHIR when present)
make smoke-v2 && python3 scripts/probe_staging_wiring.py --wave 2
# Open http://localhost:3000 (Study List phantom) or http://localhost:3100/stage (confirm REPLAY badge)
```

> **Note on `.env` and `make seed`:** `make env` writes `DEMO_MODE=live`, so prefix `DEMO_MODE=replay AGENT_RUNTIME=replay` when restarting in replay mode (or set both in `.env`). When WintEHR HAPI (`:8888`) is reachable, `make seed` resets Cases A-D by deleting any non-seed `ServiceRequest` resources for those four synthetic patients; run `python3 scripts/seed_sample.py --orthanc-only` for imaging-only seeding.

### Option B: Prepared Demo Host (`13` Long-Running Services + `hilum-db-init`)

Running the full 4-case stage with fail-closed `make preflight` and `make test-golden-path` requires Option A Step 2 (`.venv` + JS packages), Playwright Chromium, and three prepared-host dependencies (the prepared research imaging cache and external WintEHR instance are not distributed inside this repository):

1. **`OPENPACS_PREPARED_DICOM_SRC`** pointing to a local directory of the `7` manifest research studies (datasets cited in [`THIRD_PARTY.md`](THIRD_PARTY.md); copied into `.cache/dicom-prepared` by `make fetch-assets`, or pass `--dicom-src`; an existing cache is reused automatically).
2. **External local WintEHR / HAPI FHIR R4** serving Cases A-D on `:8888` (UI `:3400`, API `:8000`).
3. **Offline Whisper weights** cached by `make fetch-assets`, plus a local `ollama`/`vllm`/`mlx` runtime or `OPENAI_API_KEY`/`ANTHROPIC_API_KEY` with `OPENPACS_PHI_EGRESS_ALLOW` opt-in for synthetic live evaluation (omit cloud keys for `DEMO_MODE=replay AGENT_RUNTIME=replay`). While the runtime supports all six backends, the default live Playwright E2E suite (`beat4_agentic_pacs_and_wire.spec.ts`) asserts `openai` (`gpt-6.2-sol`) live provenance.

```bash
# 1. Install Playwright test dependencies and Chromium once (after Option A Step 2)
npm --prefix tests/e2e install --no-package-lock && npx --prefix tests/e2e playwright install chromium

# 2. Cache offline Whisper weights and prepared DICOM studies, then boot the 13-service stack (--wait-timeout 180)
make fetch-assets && make up-v2

# 3. Seed studies/FHIR, run fail-closed preflight, and run golden-path integration + E2E suites
make seed && make preflight && \
  RELAY_URL=http://127.0.0.1:8100 ORTHANC_URL=http://127.0.0.1:8042 ASR_URL=http://127.0.0.1:8150 \
  HILUM_REQUIRE_LIVE=1 make test-golden-path
```

With the prepared cache present, Orthanc holds **`8` DICOM studies with synthetic identifiers (`1,046` instances)**: `7` de-identified public research studies in `data/seed/manifest.json` (`1,016` instances: `6` demo studies across Cases A-D plus reserve DICOM-only abdominal CT **`Case E`**, `SYN-ACC-E001`, `fhir_bundle: null`) plus `1` bundled 30-instance synthetic phantom (`data/sample-study`). The optional negative Case A CTPA (`139` instances in `alternate_studies`) loads only via `python3 scripts/seed_sample.py --include-negative`.

`make preflight` passes `--expect-mode "${DEMO_MODE:-live}"` to `scripts/preflight_stage.py` (`live` or `replay`; runtime also supports `local`), checking service health, `/v1/audit/verify`, all `7` manifest study UIDs in Orthanc, and WintEHR HAPI landmarks (`DEMO_MODE=replay make preflight` checks prepared-host replay). A fresh `.env` created by `make env` copies Compose hostnames (`http://relay:8100`, `http://orthanc:8042`, `http://asr:8150`) from `.env.example` while preserving existing non-blank values; host-run pytest therefore uses the inline loopback prefix above (never `export`, so `make up-v2` retains container DNS) alongside `HILUM_REQUIRE_LIVE=1` so unreachable services fail rather than skip.

### Progressive Hospital Deployment Ladder (`Level 0` to `Level 3`)

| Level | Hospital IT Footprint | Standards and Interfaces | Default PHI Egress Policy (`.env.example` / `egress.py`) |
| :--- | :--- | :--- | :--- |
| **Level 0** | **Zero EHR interface work** (runs beside any PACS/EHR for evaluation) | Standalone accession URL (`:3100/?accession=...`) + scannable patient QR code | Local-only (`ollama,vllm,mlx` unless opted in) |
| **Level 1** | **Standard HL7v2 feed** | MLLP TCP `:2575` (`ADT^A04` arrival, `ORM^O01`/`OMI^O23` orders, `ORU^R01` reports) | Local-only (`ollama,vllm,mlx`) |
| **Level 2** | **Embedded EHR launch and advisory cards** | SMART on FHIR OAuth2/PKCE (`S256`) + cached CDS Hooks 2.0 (`hilum-patient-view`, `hilum-order-sign`; `0` sync LLM calls, direct hook responses measured `10.2 ms` / `6.0 ms`, `<2 s` budget; upstream EHR hook triggers unverified) + HMAC FHIR Subscriptions | Local-only unless `OPENPACS_PHI_EGRESS_ALLOW` opts in |
| **Level 3** | **Real-time context sync and structured reporting** | FHIRcast (`409` `versionId` guard), IHE IID (`RAD-106`), unsigned preliminary DICOM SR (`PARTIAL` / `UNVERIFIED` / `PRELIMINARY`; accepted numeric measurements decodable) | Local-only unless `OPENPACS_PHI_EGRESS_ALLOW` opts in |

### Live Cockpit URLs and Service Ports

| Port | Service | Purpose |
| :--- | :--- | :--- |
| **`http://localhost:3000`** | **OpenPACS Viewer** | OHIF v3 (`ohif/app:v3.12.17`, MIT) + **Hilum Radiologist Agent** dark-slate reading extension (`Study List` at root; study routes open full-width viewport, on-demand launcher, WADO-RS navigation, `CinePlayer` 20-entry Undo) + Orthanc `26.11.0` read-only DICOMweb proxy (`access_log off;` on `/asr/`) |
| **`http://localhost:3100`** | **Clinical Inbox and `/stage`** | Daylight clinician shell (`Clinical Inbox` with `Hilum Chat`, `/stage` `Coordination feed` / `AgentWire`, `Lookup` accession URL, `Navigator`, `Agents` 7-family directory, `Harness Wizard`) |
| **`http://localhost:3200`** | **Patient Care Portal** | Mobile check-in (`/l/<token>`, Case A DOB `1958-03-14`, `access_log off;` at server scope), `<10 ms` local 911 DOM rail, separate-tap EMS Dispatcher Summary Card, above-the-fold Care Companion |
| `127.0.0.1:8100` | **Hilum Relay** | Signed envelope store, authz matrix, category timers, `/v1/jwks`, `/v1/audit/verify` (AST-enforced zero LLM imports) |
| `127.0.0.1:8110` | **Hilum Radiologist Agent** | Wire ID `radiologist-agent`; DICOMweb, WADO-RS navigation, read-only FHIR context (no order writing), Hanging Protocol v2, 3 guidelines, unsigned preliminary DICOM SR |
| `127.0.0.1:8120` | **Provider Agent** | FHIR R4 chart tools (zero DICOMweb access), pinned anticoagulant value set `0.2.0` check, 1-hop peer A2A, versioned order drafts |
| `127.0.0.1:8130` | **Viewer Bridge WS** | *(Wave 2 profile)* Schema-validated `openpacs.viewer/1` WebSocket command bridge |
| `127.0.0.1:8140` | **Patient Service** | `patient/app.py` hosting AST-enforced zero-LLM `gateway.py` check-in/911 spine ahead of fenced Wave 2 `companion.py` |
| `127.0.0.1:8150` | **Whisper ASR Sidecar** | Offline `faster-whisper-base.en` int8 in-RAM radiology dictation (`0` request-audio disk writes) |
| `127.0.0.1:8160` | **Navigator and Tech Agent** | *(Wave 2 profile)* Dual Care Navigator and Technologist personas: slot/prior-auth prep, ED bay checks, Patient Advocate barriers, exam milestones |
| `127.0.0.1:8170` / `2575` | **Adapters Gateway** | *(Wave 2 profile)* SMART PKCE, cached CDS Hooks 2.0, HL7v2 MLLP, FHIRcast, IHE IID, RSNA MIRA |
| `127.0.0.1:8042` / `4242` | **Orthanc Server** | Unmodified `orthancteam/orthanc:26.11.0` DICOMweb / HTTP API (`:8042`) and DIMSE (`:4242`) |
| `127.0.0.1:5532` | **PostgreSQL 16** | Orthanc index (`orthanc`) and Hilum relay operational store plus append-only audit tables (`hilum`: `relay_audit`, `agent_traces`) |

---

## 6. Verification, Governance, and Licensing

```bash
python3 -B scripts/preflight_stage.py --offline-only --expect-mode replay  # Clean-clone replay hash & posture verifier
PYTHONDONTWRITEBYTECODE=1 make check-gates           # Full offline pre-merge gate (ui-lint, clinical strings, anti-stub, dist, JS/TS, unit pytest, gitleaks)
make test-unit                                       # Offline Python suite (pytest -m "not live")
make test-js                                         # JS/TS typecheck, builds, and Node unit tests
npm --prefix apps/patient run test:handset           # Standalone Patient browser handset tests (5 tests; requires Playwright Chromium)
make preflight                                       # Prepared-host stage gate (replay hashes, mode/chaos, 7 manifest UIDs, WintEHR HAPI, /v1/audit/verify)
RELAY_URL=http://127.0.0.1:8100 ORTHANC_URL=http://127.0.0.1:8042 ASR_URL=http://127.0.0.1:8150 HILUM_REQUIRE_LIVE=1 .venv/bin/python -m pytest -q -rs tests/pytest
npm --prefix tests/e2e test                          # Default Playwright E2E golden paths (runs against active Replay or Live AI stack)
```

`make check-gates` runs offline checks only and does not start containers or run `make preflight` or `make test-golden-path`. `make test-unit` (`1,500` cases) and `tests/pytest` (`220` cases) are **not additive**: `180` non-`live` tests (`178` pure offline + `2` `@pytest.mark.postgres`) belong to both sets, while `40` `@pytest.mark.live` integration tests run only in `tests/pytest` against a live stack. Default `npm --prefix tests/e2e test` runs `26` default Playwright tests across `11` spec files against the active stack mode (run separately in Offline Replay and Live AI modes); `tests/e2e/stage_panic_drills.spec.ts` holds `4` additional standalone chaos and interrupt drills (`A1`-`A3`, `B1`) outside the default `playwright.config.ts` project matrix.

| Suite or Artifact | Coverage and Verification Command |
| :--- | :--- |
| Offline Python unit suite (`make test-unit`) | `1,500` cases (`1,360` non-relay non-postgres + `2` `@pytest.mark.postgres` in `tests/pytest` + `138` in `hilum/relay/tests`; portable non-DB command runs `1,360` + `10` standalone crypto/AST relay tests) |
| Golden-path integration pytest (`tests/pytest`) | `220` cases (`178` pure offline + `2` `@pytest.mark.postgres` + `40` `@pytest.mark.live`; run with inline loopback overrides and `HILUM_REQUIRE_LIVE=1`) |
| JS/TS Node unit suites (`make test-js`) | `215` tests (`77` OpenPACS OHIF extension, `86` Clinician app, `39` Patient app, `13` `@hilum/sdk`) |
| Patient handset browser tests | `5` tests via `npm --prefix apps/patient run test:handset` (requires Playwright Chromium) |
| Playwright E2E (`tests/e2e`) | `26` default Playwright tests across `11` spec files via `npm --prefix tests/e2e test` (run per stack mode: Offline Replay or Live AI); plus `4` standalone panic drills in `tests/e2e/stage_panic_drills.spec.ts` |
| Static and security gates | `make ui-lint` (`0` violations), `make check-clinical-strings` (byte-identical copy), `make check-anti-stub` (`0` violations), `PYTHONDONTWRITEBYTECODE=1 make scan-secrets` (`0` `gitleaks` leaks) |
| Role-Harness catalog | `10` wire roles (`roles.json`), `7` families / `27` specs / `28` YAMLs (`config/roles/arsenal/`), `25` staff templates across `6` families in `/stage` Harness Wizard |
| Replay bundle (`data/replay/manifest.json`) | `25` SHA-256 verified assets (`23` JSON cassettes + `2` WAV voice fixtures), `0` cassette pixel/`data_b64` leaks |
| Local Orthanc seed | `8` DICOM studies with synthetic identifiers (`1,046` instances: `7` de-identified public research studies + `1` 30-instance synthetic phantom) |

- **Zero Real PHI and Ethical Sandbox Use:** All clinical charts use 100% synthetic records and identifiers (`SYN-MRN-000001` through `SYN-MRN-000004`, plus DICOM-only `SYN-MRN-000005` for reserve `Case E`), paired with audited public, de-identified research imaging: **CC BY 4.0** (`FUMPE` via Figshare, `ThrombUS+` via Zenodo, `Adrenal-ACC-Ki67-Seg` via TCIA) and **CC BY 3.0** (`TCGA-LIHC` via TCIA; Clark et al., 2013). Shared SIIM hackathon endpoints are rate-limited client-side (process-local `<=10 req/s`) and are never scanned or load-tested. See [`SECURITY.md`](SECURITY.md) for local binding and vulnerability reporting rules.
- **License and Third-Party Notices:** All OpenPACS + Hilum code in this repository is licensed under the **[Apache License 2.0](LICENSE)**. Orthanc runs as an unmodified official container image (`orthancteam/orthanc:26.11.0`, GPLv3 core + AGPLv3 official plugins) inside its own process and network boundary; OHIF v3 (`ohif/app:v3.12.17`) and `faster-whisper` run under MIT; WintEHR runs under Apache-2.0. Complete dataset citations and license attributions live in **[`THIRD_PARTY.md`](THIRD_PARTY.md)**.
