# RSNA Hub Submission: OpenPACS + Hilum

Copy-paste source for the hackathon.rsna.org project portal.

**How to use:** copy only the text inside each fenced block. Budgets are team targets sized for typical portal fields, and each budget lists its measured count (alphanumeric words excluding Markdown fence delimiters, pipes, and standalone punctuation; exact character counts for title and tagline). If the portal enforces a smaller limit, use the shorter variant where one is given.

**Source of truth:** the `v0.3.1` release (on top of `v0.3.0`, the `v0.2.0` Chicago baseline, and the `v0.1.0` starter), https://github.com/jmradmd/hilum. Section 9 lists the `v0.2.0` tagged baseline, reproducible verification commands, and the `v0.3.0` / `v0.3.1` suite inventory; exact pass and skip receipts attach externally to the certified release SHAs.

**Demo video (YouTube):** https://youtu.be/tO65PDnCQvY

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
Demo Video: https://youtu.be/tO65PDnCQvY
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

Budget: 250 words or fewer (measured: 230 words).

```markdown
An accurate read does not guarantee follow-through. Critical and actionable findings still break down after the report is signed. In Mashar et al. (J Am Coll Radiol. 2025;22(8):912-916; DOI: 10.1016/j.jacr.2025.04.030), lack of closed-loop communication accounted for 69 of 302 communication errors (22.8%) across 285 radiology safety incidents. The ACR Actionable Findings framework (Larson et al., J Am Coll Radiol. 2014;11(6):552-558) defines urgency-tiered communication categories, and Joint Commission NPG.01.02.01 (formerly NPSG.02.03.01) requires timely reporting of critical results.

Today the loop runs on phone calls, hold queues, and free-text notes. It breaks when the result reaches the wrong person, when nobody acknowledges it, when the acknowledgment is never documented, or when the patient, already home, is never reached. AI assistants add a new risk: confident, uncited answers.

Across four clinical communication archetypes framed with Elizabeth M. Hecht, MD (Weill Cornell Medicine), we cite only Mashar et al.'s aggregate 22.8% figure and claim no per-bucket counts.

| Failure point | Hilum control |
| :--- | :--- |
| Wrong or unreachable recipient | Role directory routes to the named ordering or covering provider; Category timers escalate on silence |
| Acknowledgment never captured | Only a named MD, DO, PA, or NP can close; a new Category 1 needs its own acknowledgment |
| Acknowledgment never documented | Critical-result communication line built from the verified acknowledgment, inserted after a 2-click confirmation |
| Patient never reached | Patient link and QR, symptom check, deterministic "Call 911 now", clinician-approved institutional ER instruction |
```

---

## 5. Solution: DICOM -> FHIR -> Hilum + OpenPACS + 7-Family Role Hierarchy

Budget: 300 words or fewer (measured: 274 words).

```markdown
DICOM standardized images. FHIR standardized records. Hilum standardizes clinical AI agents: a signed, role-aware protocol (contract 1.1.0, closed schemas) that any app, model, or institution can speak.

OpenPACS runs four synthetic cases (A-D) on `/stage` with AgentWire and above-the-fold chat. Role agents coordinate across Radiologist (`Hilum Radiologist Agent`), Technologist (ED bay check), Ordering Clinician (chart Q&A, adrenal MRI protocoling), and Scheduler/Navigator (open-bore slot, prior-auth prep, illustrative institutional policy presets). The viewer adds WADO-RS navigation, 1-click Cine Undo, and clean Case D 3A/3B switching. Models only draft; ClinicalGroundingGate re-reads cited FHIR records and validates imaging references (including peer-vouched refs from a verified radiologist envelope) before signing, while the relay verifies signatures on admission.

On the patient's phone, a symptom check and 34-term free-text screen run before any model. Tapping chest pain inserts the "Call 911 now" `.emergency` DOM card locally in under 10 ms (visibility asserted separately; a separate tap opens the non-diagnostic EMS card) and opens the companion circuit breaker. Typed red flags ask for confirmation first. Category 1 escalation commits atomically. A named MD acknowledges; separate approvals release an institutional ER instruction and sign a CTA PE draft carrying her contrast allergy, read back live from WintEHR.

Beyond DVT, Hilum ships 20 subspecialty harnesses across 7 role families (28 registry YAML files): Radiologist (Abdominal, Chest, Neuro, MSK, IR, Breast, protocoling built in); MD/DO and NP/PA (ED, Hospitalist, Ortho, Oncology, PCP); Radiology Technologist (CT, US, MRI, X-Ray/Fluoro); Scheduler; Care Coordinator/Navigator; Patient/Proxy. Roles are registry data.

Built for community, rural, and LMIC health systems: Hilum is Apache-2.0 on free Orthanc/OHIF and FHIR/HL7v2, runs small local models, keeps deterministic safety offline, and needs no patient app.
```

