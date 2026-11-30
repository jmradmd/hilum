# RSNA Hub Submission: OpenPACS + Hilum

Copy-paste source for the hackathon.rsna.org project portal.

**How to use:** copy only the text inside each fenced block. Budgets are team targets sized for typical portal fields; the measured count sits next to each budget. If the portal enforces a smaller limit, use the shorter variant where one is given.

**Source of truth:** `main @ 652358d`, https://github.com/jmradmd/hilum. No figure below is estimated.

---

## 1. Project Title & Team

Budget: title 80 characters or fewer (measured: 71 characters).

```text
OpenPACS + Hilum: An Open Protocol for Role-Specific Clinical AI Agents
```

```text
Team: wcm --yolo
Presenter: Jake Mandel, MD
Venue: RSNA Chicago, Theater 1 (Microsoft Teams screen share)
```

---

## 2. One-Line Tagline

Budget: 140 characters or fewer (measured: 139 characters).

```text
DICOM for images. FHIR for records. Hilum for clinical AI agents: an open protocol that closes the critical-results loop, even with AI off.
```

---

## 3. Short Summary / Elevator Pitch

### 3a. Short Summary

Budget: 60 words or fewer (measured: 56 words).

```text
Hilum is an open-source protocol for role-specific clinical AI assistants that sign, verify and audit every message. OpenPACS proves it end to end: a radiologist's critical finding reaches the accountable clinician and a synthetic patient's phone, escalates on a patient red flag, and closes with a named human acknowledgment, even with every AI model switched off.
```

### 3b. Elevator Pitch

Budget: 150 words or fewer (measured: 134 words).

```text
DICOM made medical imaging scanner-agnostic. FHIR made medical records EMR-agnostic. Hilum makes clinical AI app-agnostic, LLM-agnostic, and institution-agnostic — an open-source, infinite-role protocol for generating role-specific agentic personal assistants for healthcare, and OpenPACS is the live end-to-end proof running across Orthanc/OHIF, WintEHR, SIIM, and a real patient phone.

In our demo, a synthetic patient five days after knee replacement has an outpatient DVT. The radiologist's agent and the ordering provider's agent exchange signed, evidence-checked answers. With AI switched off, the patient reports chest pain, her phone shows "Call 911 now" instantly, and a named MD acknowledges the escalated Category 1 finding. The Joint Commission documentation sentence writes itself from the verified acknowledgment. Nobody typed it, and no AI wrote it.

Apps host the agents, the hospital owns the rules, and the Hilum wire enforces them.
```

---

## 4. Clinical Problem

Budget: 250 words or fewer (measured: 212 words).

```markdown
Critical and actionable imaging findings fail most often after the report is signed. In Mashar et al. (J Am Coll Radiol. 2025;22(8):912-916), missing closed-loop communication accounted for 69 of 302 errors (22.8%) across 285 radiology safety incidents. The ACR Actionable Findings work (Larson et al., J Am Coll Radiol, 2014) and Joint Commission NPSG.02.03.01 both require timely, documented communication of critical results.

Today the loop runs on phone calls, hold queues and free-text notes. It breaks when the result reaches the wrong person, when nobody acknowledges it, when the acknowledgment is never documented, or when the patient, already home, is never reached. AI assistants add a new risk: confident, uncited answers.

We map the loop to four failure points. This is our design framing; we cite only the paper's aggregate figure and claim no per-bucket counts.

| Failure point | Hilum control |
| :--- | :--- |
| Wrong or unreachable recipient | Role directory routes to the named ordering or covering provider; Category timers escalate on silence |
| Acknowledgment never captured | Only a named MD, DO, PA or NP can close; a new Category 1 needs its own acknowledgment |
| Acknowledgment never documented | Frozen Joint Commission sentence generated from the verified acknowledgment record |
| Patient never reached | Patient link and QR, symptom check, deterministic "Call 911 now", clinician-approved nearest-ER instruction |
```

---

## 5. Solution: DICOM -> FHIR -> Hilum + OpenPACS + 7-Family Role Hierarchy

Budget: 300 words or fewer (measured: 243 words).

```markdown
DICOM standardized the image. FHIR standardized the record. Hilum standardizes the clinical AI agent: a signed, role-aware message protocol (contract version 1.1.0, closed JSON schemas) that any app, any model and any institution can speak.

OpenPACS is the live proof. A radiologist sends a Category 2 finding from inside OHIF. The ordering provider's agent, holding FHIR tools only, answers medication questions directly from the chart. For imaging questions it makes one signed peer hop to the radiologist's agent, which alone holds DICOMweb and viewer tools. Models only draft. A deterministic grounding gate re-fetches every cited record before anything is signed.

On the patient's phone, a symptom check and a 34-term free-text screen run before any model. Chest pain shows "Call 911 now" on the device, a non-diagnostic dispatcher card, and pauses the assistant. The finding escalates to Category 1 atomically. A named MD acknowledges; separate human approvals then release a nearest-ER instruction and sign a CTA PE draft that carries the patient's contrast allergy, read back live from WintEHR.

Hilum is not a DVT tool. It is a role protocol with seven families:

| Family | Harnesses |
| :--- | :--- |
| Radiologist | Abdominal, Chest, Neuro, MSK, IR, Breast (protocoling built into every radiologist harness) |
| MD / DO | ED, Hospitalist, Ortho, Oncology, PCP |
| NP / PA | By specialty |
| Radiology Technologist | CT, US, MRI, X-Ray/Fluoro |
| Scheduler | Scheduling |
| Patient Care Coordinator / Navigator | Care coordination and navigation |
| Patient / Patient Proxy | Patient, proxy |

Roles are registry data (roles.json); new agents plug in through one AgentRuntime method.
```

