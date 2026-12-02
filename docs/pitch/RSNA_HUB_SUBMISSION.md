# RSNA Hub Submission: OpenPACS + Hilum

Copy-paste source for the hackathon.rsna.org project portal.

**How to use:** copy only the text inside each fenced block. Budgets are team targets sized for typical portal fields, and each budget lists its measured count. If the portal enforces a smaller limit, use the shorter variant where one is given.

**Source of truth:** the verified `v0.3.0` release (`main` / `staging`) built on top of the `v0.1.0` starter and `v0.2.0` Chicago baseline, https://github.com/jmradmd/hilum. No figure below is estimated; Section 9 reports both the `v0.2.0` tagged baseline and the verified `v0.3.0` additions.

---

## 1. Project Title & Team

Budget: title 80 characters or fewer (measured: 71 characters).

```text
OpenPACS + Hilum: An Open Protocol for Role-Specific Clinical AI Agents
```

```text
Team: wcm --yolo
Clinical Authors: Jacob Mandel, MD; Elizabeth M. Hecht, MD; Jacob Kazam, MD; Norio Nakata, MD, PhD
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

Budget: 60 words or fewer (measured: 58 words).

```text
Hilum is an open-source interoperability protocol for closed-loop clinical communication and coordination via human-led, role-specific AI agents. Every message is signed, verified, and audited. OpenPACS runs the full loop live: a radiologist's critical finding reaches the accountable clinician and a synthetic patient's phone, escalates on a red flag, and closes on named human acknowledgment, even with AI offline.
```

### 3b. Elevator Pitch

Budget: 150 words or fewer (measured: 145 words).

```text
DICOM made medical imaging scanner-agnostic. FHIR made medical records EMR-agnostic. Hilum makes clinical AI app-agnostic, LLM-agnostic, and institution-agnostic: an open-source interoperability protocol for closed-loop clinical communication and coordination via human-led, role-specific AI agents. OpenPACS is the working proof across Orthanc/OHIF, WintEHR, SIIM, and a real phone.

In our demo, a synthetic patient five days after knee replacement has an outpatient DVT. The radiologist's agent and the ordering provider's agent exchange signed, evidence-checked answers in both directions. The patient reports chest pain, her phone shows "Call 911 now" instantly, and a named MD acknowledges the escalated Category 1 finding. Even with AI offline, that safety path still closes. From the verified acknowledgment, Hilum drafts the critical-result communication line and inserts it only after a two-click confirmation (Document in Report, then Insert).

Apps host the agents, the hospital owns the rules, and the Hilum wire enforces them.
```

---

## 4. Clinical Problem

Budget: 250 words or fewer (measured: 229 words).

```markdown
An accurate read does not guarantee follow-through. Critical and actionable findings still break down after the report is signed. In Mashar et al. (J Am Coll Radiol. 2025;22(8):912-916; DOI: 10.1016/j.jacr.2025.04.030), lack of closed-loop communication accounted for 69 of 302 communication errors (22.8%) across 285 radiology safety incidents. The ACR Actionable Findings framework (Larson et al., J Am Coll Radiol. 2014;11(6):552-558) defines urgency-tiered communication categories, and Joint Commission NPG.01.02.01 (formerly NPSG.02.03.01) requires timely reporting of critical results.

Today the loop runs on phone calls, hold queues, and free-text notes. It breaks when the result reaches the wrong person, when nobody acknowledges it, when the acknowledgment is never documented, or when the patient, already home, is never reached. AI assistants add a new risk: confident, uncited answers.

Across four clinical communication archetypes framed with Elizabeth M. Hecht, MD (Weill Cornell Medicine), we cite only Mashar et al.'s aggregate 22.8% figure and claim no per-bucket counts.

| Failure point | Hilum control |
| :--- | :--- |
| Wrong or unreachable recipient | Role directory routes to the named ordering or covering provider; Category timers escalate on silence |
| Acknowledgment never captured | Only a named MD, DO, PA, or NP can close; a new Category 1 needs its own acknowledgment |
| Acknowledgment never documented | Critical-result communication line built from the verified acknowledgment, inserted after a 2-click confirmation |
| Patient never reached | Patient link and QR, symptom check, deterministic "Call 911 now", clinician-approved nearest-ER instruction |
```

---

## 5. Solution: DICOM -> FHIR -> Hilum + OpenPACS + 7-Family Role Hierarchy

Budget: 300 words or fewer (measured: 294 words).

```markdown
DICOM standardized the image. FHIR standardized the record. Hilum standardizes the clinical AI agent: a signed, role-aware message protocol (contract 1.1.0, closed JSON schemas) that any app, any model, and any institution can speak.

