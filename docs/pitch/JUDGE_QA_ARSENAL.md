# Judge Q&A Arsenal: OpenPACS + Hilum

RSNA Chicago, Theater 1. Two-minute Q&A. Speaker: Jake Mandel, MD.

Hilum: interoperability protocol for closed-loop clinical communication and coordination via human-led, role-specific AI agents.

**How to use:** speak the **20-second answer** verbatim (about 50 to 65 words). Use the **proof** bullets only if a judge follows up or asks for specifics. Every endpoint, file and number below is from the `v0.2.0` baseline, the verified `staging` build, or a cited source.

> Not FDA-cleared. Research and evaluation use. All demo records use synthetic charts and identifiers, synthetic phantoms, and public de-identified research imaging (SYNTHETIC DATA).

**Universal bridge line (use if a question is out of scope):** "Great question. The short answer is the wire enforces it, and I can show you the endpoint right now."

---

## Q1. Federated hosting, HIPAA and liability: who holds the PHI and the risk?

**20-second answer**

> "Hilum doesn't hold your PHI or your liability. Apps host the agents, the hospital owns the rules, and the Hilum wire enforces them. The hospital runs the relay, defines roles, consent and escalation policy, and keeps a SHA-256 hash-chained audit of Ed25519-signed messages. Patient-side agents are denied by default. Revoke a patient's consent and access stops at once, while historical audit verification still holds."

**Proof**

- Hospital-hosted relay `:8100`; policy lives in `config/institution.yaml` and the frozen `hilum/protocol/v1/` contracts (`contract_version: "1.1.0"`).
- Default-deny: `side='patient'` + `patient_agent` returns `403`.
- Instant revocation: `POST /v1/consents/{party_id}/revoke`. Key rotation through `/v1/jwks`; an optional `revoked_at` keeps historical `GET /v1/audit/verify` valid.
- Accountable closure is a named human MD, DO, PA or NP (`accountable_credentials` in `config/institution.yaml`). Agents never close a loop.
- Role registry hashes are pinned outside the thread wire shape (`role_registry_hash` in `/.well-known/agent-card.json`).

---

## Q2. 21st Century Cures Act: isn't hiding the result information blocking?

**20-second answer**

> "No. We don't indefinitely block finalized EHR reports. discloses_result: false keeps our check-in, 911 triage screen and dispatcher card from announcing a diagnosis. For a first-time suspected cancer, case 3B, Hilum briefly holds agent outreach and the draft summary while the clinician makes contact, under the hospital's Preventing Harm policy, and tracks a callback so nobody falls through the cracks."

**Proof**

- `discloses_result: false` on `sn.emergency_now`, `status.scan_complete` and the EMS card (`apps/shared/clinical-strings.ts`).
- EMS card: `discloses_result: false`, `include_imaging_results: false`, `require_verified_facts: true`. Verified fields only: age/sex, recent surgery, reported symptoms, outpatient imaging today, care team alerted, medication stop reason, contrast allergy.
- Patient screens exclude unreleased diagnoses by contract (`AGENTS.md`, Clinical surfaces); `scripts/ui-lint.mjs` patient-copy rules also block technical status terms on `:3200`.
- First-time suspected malignancy (Case D `3B`): `direct_patient_contact_policy.first_time_malignancy` in `config/institution.yaml` sets `require_clinician_outreach_first: true` and `hold_portal_release_until_clinician_contact: true`, with callback milestones `+3h`, `+6h`, `+24h`. The hold covers automated agent outreach and draft summary release during a brief, policy-bounded clinician-contact window under the institution's Preventing Harm (45 CFR 171.201) / compassionate direct-disclosure policy; the `Callback Reminder Card` tracks the contact so the patient is not lost.
- No indefinite blocking of finalized EHR reports, and no blanket delay of routine results: formal release of the finalized report through the hospital portal follows hospital EHR policy and 45 CFR Part 171.

---

## Q3. Why not a proprietary EHR inbox, a dictation vendor's critical-results module, or generic hospital messaging?

**20-second answer**

> "Each is a good channel inside one vendor. Hilum is the open wire across vendors: the radiologist's PACS, the EHR and the patient's phone share one signed thread. Closure requires a named licensed clinician, a patient red flag escalates instantly, and the safety path still works with AI offline. We feed those systems through HL7v2, CDS Hooks and FHIR. We don't replace them."

**Proof**