---

## 6. Technical Architecture & Interoperability

Budget: 400 words or fewer (measured: 323 words).

```markdown
Services (OpenPACS and Hilum host ports bind to 127.0.0.1 by default, except the patient app):

| Port | Service | Notes |
| :--- | :--- | :--- |
| 3000 | OpenPACS viewer | OHIF v3 (ohif/app:v3.12.17, MIT) + OpenPACS sidebar extension; Orthanc 26.11.0 unmodified (GPLv3); Postgres 16 |
| 3100 | Clinician app | Daylight PWA; Level 0 accession lookup and QR |
| 3200 | Patient app | Mobile check-in; DOB verification; offline outbox |
| 8100 | Hilum relay | Signed thread store, policy, append-only audit; zero LLM imports |
| 8110 | Radiologist agent | DICOMweb, 3 trimmed guidelines, viewer tools only |
| 8120 | Ordering provider agent | FHIR/EHR tools only |
| 8140 | Patient gateway | Deterministic red-flag screen; zero LLM imports |
| 8150 | ASR sidecar | Offline faster-whisper-base.en int8 dictation (RAM-only, WAV/WebM/MP4) |
| 8160 | Care navigator agent | Fourth party (Wave 2 profile), cannot acknowledge |
| 8170 / 2575 | Adapters gateway | HL7v2 MLLP and EHR adapters (Wave 2 profile) |
| 3400 / 8888 | WintEHR / HAPI FHIR | Live EHR readback |

Agent runtime: a lean ~220-LOC native Python 3.12 async ReAct tool-calling loop (ToolRegistry + AgentRunner; max_turns=3, max_peer_hops=1, 8 s per call, 14 s end to end) behind a 1-method AgentRuntime plug-in seam — zero heavy orchestration framework overhead. Six model adapters: OpenAI, Anthropic, Gemini, Ollama, vLLM, MLX. Modes: DEMO_MODE=live, local or replay (primary offline fallback, switchable in under 15 s).

Deployment levels:

- Level 0: standalone accession URL (:3100/?accession=...) plus QR code. No interface work.
- Level 1: HL7v2 over MLLP (:2575): ADT^A04, ORM^O01 / OMI^O23, ORU^R01.
- Level 2: SMART on FHIR (OAuth2 + PKCE), cached CDS Hooks 2.0 under 2 s (hilum-patient-view and hilum-order-sign; no synchronous LLM call), FHIR Subscriptions.
- Level 3: FHIRcast and IHE IID (RAD-106).

Data sources: Orthanc DICOMweb, WintEHR HAPI FHIR R4, and the live SIIM hackathon FHIR R4/R5 and DICOMweb endpoints, rate-limited to 10 requests per second or less with zero scanning. Also integrated: RSNA MIRA.

Wire: Ed25519-signed JSON envelopes over RFC 8785 JCS canonicalization; distinct signing keys per agent published at /v1/jwks; agent directory at /v1/directory/agents; agent card at /.well-known/agent-card.json; audit chain verification at GET /v1/audit/verify. Python and TypeScript SDKs ship in hilum/sdk.
```

---

## 7. Clinical Safety Invariants & Regulatory Posture

Budget: 350 words or fewer (measured: 337 words).

```markdown
Regulatory status: Not FDA-cleared — research and evaluation use. Every surface carries this notice. All demo data is synthetic.

Safety invariants enforced in code and tests:

1. Models never sign. AgentRuntime.run_turn() returns an unsigned draft. Only the deterministic ClinicalGroundingGate holds the clinical signing handle. It re-fetches every cited FHIR and DICOM reference, rejects entered-in-error records, applies a fail-closed RxNorm anticoagulant value set (version 0.2.0), records UNLOCKED, then signs. Unverifiable evidence means refusal.
2. Trace binding. Agent messages carry idempotency_key tr:<sha256(JCS(trace_hashes))[:32]>:<trigger_id[:16]>, cross-checked against an append-only SHA-256 audit chain. Database triggers block UPDATE, DELETE and TRUNCATE on the audit table.
3. Zero-LLM safety rails. The relay and the patient gateway import no LLM or outbound HTTP client, enforced by AST tests. Patient free text passes a 34-term normalized red-flag screen, without negation suppression, before any model call. A red flag opens the companion circuit breaker immediately.
4. Deterministic emergency path. "Call 911 now" renders on the phone with no model and no server round trip. The dispatcher card discloses verified facts only and never an unreleased result (discloses_result: false). On stage, DEMO_SAFE_DIAL=1 intercepts dialing and fails closed outside APP_PROFILE=demo.
5. Atomic escalation. Category 2 to Category 1 escalation and Category 2 timer cancellation commit in one Postgres transaction. A prior Category 2 acknowledgment cannot clear a new Category 1.
6. Accountable closure. Only a named MD, DO, PA or NP can acknowledge. A radiologist's phone readback is recorded as a non-closing "result_communicated" status. Care navigators cannot acknowledge.
7. Separate human approvals. Order signature and patient-instruction approval are distinct human actions, each bound to the exact versioned subject.
8. Privacy by default. PHI egress allows only on-premises Ollama, vLLM and MLX unless a hospital opts a cloud provider in. Patient-side agents are denied by default; consent revocation is immediate.

Cures Act scope: discloses_result: false scopes our emergency check-in/911 triage PWA and EMS card so triage never blurts out an uncontextualized diagnosis; formal patient portal/MyChart result release follows hospital EHR policy and applicable law.
```