---

## 6. Technical Architecture & Interoperability

Budget: 400 words or fewer (measured: 369 words).

```markdown
Services (OpenPACS and Hilum host ports bind to 127.0.0.1 by default):

| Port | Service | Notes |
| :--- | :--- | :--- |
| 3000 | OpenPACS viewer | OHIF v3 (ohif/app:v3.12.17, MIT) + OpenPACS extension (WADO-RS navigation, Cine Undo); Orthanc 26.11.0 unmodified (GPLv3 core + AGPLv3 official plugins); Postgres 16 |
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

Agent runtime: 341-LOC native Python 3.12 async ReAct tool-calling loop (ToolRegistry + AgentRunner; max_turns=3, max_peer_hops=1, 8 s/call, 14 s end-to-end; 25 s for PACS navigation) behind a 1-method AgentRuntime seam, no wrapper framework. Six adapters: OpenAI, Anthropic, Gemini, Ollama, vLLM, MLX. Modes: DEMO_MODE=live, local, or replay (or AGENT_RUNTIME=replay override, <15 s).

Deployment levels:

- Level 0: standalone accession URL (:3100/?accession=...) plus QR code. No interface work.
- Level 1: HL7v2 over MLLP (:2575): ADT^A04, ORM^O01 / OMI^O23, ORU^R01.
- Level 2: SMART on FHIR (OAuth2 + PKCE; unit-tested, live EHR launch not recorded), cached CDS Hooks 2.0 (<2 s direct gateway endpoints, zero sync LLM calls; upstream EHR triggers unverified), FHIR Subscriptions.
- Level 3: FHIRcast, IHE IID (RAD-106), unsigned preliminary DICOM SR (accepted numeric measurements decodable).

Data sources: Orthanc DICOMweb, WintEHR HAPI FHIR R4, live SIIM hackathon FHIR R4/R5 and DICOMweb endpoints (<=10 req/s, zero scanning), and RSNA MIRA.

Wire: Ed25519-signed JSON envelopes over RFC 8785 JCS canonicalization; distinct signing keys per agent at /v1/jwks; agent directory at /v1/directory/agents; agent card at /.well-known/agent-card.json; audit verification at GET /v1/audit/verify. Python and TypeScript SDKs ship in hilum/sdk.
```

---

## 7. Clinical Safety Invariants & Regulatory Posture

Budget: 350 words or fewer (measured: 337 words).