OpenPACS runs four synthetic cases (A to D) on `/stage` with AgentWire and above-the-fold chat across all three screens. Role agents coordinate in the background across Radiologist (`Hilum Radiologist Agent`), Technologist (ED bay check), Ordering Clinician (chart Q&A and adrenal MRI protocoling), and Scheduler/Navigator (open-bore slot, prior-auth prep, and illustrative institutional policy presets). The viewer adds multimodal WADO-RS navigation with 1-click Cine Undo and clean Case D 3A/3B switching between oncology continuity and a draft hold. Models only draft; reference agents re-fetch every cited record through a deterministic gate before signing, and the relay verifies signatures on admission.

On the patient's phone, a symptom check and a 34-term free-text screen run before any model. Tapping chest pain shows "Call 911 now" in under 10 ms with a non-diagnostic dispatcher card, and the companion circuit breaker opens. Typed red flags ask the patient to confirm first. Escalation to Category 1 commits atomically. A named MD acknowledges; separate human approvals release a nearest-ER instruction and sign a CTA PE draft carrying her contrast allergy, read back live from WintEHR.

Beyond DVT, Hilum ships 20 subspecialty harnesses across 7 role families (28 registry YAML files): Radiologist (Abdominal, Chest, Neuro, MSK, IR, Breast, protocoling built in); MD/DO and NP/PA (ED, Hospitalist, Ortho, Oncology, PCP); Radiology Technologist (CT, US, MRI, X-Ray/Fluoro); Scheduler; Care Coordinator/Navigator; Patient/Proxy. Roles are registry data.

Built for community, rural, and low-resource global health systems (LMICs): Hilum is Apache-2.0 and vendor-neutral on free Orthanc/OHIF and FHIR/HL7v2, runs small local models, keeps its deterministic safety path working offline, and needs no patient app.
```

---

## 6. Technical Architecture & Interoperability

Budget: 400 words or fewer (measured: 381 words).

```markdown
Services (OpenPACS and Hilum host ports bind to 127.0.0.1 by default):

| Port | Service | Notes |
| :--- | :--- | :--- |
| 3000 | OpenPACS viewer | OHIF v3 (ohif/app:v3.12.17, MIT) + OpenPACS extension (WADO-RS navigation, Cine Undo); Orthanc 26.11.0 unmodified (GPLv3); Postgres 16 |
| 3100 | Clinician Inbox & `/stage` | Daylight PWA; `/stage` AgentWire, Inbox, Level 0 lookup, Navigator, 25-role Role-Harness Wizard (`harness.yaml` + SHA-256), and Agent Directory |
| 3200 | Patient Care Portal | Mobile check-in; DOB verification; offline outbox |
| 8100 | Hilum relay | Signed thread store, policy, append-only audit; zero LLM imports |
| 8110 | Radiologist agent | Hilum Radiologist Agent (radiologist-agent): DICOMweb, 3 guidelines, viewer tools, unsigned preliminary DICOM SR, signed A2A chart Q&A |
| 8120 | Ordering provider agent | FHIR/EHR tools only; signed chart Q&A, selective order staging and follow-up |
| 8130 | Viewer bridge WS | Schema-validated openpacs.viewer/1 WebSocket bridge (Wave 2 profile) |
| 8140 | Patient gateway | Deterministic red-flag screen; zero LLM imports (fenced Wave 2 companion) |
| 8150 | ASR sidecar | Offline faster-whisper-base.en int8 dictation (RAM-only, WAV/WebM/MP4/OGG) |
| 8160 | Navigator & Tech agent | Dual Care Navigator and Technologist personas: slot/prior-auth prep, ED bay checks, milestones; cannot acknowledge |
| 8170 / 2575 | Adapters gateway | SMART PKCE, CDS Hooks, HL7v2 MLLP, FHIRcast, IID, MIRA (Wave 2 profile) |
| 3400 / 8888 | WintEHR / HAPI FHIR | Live EHR readback |

Agent runtime: a 341-LOC native Python 3.12 async ReAct tool-calling loop (ToolRegistry + AgentRunner; max_turns=3, max_peer_hops=1, 8 s per call, 14 s end to end; 25 s for PACS navigation) behind a 1-method AgentRuntime seam, with no framework wrapper. Six model adapters: OpenAI, Anthropic, Gemini, Ollama, vLLM, MLX. Modes: DEMO_MODE=live, local, or replay (or AGENT_RUNTIME=replay override, switchable in under 15 s).