- One thread spans `:3000` OpenPACS, `:3100` Clinician Inbox, `:3200` patient phone, WintEHR `:3400`.
- Every message is an Ed25519-signed envelope chained in an append-only `relay_audit` table (DB triggers block `UPDATE`, `DELETE`, `TRUNCATE`).
- Integration, not replacement: HL7v2 MLLP `:2575`, SMART + CDS Hooks 2.0, FHIR Subscriptions, FHIRcast, IHE IID (see Q7).
- Generic chat tools carry no accountable-role model, no versioned approval binding and no deterministic emergency path.

---

## Q4. How do you prevent hallucinations and fabricated clinical citations?

**20-second answer**

> "The model never signs anything. It returns an unsigned draft. A deterministic grounding gate re-reads every cited FHIR record and validates imaging references, including peer-vouched references from a verified radiologist envelope, rejects entered-in-error records, checks anticoagulants against a pinned RxNorm value set, and only then unlocks signing. A forged or unverifiable citation means refusal. Each signed message carries a trace hash binding it to its private receipts."

**Proof**

- `AgentRuntime.run_turn()` returns `UnsignedTurnDraft` and holds no Ed25519 private key (`hilum/agents/runner.py`).
- In the reference agents, `ClinicalGroundingGate.verify_and_sign()` alone holds the clinical signing handle; it re-reads cited FHIR records and validates imaging references (including peer-vouched references carried from a verified radiologist envelope), logging `grounding_gate: UNLOCKED` or refusing (`REFUSED`) and rolling back on refusal.
- Value set: `urn:openpacs:valueset:anticoagulants|0.2.0` (`hilum/protocol/v1/rxnorm-anticoagulants.json`), fail-closed.
- Relay & audit boundary: relay admission verifies Ed25519 signatures (`hilum/relay/engine.py`), while agent messages carry `idempotency_key = tr:<sha256(JCS(trace_hashes))[:32]>:<trigger_id[:16]>`, which `GET /v1/audit/verify` (`hilum/relay/audit.py`) checks against private `agent_traces` and flags as `TRACE_HASH_MISMATCH` if missing or mismatched. The signature proves sender identity and bound receipts; the model name is an operational receipt, not a cryptographic attestation.
- Bounded runtime: `max_turns=3`, `max_peer_hops=1`, 8 s per call, 14 s end to end (and up to 25 s end to end for multimodal WADO-RS navigation in OpenPACS, which labels candidate tiles strictly `"Candidate region at slice N, for radiologist review"`).

---

## Q5. How big is the closed-loop problem, really?

**20-second answer**

> "In Mashar and colleagues, JACR 2025, lack of closed-loop communication accounted for 69 of 302 communication errors, 22.8 percent, across 285 radiology safety incidents. That's our target. The loop breaks in four places: the wrong recipient, no acknowledgment, no documentation, and the patient never reached. Each failure point maps to an enforced control in Hilum, not a reminder."

**Proof**

- Mashar et al., *J Am Coll Radiol*. 2025;22(8):912-916 (DOI: `10.1016/j.jacr.2025.04.030`, PMID: `40320190`): 69/302 (22.8%) lack of closed-loop communication errors across 285 radiology safety incidents.
- Frameworks & standards: ACR Actionable Findings (Larson et al., *J Am Coll Radiol*. 2014;11(6):552-558; DOI: `10.1016/j.jacr.2013.12.016`, PMID: `24485759`); Joint Commission NPG.01.02.01 (formerly NPSG.02.03.01, timely reporting of critical results).

| Failure point (our mapping) | Hilum control |
| :--- | :--- |
| Wrong or unreachable recipient | Role directory routes to the named ordering/covering provider; Category timers escalate on silence |
| Acknowledgment never captured | LIP-only acknowledgment (MD/DO/PA/NP); new Cat 1 needs its own ack |
| Acknowledgment never documented | Frozen-template communication line built from the verified acknowledgment, inserted into the OpenPACS Report tab only after a 2-click `Document in Report` -> `Insert` confirmation |
| Patient never reached | Patient link + QR, symptom check, deterministic 911 screen, institutional ER instruction after clinician approval |

The four post-imaging clinical communication archetypes addressed in our scenarios (acute emergent handoff, actionable incidental protocoling and loop closure, context-sensitive known vs. new malignancy communication, and direct patient safety-net screening) reflect clinical communication framing developed with **Elizabeth M. Hecht, MD (Weill Cornell Medicine)**. We cite only Mashar et al.'s aggregate `69/302 (22.8%)` figure across `285` incidents and claim no per-archetype counts from Mashar.