```markdown
Regulatory status: Not FDA-cleared. Research and evaluation use. Standalone views show the full notice; /stage shows a persistent footer and SYNTHETIC badges. Demo data uses synthetic charts and identifiers, synthetic phantoms, and public de-identified research imaging.

Safety invariants enforced in code and tests:

1. Models never sign. AgentRuntime.run_turn() returns an unsigned draft. Only ClinicalGroundingGate holds the signing handle: it re-reads cited FHIR records, validates imaging references (including peer-vouched refs from a verified radiologist envelope), rejects entered-in-error records, enforces RxNorm anticoagulants (0.2.0), logs UNLOCKED, and signs; unverifiable evidence fails closed.
2. Trace binding. Relay admission verifies Ed25519 signatures; agent messages carry idempotency_key tr:<sha256(JCS(trace_hashes))[:32]>:<trigger_id[:16]>, checked by GET /v1/audit/verify against the append-only SHA-256 audit chain. DB triggers block UPDATE, DELETE, and TRUNCATE on audit rows.
3. Zero-LLM rails. Relay and patient gateway import no LLM or outbound HTTP client (AST-enforced). Patient free text passes a 34-term normalized red-flag screen (no negation suppression) before any model call, opening the companion circuit breaker.
4. Deterministic emergency path. "Call 911 now" inserts locally with no model or server round trip. The EMS card discloses verified facts only (discloses_result: false). DEMO_SAFE_DIAL=1 intercepts stage dialing and fails closed outside APP_PROFILE=demo.
5. Atomic escalation. Category 2 to Category 1 escalation and Category 2 timer cancellation commit in one Postgres transaction. A prior Category 2 acknowledgment cannot clear a new Category 1.
6. Accountable closure. Policy limits closure to a named MD, DO, PA, or NP on ordering/covering roles (stricter than roles.json). Radiologist readbacks log non-closing "result_communicated". Navigators cannot acknowledge.
7. Separate human approvals. Order signature and patient-instruction approval are distinct human actions bound to the exact versioned subject.
8. Privacy by default. PHI egress (.env.example, egress.py) allows only on-premises Ollama, vLLM, and MLX unless an operator opts cloud in. Patient-side agents are denied by default; consent revocation is immediate.

Cures Act scope: discloses_result: false keeps triage and EMS cards from announcing diagnoses. Finalized reports are never indefinitely blocked; for first-time suspected malignancy (3B), agent outreach waits for a brief, policy-bounded clinician-contact window with a tracked callback.
```

---

## 8. Zero-Real-PHI & Open-Data Attestation

Budget: 200 words or fewer (measured: 179 words).

```markdown
- No real PHI. All demo records use synthetic charts and identifiers, synthetic phantoms, and public de-identified research imaging: Case A Maribel (DVT to PE), Case B Desmond (PE), Case C Corinne (adrenal incidentaloma), Case D Leonard (liver MRI). Institutions are fictional; patient-facing emergency destinations use placeholder `Lakeside Memorial Emergency Department, 100 Synthetic Medical Plaza, Chicago, IL 60699`, not real care destinations. Every surface shows a SYNTHETIC DATA badge.
- Public imaging datasets: ThrombUS+ (Zenodo), FUMPE (Figshare), Adrenal-ACC-Ki67-Seg and TCGA-LIHC (TCIA). Orthanc holds 1,046 DICOM instances across 8 studies: 7 manifest studies across Cases A-E (Case E reserve DICOM-only, no FHIR chart) plus 1 bundled phantom. All 1,155 prepared instances were audited for burned-in pixel PHI (0 found).
- SIIM compliance: FHIR and DICOMweb endpoints accessed at <=10 req/s, zero scanning, crawling, fuzzing, or load testing.
- Secrets: generated .env files and signing keys stay local and git-ignored; gitleaks reports 0 findings.
- Privacy default: model egress allows on-premises Ollama, vLLM, and MLX unless opted in. Stage runs use 100% synthetic charts and identifiers paired with public, de-identified research scans (zero real patient PHI).
```

---

## 9. Verification & Reproducibility

Budget: 300 words or fewer (measured: 229 words).

````markdown
Clean clone (zero API keys; Python 3.12+, Node 22.18+):

```bash
python3 -B scripts/preflight_stage.py --offline-only --expect-mode replay  # 25 SHA-256 replay assets
PYTHONDONTWRITEBYTECODE=1 make check-gates  # Apple Silicon macOS + Homebrew Postgres + gitleaks
# Linux / non-Homebrew: make ui-lint check-clinical-strings check-anti-stub check-dist test-js && \
#   PYTHONDONTWRITEBYTECODE=1 pytest -q -m "not live and not postgres" --ignore=hilum/relay/tests && \
#   PYTHONDONTWRITEBYTECODE=1 pytest -q hilum/relay/tests/test_crypto_vectors.py hilum/relay/tests/test_no_llm_boundary.py
```

Prepared Demo Host (`OPENPACS_PREPARED_DICOM_SRC` with 7 studies, local WintEHR HAPI `:8888`, cached Whisper):