Deployment levels:

- Level 0: standalone accession URL (:3100/?accession=...) plus QR code. No interface work.
- Level 1: HL7v2 over MLLP (:2575): ADT^A04, ORM^O01 / OMI^O23, ORU^R01.
- Level 2: SMART on FHIR (OAuth2 + PKCE), cached CDS Hooks 2.0 under 2 s (hilum-patient-view and hilum-order-sign; no synchronous LLM call), FHIR Subscriptions.
- Level 3: FHIRcast, IHE IID (RAD-106), and unsigned preliminary DICOM SR (accepted numeric measurements can be decoded).

Data sources: Orthanc DICOMweb, WintEHR HAPI FHIR R4, and the live SIIM hackathon FHIR R4/R5 and DICOMweb endpoints, rate-limited to 10 requests per second or less with zero scanning. Also integrated: RSNA MIRA.

Wire: Ed25519-signed JSON envelopes over RFC 8785 JCS canonicalization; distinct signing keys per agent published at /v1/jwks; agent directory at /v1/directory/agents; agent card at /.well-known/agent-card.json; audit chain verification at GET /v1/audit/verify. Python and TypeScript SDKs ship in hilum/sdk.
```

---

## 7. Clinical Safety Invariants & Regulatory Posture

Budget: 350 words or fewer (measured: 348 words).

```markdown
Regulatory status: Not FDA-cleared. Research and evaluation use. Standalone views display the full notice; /stage shows a persistent footer and per-pane SYNTHETIC badges. All demo data is synthetic.

Safety invariants enforced in code and tests:

1. Models never sign. AgentRuntime.run_turn() returns an unsigned draft. Only ClinicalGroundingGate in reference agents holds the clinical signing handle: it re-fetches cited FHIR and DICOM references, rejects entered-in-error records, applies a fail-closed RxNorm anticoagulant value set (0.2.0), logs UNLOCKED, then signs. Unverifiable evidence means refusal.
2. Trace binding. Relay admission checks Ed25519 signatures; agent messages carry idempotency_key tr:<sha256(JCS(trace_hashes))[:32]>:<trigger_id[:16]>, which GET /v1/audit/verify checks against the append-only SHA-256 audit chain (flagging missing or mismatched traces). Database triggers block UPDATE, DELETE, and TRUNCATE on audit rows.
3. Zero-LLM safety rails. Relay and patient gateway import no LLM or outbound HTTP client (AST-enforced). Patient free text passes a 34-term normalized red-flag screen, without negation suppression, before any model call; a match opens the companion circuit breaker.
4. Deterministic emergency path. "Call 911 now" renders on the phone with no model or server round trip. The dispatcher card discloses verified facts only, never an unreleased result (discloses_result: false). On stage, DEMO_SAFE_DIAL=1 intercepts dialing and fails closed outside APP_PROFILE=demo.
5. Atomic escalation. Category 2 to Category 1 escalation and Category 2 timer cancellation commit in one Postgres transaction. A prior Category 2 acknowledgment cannot clear a new Category 1.
6. Accountable closure. Policy enforcement limits closure to a named MD, DO, PA, or NP on ordering/covering roles (stricter than roles.json alone). Radiologist readbacks log non-closing "result_communicated". Navigators cannot acknowledge.
7. Separate human approvals. Order signature and patient-instruction approval are distinct human actions bound to the exact versioned subject.
8. Privacy by default. Production PHI egress (.env.example, egress.py) allows only on-premises Ollama, vLLM, and MLX unless an operator opts a cloud provider in. Patient-side agents are denied by default; consent revocation is immediate.