---

## 8. Zero-Real-PHI & Open-Data Attestation

Budget: 200 words or fewer (measured: 128 words).

```markdown
- No real patient data. All charts are synthetic (for example, Maribel SYNTHETIC-CASEA, MRN SYN-MRN-000001). Every clinician and patient surface shows a SYNTHETIC DATA badge.
- Imaging is synthetic or public de-identified datasets only (ThrombUS+, FUMPE, Adrenal-ACC-Ki67-Seg, TCGA-LIHC via TCIA). Orthanc holds 1,046 DICOM instances across 8 studies. All 1,155 prepared instances were audited for burned-in pixel PHI, with 0 found.
- SIIM compliance: the SIIM hackathon FHIR and DICOMweb endpoints are accessed at 10 requests per second or less. We never scan, crawl, fuzz or load-test SIIM.
- Secrets: generated .env files and signing keys stay local and git-ignored. gitleaks reports 0 findings.
- No PHI leaves the host by default: model egress is limited to on-premises Ollama, vLLM and MLX unless explicitly opted in. The public demo uses synthetic data only.
```

---

## 9. Verification & Reproducibility

Budget: 300 words or fewer (measured: 175 words).

````markdown
Three-command quickstart (local Docker Compose v2 host):

```bash
make fetch-assets        # cache audited prepared DICOM + offline Whisper model (source: OPENPACS_PREPARED_DICOM_SRC)
make up-v2               # generate local .env secrets and start the stack
make test-golden-path    # live cross-service pytest + Playwright 5-beat E2E
```

Baseline only (v0.1.0 PACS): make up, make seed, make smoke.

Model modes: DEMO_MODE=live (configured provider), replay (primary offline fallback, zero inference), or local (optional on-premises Ollama/vLLM/MLX); switchable in under 15 s. LLM_CHAOS_OFFLINE=1 turns every model call off to prove the deterministic safety path.

Milestone 1 verification (main @ 652358d):

| Check | Result |
| :--- | :--- |
| Containers healthy | 10/10 |
| Orthanc DICOM | 1,046 instances / 8 studies |
| Pixel-PHI audit | 1,155 prepared instances, 0 burned-in PHI |
| Live WintEHR HAPI resources | 42 |
| Playwright 5-beat E2E | 10/10 PASS (20.5 s) |
| Live cross-service pytest | 21/21 PASS |
| Real-Postgres unit / Spec-TDD pytest | 625/625 PASS |
| Node TypeScript SDK | 13/13 PASS |
| Anti-stub AST violations | 0 |
| scripts/ui-lint.mjs | 0 violations |
| gitleaks | 0 findings |
| Source size | ~29.9k source lines (100% live-wired) |

Other checks: make test-unit, make ui-lint, make scan-secrets, and python config/generate_clinical_strings.py --check (frozen clinical copy must regenerate byte-identical).
````

---

## 10. Repository, License & RSNA Chicago Build Diff

Budget: 120 words or fewer (measured: 60 words).

```markdown
Repository: https://github.com/jmradmd/hilum
RSNA Chicago build diff: https://github.com/jmradmd/hilum/compare/v0.1.0...v0.2.0
Baseline: v0.1.0 (commit 0d2ee56), a minimal Postgres 16 + Orthanc + OHIF v3 PACS with a synthetic phantom.
License: Apache-2.0 for all OpenPACS and Hilum source. Orthanc runs as the unmodified official container (GPLv3) in its own container boundary. OHIF v3 runs from the official prebuilt image (MIT).
Regulatory: Not FDA-cleared — research and evaluation use.
```

---

## Pre-submit checklist

- [ ] `v0.2.0` is tagged and pushed, and the compare link resolves (this worktree has only `v0.1.0` at `0d2ee56`).
- [ ] Every Wave 2 item named above (navigator `:8160`, adapters `:8170`/`:2575`, CDS Hooks, SMART, SIIM, MIRA, FHIRcast, IID) is exercised on staging before submission; remove any that is not. (Whisper ASR `:8150` is already live and verified on Milestone 1 `main`.)
- [ ] Milestone 1 numbers re-confirmed against the integration owner's latest staging receipts.
- [ ] No field pasted with a placeholder or an unmeasured number.