```bash
COMPOSE_PROFILES=wave2 make up-v2 && make seed && make preflight && \
  RELAY_URL=http://127.0.0.1:8100 ORTHANC_URL=http://127.0.0.1:8042 ASR_URL=http://127.0.0.1:8150 \
  HILUM_REQUIRE_LIVE=1 make test-golden-path
```

Modes: `DEMO_MODE=live`, `replay` (`AGENT_RUNTIME=replay`, `<15 s`), or `local` (Ollama/vLLM/MLX); `LLM_CHAOS_OFFLINE=1` tests zero-LLM safety.

Baseline (`v0.2.0`) and `v0.3.0` suite inventory (exact pass/skip receipts attached externally to the certified `v0.3.0` commit SHA):

| Check | Scope & Status |
| :--- | :--- |
| Wave 2 stack | 13 services + `hilum-db-init` |
| Orthanc DICOM | 8 studies (7 manifest Cases A-E, Case E reserve DICOM-only, + 1 sample phantom), 1,046 instances; 1,155 audited (0 pixel PHI) |
| WintEHR & SIIM | HAPI R4 readback, direct CDS Hooks, SIIM R4/R5/DICOMweb verified; upstream WintEHR CDS triggers `NOT VERIFIED`; live SMART `NOT RECORDED` |
| Playwright E2E | `v0.2.0` 14/14; `v0.3.0` 26 default `tests/e2e` (run separately in Replay and Live AI), standalone `stage_panic_drills` (`A1-A3` Replay, `B1` Chaos), plus 5 handset browser tests |
| Replay bundle | 25 SHA-256 verified assets (23 JSON cassettes + 2 WAV) |
| Python & JS/TS | Offline unit pytest, golden-path `tests/pytest`, 215 JS/TS (77 ext + 86 clin + 39 pat + 13 SDK) |
| Hygiene & size | `ui-lint`, `check-anti-stub`, `clinical-strings --check`, `gitleaks`; ~39.7k LOC at `v0.2.0`, ~53.6k non-test LOC at `v0.3.0` |
````

---

## 10. Repository, License & RSNA Chicago Build Diff

Budget: 120 words or fewer (measured: 70 words).

```markdown
Repository: https://github.com/jmradmd/hilum
Demo video: https://youtu.be/tO65PDnCQvY
RSNA Chicago build diff: https://github.com/jmradmd/hilum/compare/v0.1.0...v0.3.1 (v0.3.0 checkpoint: https://github.com/jmradmd/hilum/compare/v0.1.0...v0.3.0)
Baseline: v0.1.0 (commit 0d2ee56), a minimal Postgres 16 + Orthanc + OHIF v3 PACS with a synthetic phantom.
License: Apache-2.0 for all OpenPACS and Hilum source. Orthanc runs as the unmodified official container (GPLv3 core + AGPLv3 official plugins) in its own container boundary. OHIF v3 runs from the official prebuilt image (MIT).
Regulatory: Not FDA-cleared. Research and evaluation use.
```

---

## Pre-submit checklist

- [ ] `v0.3.1` and `v0.3.0` are tagged and pushed on `main`, demo video `https://youtu.be/tO65PDnCQvY` is linked, and `https://github.com/jmradmd/hilum/compare/v0.1.0...v0.3.1` (plus `compare/v0.1.0...v0.3.0`) resolves cleanly from a signed-out browser.
- [ ] Every live-verified Wave 2 capability named above (Whisper ASR `:8150`, bridge `:8130`, navigator & technologist `:8160`, adapters `:8170`/`:2575`, direct CDS Hooks endpoints, HAPI R4 readback, SIIM, MIRA, FHIRcast, IID, unsigned preliminary DICOM SR) is confirmed in the external certification receipt, with upstream WintEHR CDS Hooks triggers (`NOT VERIFIED`) and live SMART EHR launch (`NOT RECORDED`) disclosed honestly.
- [ ] External certification receipt (mode-separated Replay and Live AI E2E, `A1-A3` and `B1` panic drills, patient handset browser checks, and `gitleaks`) is attached to the exact certified `v0.3.0` commit SHA.
- [ ] Cases A to D and bidirectional signed A2A (key-image verification and pre-finding chart Q&A) verified on the final candidate.
- [ ] No field pasted with a placeholder or an unmeasured number.