Cures Act scope: discloses_result: false keeps triage and EMS cards from announcing diagnoses. Finalized reports are never indefinitely blocked; for first-time suspected malignancy (3B), agent outreach waits for a brief, policy-bounded clinician-contact window with a tracked callback.
```

---

## 8. Zero-Real-PHI & Open-Data Attestation

Budget: 200 words or fewer (measured: 166 words).

```markdown
- No real patient data. All four enriched charts use synthetic charts and identifiers: Case A Maribel (outpatient DVT to PE), Case B Desmond (critical PE), Case C Corinne (adrenal incidentaloma), Case D Leonard (multiphasic liver MRI). Institution names are fictional; demo addresses and phone numbers are placeholders, not real care destinations. Every surface shows a SYNTHETIC DATA badge.
- Imaging uses synthetic phantoms and public de-identified research imaging only (ThrombUS+, FUMPE, Adrenal-ACC-Ki67-Seg, TCGA-LIHC via TCIA). Orthanc holds 1,046 DICOM instances across 8 studies (7 manifest studies across Cases A-E plus 1 bundled sample study). All 1,155 prepared instances were audited for burned-in pixel PHI, with 0 found.
- SIIM compliance: SIIM hackathon FHIR and DICOMweb endpoints are accessed at 10 requests per second or less, with zero scanning, crawling, fuzzing, or load testing.
- Secrets: generated .env files and signing keys stay local and git-ignored. gitleaks reports 0 findings.
- Privacy default: model egress allows on-premises Ollama, vLLM, and MLX unless explicitly opted in. Stage runs use synthetic data only.
```

---

## 9. Verification & Reproducibility

Budget: 300 words or fewer (measured: 205 words).

````markdown
Clean clone verification (zero API keys, Python 3.12 + Node 22; CI deps `pip install . av numpy python-multipart` and package `npm install`):

```bash
python3 -B scripts/preflight_stage.py --offline-only --expect-mode replay  # 25 SHA-256 replay assets, 0 errors
make check-gates                                                           # unit, JS/TS, UI lint, anti-stub, gitleaks
```

Prepared Demo Host (adds `OPENPACS_PREPARED_DICOM_SRC` with 7 clinical studies, seeded WintEHR HAPI `:8888`, and cached Whisper assets):

```bash
COMPOSE_PROFILES=wave2 make up-v2 && make seed && make preflight && make test-golden-path
```

Model modes: `DEMO_MODE=live`, `replay` (`AGENT_RUNTIME=replay` zero-inference fallback, `<15 s`), or `local` (Ollama/vLLM/MLX). `LLM_CHAOS_OFFLINE=1` disables all model calls to prove the deterministic safety path.

Verification (`v0.2.0` baseline and `v0.3.0` research reference deployment):

| Check | Result |
| :--- | :--- |
| Wave 2 stack | 13 long-running services healthy + `hilum-db-init` |
| Orthanc DICOM | 8 studies (7 manifest + 1 sample study), 1,046 instances; 1,155 prepared pixel-PHI audited (0 PHI) |
| Live WintEHR & SIIM | HAPI R4 readback + SIIM R4/R5/DICOMweb OK |
| Playwright E2E | 14/14 at `v0.2.0`; 26/26 default `tests/e2e` + 4/4 standalone `stage_panic_drills` (Replay & Live AI) |
| Replay bundle | 25 verified assets (23 JSON cassettes + 2 WAV fixtures) |
| Python & JS/TS | 1,500 offline unit pytest, 220 golden-path pytest, 215 JS/TS (77 ext + 86 clin + 39 pat + 13 SDK) |
| Safety & hygiene | 0 anti-stub violations, 0 UI-lint violations, 0 gitleaks leaks, clinical-strings byte-identical |
| Source size | ~39.7k lines at `v0.2.0`; ~53.6k non-test source lines at `v0.3.0` |
````

---

## 10. Repository, License & RSNA Chicago Build Diff

Budget: 120 words or fewer (measured: 60 words).

```markdown
Repository: https://github.com/jmradmd/hilum
RSNA Chicago build diff: https://github.com/jmradmd/hilum/compare/v0.1.0...v0.3.0
Baseline: v0.1.0 (commit 0d2ee56), a minimal Postgres 16 + Orthanc + OHIF v3 PACS with a synthetic phantom.
License: Apache-2.0 for all OpenPACS and Hilum source. Orthanc runs as the unmodified official container (GPLv3) in its own container boundary. OHIF v3 runs from the official prebuilt image (MIT).
Regulatory: Not FDA-cleared. Research and evaluation use.
```

---

## Pre-submit checklist

- [ ] `v0.3.0` is tagged and pushed on `main`, and `https://github.com/jmradmd/hilum/compare/v0.1.0...v0.3.0` resolves cleanly from a signed-out browser.
- [ ] Every Wave 2 capability named above (Whisper ASR `:8150`, bridge `:8130`, navigator & technologist `:8160`, adapters `:8170`/`:2575`, CDS Hooks, SMART, SIIM, MIRA, FHIRcast, IID, unsigned preliminary DICOM SR) is verified before submission.
- [ ] Verification metrics re-confirmed against the integration owner's final `v0.3.0` receipts.
- [ ] Cases A to D and bidirectional signed A2A (key-image verification and pre-finding chart Q&A) verified on the final candidate.
- [ ] No field pasted with a placeholder or an unmeasured number.