---

## Q6. Cloud LLMs and PHI: can a hospital run fully local models?

**20-second answer**

> "Yes, and it's the default. PHI egress ships fail-closed: only Ollama, vLLM and MLX, all on-premises, are allowed until a hospital explicitly opts a cloud provider in. The same router speaks OpenAI, Anthropic and Gemini when permitted. And the safety path, the red-flag screen, 911 and acknowledgment, needs no model at all. Replay mode runs with zero inference."

**Three layers: apps host the agents, the hospital owns the rules, and the Hilum wire enforces them**

1. **Wire-enforced protocol invariants (`hilum/protocol/v1/`).** Non-negotiable at every site: LIP-only `may_acknowledge` (MD, DO, PA, NP), `discloses_result: false` on non-LIP roles and patient check-in, Ed25519 `subject_hash` signing gates, and the zero-LLM 911 circuit breaker.
2. **Hospital-configurable rules (`config/institution.yaml`, `config/guidelines/`, `config/roles/arsenal/`).** Each hospital owns its clinical follow-up guidelines (ACR, Fleischner or local institutional protocols), escalation timers and site-specific role harnesses, for example a **WCM Reading Room Coordinator** versus a **Yale CT Radiology Assistant**, without touching protocol code.
3. **App-hosted runtime.** PACS and EHR apps host the agents under the hospital's own egress policy.

**Cloud boundary in one line:** keep `OPENPACS_PHI_EGRESS_ALLOW=ollama,vllm,mlx` fail-closed on-premises, route patient-context turns only to enterprise BAA cloud endpoints (**Azure AI Foundry / AWS Bedrock / Google Vertex AI**) when the hospital opts in, and run **PHI-free guideline lookups** separately from local or on-prem patient-context inference.

**Proof**

- `OPENPACS_PHI_EGRESS_ALLOW` defaults to `ollama,vllm,mlx` across `hilum/llm/egress.py`, `.env.example`, `scripts/gen_env.py`, and `docker-compose.v2.yml` (with local-host checks on local providers; `gen_env.py` never auto-enables cloud egress, so an operator must explicitly opt a cloud provider in); any disallowed provider raises `EgressDeniedError`. OpenAI `/v1/responses` calls set `"store": false` with stateless inputs.
- Adapters: `openai`, `anthropic`, `gemini`, `ollama`, `vllm`, `mlx` (`hilum/llm/client.py`).
- `DEMO_MODE=live|local|replay` plus `AGENT_RUNTIME=replay` override (`AGENT_RUNTIME=replay` wins over `DEMO_MODE`), with primary offline fallback (`replay`) switching in under 15 s and surfacing the `REPLAY` badge (zero GPU/Ollama warm requirement on stage; `local` supports Ollama/vLLM/MLX on-premises). When `gpt-6.2-sol` is primary, a failed or stalled call falls back within the same call budget to `gpt-6.1-terra`, then `claude-sonnet-4-6`.
- Zero-LLM boundary: `hilum/relay/` (`:8100`) and `hilum/agents/patient/gateway.py` (`:8140`) import no LLM or outbound HTTP client, AST-enforced (`tests/pytest/test_no_llm_boundary.py`).

---

## Q7. How does this deploy without a two-year EHR IT project?

**20-second answer**

> "Four levels, and you start at zero. Level 0 is a standalone accession URL and QR code, with no interface work. Level 1 is standard HL7v2 over MLLP: admissions, orders, results. Level 2 is a SMART on FHIR launch plus CDS Hooks answering from cache in under two seconds, with no live model call. Level 3 adds FHIRcast and IHE IID."

**Proof**

| Level | Mechanism |
| :--- | :--- |
| 0 | `:3100/?accession=...` + QR (Level 0 Accession Lookup in the clinician app) |
| 1 | HL7v2 MLLP `:2575`: `ADT^A04`, `ORM^O01` / `OMI^O23`, `ORU^R01` (adapters gateway `:8170`) |
| 2 | SMART OAuth2/PKCE + cached CDS Hooks 2.0 under 2 s (`hilum-patient-view`, `hilum-order-sign`; zero synchronous LLM calls) + FHIR Subscriptions |
| 3 | FHIRcast + IHE IID (RAD-106) |

- Live in the demo: WintEHR `:3400` with HAPI `:8888/fhir` idempotent active `ServiceRequest` readback (`basedOn` draft) and direct gateway CDS Hooks endpoints measured under 2 s (upstream WintEHR chart-open and order-sign CDS Hooks triggers are `NOT VERIFIED`; live SMART EHR launch is `NOT RECORDED`; see `docs/evidence/integrations/wintehr-verification.md`).

---

## Q8. FDA and SaMD: isn't this autonomous clinical decision-making?

**20-second answer**

> "It's not FDA-cleared, and every screen says so: research and evaluation use. By design, no agent decides anything clinical. Agents draft, a deterministic gate verifies, and named humans sign orders and approve patient instructions as separate acts. Before any clinical use we'd seek a formal regulatory determination, treating the patient symptom-to-911 path as the most regulated component."

**Proof**

- Regulatory notice on every surface states that Hilum is not FDA-cleared and is for research and evaluation use.
- Order signature, patient-instruction approval, and Scenario 3A patient-summary `disclosure` approval are separate human actions bound to the exact versioned subject (`fhir_version_ref` / `subject_hash` in the approval envelope; tampered text fails closed with `409 SUBJECT_CHANGED`).
- Agent answers are labelled `answered_by: agent_proposed`; treatment questions return "That's a clinician decision; here are the relevant facts."
- Unsigned preliminary DICOM SR output carries `CompletionFlag PARTIAL`, `VerificationFlag UNVERIFIED`, and `PreliminaryFlag PRELIMINARY`; accepted numeric measurements can be decoded, while narrative-only exports omit measurement template claims.

---

## Q9. What happens when the AI fails, times out, or the patient has no signal?

**20-second answer**

> "Click the Live AI button beside Reset to switch AI offline. Even with AI off, deterministic safety screening, 911 escalation, and named clinician acknowledgment still close the loop. The phone decides the 911 screen locally in under 10 milliseconds with no server round trip. Reports queue in an offline outbox and retry idempotently, while acknowledgment timers keep running server-side even if the phone loses signal."

**Proof**

- `LLM_CHAOS_OFFLINE=1` raises `ChaosOfflineError` in every worker, switching the UI to its AI offline deterministic badge and the companion banner to "Assistant offline".
- Client-side 911: tapping a red-flag checklist symptom inserts the `.emergency` "Call 911 now" DOM card locally in `<10 ms` (visibility asserted separately; the non-diagnostic EMS summary card opens on a second tap), with `DEMO_SAFE_DIAL=1` intercepting `tel:` on stage only (fails closed at startup outside `APP_PROFILE=demo`).
- 34-term normalized free-text red-flag screen before any model call, `suppress_negation: false`; a match opens the companion circuit breaker.
- Atomic Postgres transaction (shared `xmin`) escalates Cat 2 to Cat 1 and cancels the Cat 2 timer. Real Category 1-3 escalation clocks run in PostgreSQL (`escalation_timers` + `Engine.process_due_timers()`, tested deterministically via `/v1/test/advance-clock` in `APP_PROFILE=test`); the stage `TimeWarpBar` (`/v1/demo/time-warp`, `APP_PROFILE=demo` only) is an honest simulated milestone journal (`status.reminder`), never a claim that real wall-clock timers were skipped.
- Model fallback: when `gpt-6.2-sol` is primary, errors or stalls fall back within the call budget to `gpt-6.1-terra`, then `claude-sonnet-4-6`; primary offline stage fallback `DEMO_MODE=replay` or `AGENT_RUNTIME=replay` switches in under 15 s (zero GPU/Ollama warm requirement); optional `DEMO_MODE=local` for on-prem Ollama/vLLM/MLX.

---

## Q10. Accountability: can a nurse, navigator or radiologist close a Category 1?

**20-second answer**

> "No. Only a named licensed independent practitioner, an MD, DO, PA or NP, can accountably close a critical result. A radiologist's phone readback is recorded as result communicated, a non-closing status. Navigators cannot acknowledge at all. And a prior Category 2 acknowledgment can never clear a new Category 1. That gate requires its own acknowledgment."

**Proof**

- Ruling #17 (relay acceptance tests: `hilum/relay/tests/test_spec_tdd_relay.py`).
- LIP credentials `MD`, `DO`, `PA`, `NP` (`hilum/protocol/v1/loop-transitions.json`, `config/institution.yaml`); `hilum/relay/policy.py` enforces `role in {"ordering_provider", "covering_provider"}` with verified `actor_display` + `actor_credential` (stricter than `roles.json`'s `may_acknowledge: true` flag on `department_on_call`).
- Radiologist readback: `code='result_communicated'`, `note='rad_noted: ...'`, non-closing; `radiologist.may_acknowledge: false`.
- `care_navigator.may_acknowledge: false` (`hilum/protocol/v1/roles.json`).
- Report sentence: "Category {cat} finding communicated electronically to and acknowledged by {name}, {credential} ({role}), at {time} on {date}; verification {ack_id}."

---

## Q11. Isn't this just a DVT/PE point solution?

**20-second answer**

> "No. DVT is the proof case, not the product. Hilum is a role protocol with seven families: radiologists, with protocoling built into every radiologist harness; physicians; NPs and PAs; technologists; schedulers; navigators; and patients or proxies. Roles are data in a registry, and new agents plug in through one AgentRuntime method. Same wire, same safety rules, any role."

**Proof**

| Family | Harnesses |
| :--- | :--- |
| Radiologist (`Hilum Radiologist Agent`, wire ID `radiologist-agent`) | Abdominal, Chest, Neuro, MSK, IR, Breast (protocoling built in) |
| MD / DO | ED, Hospitalist, Ortho, Oncology, PCP |
| NP / PA | By specialty |
| Radiology Technologist | CT, US, MRI, X-Ray/Fluoro |
| Scheduler | Scheduling |
| Patient Care Coordinator / Navigator | Care coordination and navigation |
| Patient / Patient Proxy | Patient, proxy |

- Registry: `hilum/protocol/v1/roles.json` (schema `roles.schema.json`); new roles via `POST /v1/directory/agents` with `role_definition`.
- One-method seam: `AgentRuntime` Protocol (`hilum/llm/types.py`), `run_turn()` returning `UnsignedTurnDraft`.
- Asymmetric tools in the demo: provider agent `:8120` FHIR/EHR only; **`Hilum Radiologist Agent`** (`radiologist-agent` on `:8110`) DICOMweb, guidelines and viewer only.

---

## Q12. What did you actually build in Chicago, and can we test it now?

**20-second answer**

> "Everything built in Chicago is one tagged build diff from v0.1.0. The baseline was a minimal Orthanc, OHIF, and Postgres PACS. Our build adds Hilum, the role agents, the Clinician Inbox, AgentWire, the Patient Care Portal, and the safety spine: a working research build, not slideware, with zero dead stubs, verified by automated unit, live integration, and browser tests."

**Proof**

- Diff: https://github.com/jmradmd/hilum/compare/v0.1.0...v0.3.0 (baseline `v0.1.0` = `0d2ee56`: Postgres 16 + Orthanc + OHIF v3 + synthetic phantom; `v0.2.0` is the initial Chicago milestone; `v0.3.0` is the finals research reference deployment on `main`).
- Codebase footprint: ~39.7k source lines at `v0.2.0` (`<=40k LOC` cap); `v0.3.0` adds the multi-scenario `/stage`, Impeccable v4 Role-Harness Wizard, and test coverage (~53.6k non-test source lines + ~36.8k automated test lines; 0 anti-stub violations).
- Verification: `v0.2.0` tagged baseline passed 865+ automated checks (`14/14` Playwright E2E, 129 cross-service pytest, 736+ unit/Spec-TDD pytest, 75 Node JS/TS checks). `v0.3.0` adds `/stage` `AgentWire` (`Rad <-> Tech`, `Rad <-> Provider`, `Provider <-> Scheduler`), the full-viewport `Hilum | Role-Harness Wizard` page overlay (`Back to Live Stage`, numbered `25`-role directory + `+ Create Custom Role Harness`, `01 Model backend` / `02 Capabilities, tools & APIs` / `03 Escalation & handoff` workbench, and `#0F172A` `Enforced on the Hilum Wire` rail with live `harness.yaml` and WebCrypto SHA-256 digest), multimodal WADO-RS navigation + Cornerstone `CinePlayer` 1-click `Undo`, and Scenarios 1, 2, and 3A/3B. `v0.3.0` verification suites (exact pass/skip receipts bound externally to the certified `v0.3.0` commit SHA): offline unit pytest, golden-path pytest (`tests/pytest` with loopback overrides and `HILUM_REQUIRE_LIVE=1`), `215` JS/TS unit tests (`make test-js`: `77` extension + `86` clinician + `39` patient + `13` SDK), `5` patient handset browser checks, `26` default Playwright E2E tests (`tests/e2e`, run separately in Offline Replay mode and Live AI mode), standalone `stage_panic_drills.spec.ts` (`A1`-`A3` under Replay mode and `B1` Chaos drill with clean reset to Live AI), `25` SHA-256 verified replay assets (`data/replay/manifest.json`: `23` JSON cassettes + `2` WAV fixtures), `8` studies seeded in local Orthanc (`7` manifest studies across Cases A-E, with Case E reserve DICOM-only, plus `data/sample-study` phantom; `1,046` instances using synthetic charts and identifiers, synthetic phantoms, and public de-identified research imaging), `ui-lint.mjs` (0), `gitleaks` (0), and `1,155` prepared DICOM instances audited with 0 burned-in PHI.
- Live-testable in Q&A: `/stage` multi-agent coordination across Cases A to D (with above-the-fold agentic chat on OpenPACS **`Hilum Radiologist Agent`**, Clinician Inbox, AgentWire, and Patient Care Portal; Case A contrast allergy carries `SNOMED 293637006` [`Contrast media allergy`] alongside the synthetic `"diffuse urticaria"` chart narrative, with terminology normalization deferred past frozen v0.3 ordersets; Case B `FUMPE PAT005` `RV/LV = 0.89` unified `"Acute bilateral central pulmonary embolism; RV risk stratification advised"` wording; Case C default adrenal follow-up LOINC `24557-1` `MR Abdomen WO and W contrast IV` and selected chemical-shift LOINC `30668-8`; Case D clean `3A <-> 3B` variant resets to unstarted); Case D Whisper ASR (`:8150`) 2x2 multiphasic liver MRI hanging (`SYN-ACC-D002`/`SYN-ACC-D001`) + 1-click Undo; Care Navigator & Technologist (`:8160`); WintEHR HAPI R4 readback + direct gateway CDS Hooks endpoints (upstream WintEHR chart-open/order-sign CDS Hooks triggers `NOT VERIFIED`; live SMART EHR launch `NOT RECORDED`; see `docs/evidence/integrations/wintehr-verification.md`); live SIIM R4/R5/DICOMweb (10 req/s or less, zero scanning); unsigned preliminary DICOM SR export (accepted numeric measurements can be decoded).

---

## Q13. Epic, Visage, Nuance and outside-clinic cross-vendor coordination: why not let one vendor handle it?

**20-second answer**

> "Epic will build a great agent for Epic. But Epic's agent won't natively coordinate with Visage, Nuance, an Orthanc archive, or the outside oncology clinic. That crossing is where communication breaks. Hilum is the open wire: DICOM to FHIR to Hilum, Apache 2.0, separate Ed25519 keys per role, and every system plugs in without locking in."

**Proof**

- One wire, separate Ed25519 keys per role (`:8100/v1/jwks`); roles register through `POST /v1/directory/agents`; frozen protocol `contract_version: "1.1.0"`.
- Local-model path (`DEMO_MODE=local`: Ollama, vLLM, MLX) and PHI egress default `ollama,vllm,mlx` (allowlist with local-host checks; base URLs are operator configuration).
- Apache-2.0 license (`LICENSE`); Orthanc and OHIF are open-source DICOM infrastructure; zero vendor lock-in.

---

## Q14. Communication and coordination only: does Hilum diagnose images?

**20-second answer**

> "Communication and coordination only. Agents gather context: priors, labs, allergies, patient location. They package options for a human. I read and diagnose. Clinicians sign orders. Nothing reaches a patient without clinician approval. WADO-RS vision navigation frames only 'Candidate region at slice N, for radiologist review.' Hilum never diagnoses images, signs orders, or releases disclosures without human clinical action."

**Proof**

- Agents hold no signing key; `AgentRuntime.run_turn()` returns `UnsignedTurnDraft` (`hilum/agents/runner.py`).
- Patient disclosure requires a human `disclosure` approval bound to the exact text version; agents cannot finalize orders (`409 SUBJECT_CHANGED` on tampered text).
- WADO-RS navigation labels candidate tiles strictly `"Candidate region at slice N, for radiologist review"` (bounded 25 s multimodal call; `max_turns=3`, `max_peer_hops=1`).
- Not FDA-cleared. Research and evaluation use.

---

## Q15. Medicolegal rationale: why write a sentence into the signed report instead of relying on the audit chain?

**20-second answer**

> "Because the signed report is still the legal record, and medicolegal review looks for the communication line inside it, not in an audit chain. So Hilum builds the critical-result communication line straight from the verified acknowledgment: who, when, how, and verification ID. Two clicks, Document in Report then Insert, place it in the report. Post-sign, it becomes a human-confirmed addendum. Never a pasted chat log."

**Proof**

- Report line rendered from frozen templates (`joint_commission_report_template`, `communication_timeline_template`, `verbal_consult_report_template`) and verified before insert.
- Insertion is a 2-click human confirmation (`Document in Report` -> `Insert`); post-sign inserts become a human-confirmed `Addendum`.
- `GET :8100/v1/audit/verify` walks the append-only SHA-256 chain: both paths are maintained (in-report sentence for medicolegal review, audit chain for cryptographic verification).
- Joint Commission NPG.01.02.01 (formerly NPSG.02.03.01, timely reporting of critical results) expects documentation inside the medical record, rather than solely in a messaging system.

---

## Q16. LMIC, rural and safety-net hospital adoption: who can actually afford this?

**20-second answer**

> "Zero licensing cost: Apache 2.0, free Orthanc, free OHIF. Commodity hardware with small local models through Ollama, vLLM, or MLX. The 911 safety rail runs deterministically on the phone in under ten milliseconds, offline, with no server round trip. Patients install nothing: the check-in is a mobile web link and a QR code. Same wire, same safety rules, any budget."

**Proof**

- Apache-2.0 license (`LICENSE`); Orthanc and OHIF are open-source, free.
- Local models: `OPENPACS_PHI_EGRESS_ALLOW` defaults to `ollama,vllm,mlx` with local-host checks; no cloud GPU or API key required.
- Client-side emergency rail (no server round trip; works with `LLM_CHAOS_OFFLINE=1`, AI off): checklist tap inserts the `.emergency` "Call 911 now" DOM card locally in `<10 ms` (visibility asserted separately; the non-diagnostic EMS summary card opens on a separate tap), paired with a 34-term normalized free-text red-flag screen.
- Patient link: URL + QR code at `:3200`, no native app install; `DEMO_SAFE_DIAL=1` intercepts `tel:` on stage only.
- Codebase footprint: ~39.7k source lines at `v0.2.0` (~53.6k non-test source lines at `v0.3.0`), deployable as a research reference deployment on commodity infrastructure.

---

## Q17. Incidental follow-up responsibility and institutional policy presets: where does radiology's duty end?

**20-second answer**

> "Different hospitals draw radiology's follow-up boundary differently, so we ship illustrative institutional policy presets with zero statutory claims. By default, radiology's communication duty ends at verified referrer receipt, while the ordering clinic and Care Navigator coordinate scheduling once the order is signed. Safety-net hospitals can switch to a dual-notice preset that queues direct patient outreach and radiology scheduling tracking."

**Proof**

- Configured in `config/institution.yaml` (`incidental_followup_presets`), framed explicitly as illustrative institutional policy presets:
  - `ACR` (`"ACR Default (Referrer Receipt)"`, default) and `TX` (`"Referrer-Led Follow-Up (Illustrative)"`): 48 h awareness target; `radiology_responsibility_ends_at: verified_referrer_receipt`, `track_scheduling_readiness: false` (ordering clinic + Care Navigator still coordinate slot/prior-auth readiness once the follow-up order is signed).
  - `NY` (`"Dual-Notice Safety-Net (Illustrative)"`): 48 h awareness target; `radiology_responsibility_ends_at: referrer_and_patient_letter_queued`, `track_scheduling_readiness: true` (adds direct patient follow-up notice + radiology scheduling tracking).
- Orderset LOINC alignment (`config/ordersets/adrenal_incidentaloma.yaml`, `integrations/adapters/cds_smart.py`): default `adrenal_mri_or_ct_followup` uses LOINC `24557-1` (`MR Abdomen WO and W contrast IV`), while non-contrast chemical-shift MRI (`adrenal_mri_chemical_shift`) uses LOINC `30668-8` (`MR Abdomen WO contrast`).
