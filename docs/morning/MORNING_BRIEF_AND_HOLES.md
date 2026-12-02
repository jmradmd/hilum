# Morning Brief and Holes: Hilum V0.3 (Tuesday)

**For:** Jake M., Dr. Liz Hecht, Keith Hentel, Jacob Kazam
**Updated:** 2026-12-02 01:20 CT (all 6 clinical/policy decisions shipped, Wave-1 polish merged on `staging`, and above-the-fold agentic chats verified across all surfaces)
**Read time:** 3 minutes. All 6 clinical/policy decisions in Sections 4 and 5 are implemented and verified on `staging`.

> Not FDA-cleared. Research and evaluation use. All data is SYNTHETIC.

---

## 1. Bottom line

| Area | Status |
| :--- | :--- |
| Pitch | `docs/pitch/SLIDES_OUTLINE_V3.md` (5 slides, 55 s), `docs/pitch/deck/v3/` (`hilum-rsna-2026-v3-5slide.pdf`), and `docs/pitch/DEMO_SCRIPT_V3.md` (5:00 run-of-show + 2:00 Q&A) synchronized on `staging`. |
| Front-and-center chats | All 4 interactive agentic chat inputs (OpenPACS `#openpacs-input`, AgentWire composer, Clinician `<Questions />`, and Patient `Care Companion`) sit visible above the fold at `scrollTop === 0` (`1600 x 960` and `1440 x 900`). |
| Clinical & policy decisions | All 6 decisions (`4.1`-`4.5` and Section `5` `24557-1` LOINC) plus non-reloading Case D `3A <-> 3B` clean thread rotation are implemented and live-verified. |
| Live model verified | `gpt-6.2-sol` (OpenAI, `reasoning_effort: low`, `requested_service_tier: priority`, served `fast`), live, non-replay (`from_replay: false`). See Section 2. |
| Gate receipts | UI lint `0` / clinical-strings `--check` `PASS` / anti-stub `0` (`5` OpenAPI apps) / allowed-paths `PASS` / pytest `1,500` offline unit + `220` golden-path passed (`0` failed, `0` skipped) / JS/TS unit `215` passed (`77` extension + `86` clinician + `39` patient + `13` `@hilum/sdk`) / Playwright `26/26` in both `live` and pure offline `replay` (`25` verified replay assets: `23` JSON cassettes + `2` WAV fixtures) / `gitleaks` `0`. |

---

## 2. Live model status and measured latency

**Verified on `staging` (`AGENT_RUNTIME=native`, `DEMO_MODE=live`, `LLM_CHAOS_OFFLINE=0`):**

- `radiologist-agent`, `provider-agent`, and `navigator-agent` select `LIVE_LLM_PROVIDER=openai`, `LIVE_LLM_MODEL=gpt-6.2-sol`, `LLM_REASONING_EFFORT=low`, `LLM_SERVICE_TIER=priority`. `GET :8110/r/v1/models` reports `openai / gpt-6.2-sol` (`selected: true`, served `service_tier: fast`, `from_replay: false`).
- Cold `/v1/responses` HTTP 400 penalty eliminated; `httpx.AsyncClient` connection pooling and parallel WADO-RS / QIDO-RS slice inspection landed; relay `/v1/audit/verify` bulk `REPEATABLE READ` verification optimized from `11.0 s` down to `< 1.0 s`.

**Measured latencies (`gpt-6.2-sol` low/priority; end-to-end click-to-UI plus per-hop `agent_traces` sample counts `n`):**

| Path | Model served | Click-to-UI p50 | Click-to-UI p95 | Per-hop `agent_traces` p50 / p95 (`n`) | Budget |
| :--- | :--- | ---: | ---: | ---: | ---: |
| PACS typed command, 1 turn (`open the right great saphenous vein`) | `gpt-6.2-sol` | 2,507 ms (`n=3`) | 2,586 ms (`n=3`) | 2,265 / 2,507 ms (`n=4`) | 15,000 per call |
| PACS pixel vision, coarse + dense (`find the focal liver observation`) | `gpt-6.2-sol` | 7,359 ms (`n=2`) | 7,478 ms (`n=2`) | 7,359 / 7,478 ms (`n=2`, 2 LLM calls + 17 WADO slices) | 25,000 per turn |
| A2A `Rad <-> Tech` location check (Case B, 3-turn chain) | `gpt-6.2-sol` | 5,862 ms (`n=2`) | 6,532 ms (`n=2`) | Tech hop: 1,901 / 2,158 ms (`n=4`); Rad hop: 1,679 / 2,709 ms (`n=8`) | n/a |
| A2A `Provider <-> Rad` protocol consult (Case C, 2-hop consult) | `gpt-6.2-sol` | 6,349 ms (`n=2`) | 6,365 ms (`n=2`) | Provider: 2,280 / 2,786 ms (`n=4`); Rad: 2,436 / 2,910 ms (`n=4`) | n/a |
| A2A `Provider <-> Scheduler` slot + prior-auth card (Case C) | `gpt-6.2-sol` | 2,866 ms (`n=2`) | 3,863 ms (`n=2`) | Navigator: 2,360 / 2,918 ms (`n=4`) | n/a |
| Chart Q&A Imaging preset (`beat2`, Provider -> Rad A2A) | `gpt-6.2-sol` | 7,116 ms (`n=1`) | 7,116 ms (`n=1`) | Peer hop: 2,225 / 2,806 ms (`n=5`) | 14,000 |
| 911 red-flag render (deterministic, no model) | none | 1.0 ms | 1.6 ms | 0 ms (zero LLM / zero HTTP) | < 10 |

Source for each row: Playwright click-to-visible-UI wall-clock timing on `/stage` and `:3100`, cross-checked against `postgres.agent_traces` (`served` `{provider, model, service_tier, latency_ms}`).

---

## 3. Flip to `gpt-6.2-sol` Low Effort Fast Mode (zero code changes)

Requires `OPENAI_API_KEY` in `.env`. Run from the checkout root:

```bash
grep -q '^OPENAI_API_KEY=.' .env && echo "OpenAI key present" || echo "STOP: add OPENAI_API_KEY to .env first"
sed -i '' -E 's/^LIVE_LLM_PROVIDER=.*/LIVE_LLM_PROVIDER=openai/; s/^LIVE_LLM_MODEL=.*/LIVE_LLM_MODEL=gpt-6.2-sol/; s/^LLM_REASONING_EFFORT=.*/LLM_REASONING_EFFORT=low/; s/^LLM_SERVICE_TIER=.*/LLM_SERVICE_TIER=priority/' .env
docker compose -f docker-compose.yml -f docker-compose.v2.yml --env-file .env --profile wave2 up -d --force-recreate relay radiologist-agent provider-agent navigator-agent patient-gateway
```

Verify: `curl -s :8110/r/v1/models` shows `openai / gpt-6.2-sol` with `selected: true`, `reasoning_effort: low`, `requested_service_tier: priority`, and `make preflight` exits `0`. A failed or stalled primary call reserves `>= 35%` of the turn budget (`>= 4.0 s`) to fall back inside the same turn to `gpt-6.1-terra` (effort `low`; `medium` when images are attached), then `claude-sonnet-4-6` (when `ANTHROPIC_API_KEY` is configured and `anthropic` is in `OPENPACS_PHI_EGRESS_ALLOW`). The UI badge displays the model actually served.

**Roll back to Sonnet (same shape):** replace line 2 with `sed -i '' -E 's/^LIVE_LLM_PROVIDER=.*/LIVE_LLM_PROVIDER=anthropic/; s/^LIVE_LLM_MODEL=.*/LIVE_LLM_MODEL=claude-sonnet-4-6/' .env`, then rerun line 3.

**Offline conference-Wi-Fi fallback (`$0` external calls):** recreate with `AGENT_RUNTIME=replay DEMO_MODE=replay` across `relay radiologist-agent provider-agent navigator-agent patient-gateway clinician-app patient-app`. All `23` JSON cassettes and `2` ASR WAVs (`25` total replay assets) are SHA-256 verified (`26/26` Playwright E2E + `22/22` dress rehearsal captures pass with `OPENAI_API_KEY=""` and honest `REPLAY` badges). Keep `AGENT_RUNTIME=native` for live stage runs, and run `make preflight` at T-5 min.

---

## 4. Five clinical and policy decisions (shipped on `staging`)

### 4.1 Case D MRI phase tags, Series 6 to 10

DICOM `EchoTime` (`TE`), `SequenceName`, and pixel enhancement profiles on `SYN-ACC-D002` (`TCGA-BC-A110` current) and `SYN-ACC-D001` (prior) established an off-by-one shift in the prior dynamic series labels:

| Series | `TE` / Sequence | Observed physics & enhancement | Shipped `SeriesDescription` |
| ---: | :--- | :--- | :--- |
| 6 | `2.2 ms` (`fl2da`) | India-ink fat-water phase cancellation, unenhanced aorta | `T1 FLASH opposed-phase` |
| 7 | `4.5 ms` (`fl2d`) | In-phase T1, dark unenhanced abdominal aorta & renal cortex | `T1 FLASH precontrast` |
| 8 | `4.5 ms` (`fl2d`, UID `...880614`) | Bright arterial aorta + sharp renal corticomedullary enhancement | `T1 FLASH arterial` |
| 9 | `4.5 ms` (`fl2d`, UID `...760504`) | Portal venous & hepatic parenchymal enhancement | `T1 FLASH portal` |
| 10 | `4.1 ms` (`f2d2s10`, UID `...524759`) | Homogeneous fat-suppressed equilibrium enhancement | `T1 FLASH delayed` |

Decision: [x] relabeled Series 6-10 across `scripts/fetch_assets.py`, `.cache/dicom-prepared/d/*`, local Orthanc `:8042` (`SYN-ACC-D002` & `SYN-ACC-D001`), `data/seed/case-d-fhir.json` (WintEHR HAPI), `openpacs/hanging/`, `hilum/agents/radiologist/`, `tests/e2e/beat1_voice_hanging.spec.ts`, `config/scenarios/followup.incidental.yaml`, and `THIRD_PARTY.md`.

### 4.2 Case B wording (`FUMPE PAT005`, `RV/LV = 0.89`)

Because `FUMPE PAT005` has published `RV/LV = 0.89` (`42/47 mm`, `< 1.0`), Case B wording is unified around acute central PE with RV risk stratification (keeping `critical_pe.yaml` `tte_rv_strain` order key intact):

| File | Shipped text |
| :--- | :--- |
| `openpacs/extension/src/Finding.tsx` & `apps/clinician/src/StageView.tsx` | `Acute bilateral central pulmonary embolism; RV risk stratification advised` |
| `config/scenarios/critical.two-party.yaml` & `data/seed/case-b-fhir.json` | `Acute bilateral central/saddle-type pulmonary embolism; bedside TTE and troponin advised for RV risk stratification` |
| `apps/clinician/src/Questions.tsx` | `Which CTA series best demonstrates the central pulmonary emboli, and is there CT evidence of right heart enlargement?` |

Decision: [x] unified across all 5 Case B files + re-seeded WintEHR HAPI (`:8888`).

### 4.3 Illustrative institutional follow-up policy presets

All three presets in `config/institution.yaml`, `OptionCards.tsx`, `StageView.tsx`, and `hilum/agents/navigator/coordination.py` are explicitly framed as **Illustrative institutional policy presets** (zero statutory claims):

| Preset | Shipped label | Awareness | Radiology responsibility ends at | Radiology tracks scheduling |
| :--- | :--- | :--- | :--- | :--- |
| `ACR` (default) | `ACR Default (Referrer Receipt)` | 48 h | `verified_referrer_receipt` | no (ordering clinic + Care Navigator coordinate scheduling once signed) |
| `NY` | `Dual-Notice Safety-Net (Illustrative)` | 48 h | `referrer_and_patient_letter_queued` | yes |
| `TX` | `Referrer-Led Follow-Up (Illustrative)` | 48 h | `verified_referrer_receipt` | no |

Decision: [x] relabeled as illustrative institutional policy presets; default radiology duty ends at `verified_referrer_receipt` (`ACR` & `TX`), with `Dual-Notice Safety-Net (Illustrative)` (`NY`) demonstrating optional safety-net tracking.

### 4.4 4-archetype clinical communication framework attribution

- Slide 2 keeps the peer-reviewed `22.8%` (`69/302` across `285` safety incidents) aggregate statistic strictly attributed to **Mashar et al., *J Am Coll Radiol* 2025; 22(8): 912-916 (PMID 40320190)**, with zero per-archetype percentages attributed to Mashar.
- The four post-imaging clinical communication archetypes (acute emergent handoff, actionable incidental protocoling & loop closure, context-sensitive known vs. new malignancy communication, and direct patient safety-net screening) are credited as **clinical communication framing developed with Elizabeth M. Hecht, MD (Weill Cornell Medicine)** across `README.md`, `docs/pitch/CLINICAL_QA.md`, `docs/pitch/JUDGE_QA_ARSENAL.md`, and Slide 2's citation line.

Decision: [x] credited clinical communication framing to Elizabeth M. Hecht, MD (Weill Cornell Medicine); Mashar aggregate boundary preserved.

### 4.5 Radiologist personal agent display name

- Visible display name finalized as **`Hilum Radiologist Agent`** (`RADIOLOGIST_AGENT_DISPLAY_NAME` in `openpacs/extension/src/displayLabels.ts`, with `AgentWire.tsx` labeling `Radiologist` / `Radiologist (Hilum Agent · Dr. Marcus Chen)`, while frozen `apps/shared/clinical-strings.ts` keeps its v0.2 key unchanged).
- Wire `participant_id = "radiologist-agent"` and lane filter pills remain unchanged; zero `"RA"` abbreviation or `Copilot` wording anywhere on clinical surfaces.

Decision: [x] adopted `Hilum Radiologist Agent` across `openpacs/extension/src/displayLabels.ts`, `CockpitSidebar.tsx`, V3 slides, and pitch docs (`apps/shared/clinical-strings.ts` stays frozen).

---

## 5. Orderset LOINC verification (`config/ordersets/adrenal_incidentaloma.yaml`)

| `order_key` | Code | LOINC long name | Display in YAML | Status |
| :--- | :--- | :--- | :--- | :--- |
| `adrenal_mri_or_ct_followup` (default) | `24557-1` | MR Abdomen WO and W contrast IV | MR abdomen without and with IV contrast, adrenal protocol | **Shipped & verified** (`24556-3` -> `24557-1`, added to `CONTRAST_LOINC` in `cds_smart.py`) |
| `plasma_metanephrines` (default) | `57772-6` | Metanephrine.free and Normetanephrine.free panel, Serum or Plasma | Plasma free metanephrines | OK |
| `serum_aldosterone` (default) | `1763-2` | Aldosterone [Mass/volume] in Serum or Plasma | Serum aldosterone | OK |
| `adrenal_mri_chemical_shift` | `30668-8` | MR Abdomen WO contrast | MR abdomen without IV contrast, chemical-shift adrenal protocol | OK |
| `adrenal_ct_12m_noncontrast` | `36953-8` | CT Adrenal gland WO contrast | CT abdomen without IV contrast, 12-month adrenal follow-up | OK |
| `adrenal_ct_washout` | `36950-4` | CT Adrenal gland WO and W contrast IV | CT abdomen without and with IV contrast, adrenal washout protocol | OK |
| `pancreatic_cyst_mrcp_6m` | `58740-2` | MRCP Abdomen WO contrast | MRCP abdomen without IV contrast, 6-month pancreatic cyst follow-up | OK |

Decision: [x] updated default `adrenal_mri_or_ct_followup` LOINC to `24557-1` in `config/ordersets/adrenal_incidentaloma.yaml` and `integrations/adapters/cds_smart.py`. Corinne has no pancreatic cyst on her chart (`pancreatic_cyst_mrcp_6m` is for multi-incidental demos only).

---

## 6. Holes closed and stage readiness

| # | Hole | Impact on stage | Status |
| ---: | :--- | :--- | :--- |
| 0 | Agentic chat inputs buried below header chrome, summaries, or sub-tabs across OpenPACS, Clinician, and Patient | Presenter or judge must scroll or hunt tabs to type | **Closed.** All 4 interactive chats sit front-and-center above the fold at `scrollTop === 0` (`1600 x 960` and `1440 x 900`), enforced by Playwright viewport-bounds assertions. |
| 1 | `.env` vs running containers model drift (Section 2) | Wrong model badge vs what Jake says | **Closed.** Containers synced to `gpt-6.2-sol` (`low` / `priority`) and enforced by `make preflight`. |
| 2 | Time-warp dedupe & `+5m_snooze` auto-cancel | Double click = two reminders | **Closed.** Relay dedupes `(thread_id, milestone, outcome_hint)` and auto-cancels `+5m_snooze` on referrer reply. |
| 3 | Cat 1 & Cat 2 demo timers run on the wall clock | Stale thread timer fires if opened > 2 min before curtain | **Guarded.** Warm-up threads are cleanly `CLOSED` (`open_threads=0`); click `Reset` on `Case A · Maribel` within 2 min of curtain (`T-2 min`) per `DEMO_SCRIPT_V3.md` Section 1.2. |
| 4 | Scenario 2: `order_signed` closes Cat 3 thread before scheduler card commits | Scheduler card missing after `Sign order` | **Closed.** Relay holds Cat 3 in `ACTIONED` until `scheduling_readiness` commits; verified in `beat4_agentic_pacs_and_wire`. |
| 5 | 3A citations: variant is never in HAPI; verifier resolves from variant file + `disclosure` gate | 3A answer or disclosure fails when HAPI is up | **Closed.** Verified live with HAPI up (`approval_request` `gate_type="disclosure"`, `409 SUBJECT_CHANGED` tamper test green). |
| 6 | Case D `3A -> 3B` variant switch & offline `replay` parity | Stale `3A` cards on `3B` or missing cassettes | **Closed.** `StageView` automatically binds a fresh Case D thread on `3A <-> 3B` via `postMessage` without reloading the MRI WebGL iframe; `23` JSON cassettes now include Case B `pulmonary artery bifurcation` vision and Beat 3 `forgotten_doc` (`make seed` `0.5 s` resets HAPI between repeat runs). |
| 7 | `AGENT_RUNTIME=replay` overrides `DEMO_MODE=live` | Stale `AGENT_RUNTIME=replay` puts stage on cassettes | **Guarded.** `make preflight` asserts `mode=live`, `chaos_offline=false`, and `from_replay=false` at T-5 min. |
| 8 | Patient pane must stay inert on B/C/D (no patient participant enrolled) | Background patient requests or thread forks | **Closed.** Standalone `Patient` link disabled on clinical-only threads; `:8140` returns `409` on unenrolled threads. |
| 9 | Sol -> Terra -> Sonnet fallback can serve a different model mid-demo | Badge vs spoken model mismatch | **Guarded.** Positive model-family badge shows exact served model; script says read the badge. |

---

## 7. Gate receipts & curtain readiness

| Gate / Deliverable | Command / Path | Result |
| :--- | :--- | :--- |
| Front-and-center 4-chat viewport bounds | `beat4_agentic_pacs_and_wire.spec.ts` (`1600x960` & `1440x900`, `scrollTop === 0`) | **PASS** (OpenPACS `#openpacs-input` + `Send`, AgentWire composer, Clinician `Acknowledge Receipt` + `<Questions />`, and Patient `Start Urgent Symptom Check` + `#home-companion-question` all inside viewport bounds) |
| V3 5-slide opener deck | `docs/pitch/deck/v3/index.html` + `docs/pitch/deck/hilum-rsna-2026-v3-5slide.pdf` | **PASS** (`5` pages `16in x 9in`, `export-v3-pdf.mjs` `0` issues at `1600x900` & `1920x1080`; legacy `docs/pitch/deck/*` 6-slide fallback retained) |
| Theater-1 dress rehearsal & panic drills | `tests/e2e/rehearse_v3_stage.mjs` + `tests/e2e/stage_panic_drills.spec.ts` | **PASS** (`22/22` beat captures at `1600x960` & `1920x1080`, `0` clipped/overflow, `4/4` stage-panic drills) |
| Submission & Judge Q&A arsenal | `docs/pitch/RSNA_HUB_SUBMISSION.md` + `docs/pitch/JUDGE_QA_ARSENAL.md` | **PASS** (`11/11` portal fields inside char/word budgets; Q1-Q17 ready) |
| UI lint | `node scripts/ui-lint.mjs` | **PASS** (`0` violations) |
| Clinical strings | `python3 config/generate_clinical_strings.py --check` | **PASS** (byte-identical; frozen `apps/shared/clinical-strings.ts` unchanged) |
| Anti-stub & OpenAPI | `python3 scripts/check_anti_stub.py --paths hilum openpacs apps integrations scripts config tests --check-skips --check-openapi` | **PASS** (`5` OpenAPI apps, `0` violations) |
| Allowed paths | `python3 scripts/check_allowed_paths.py` (all merged `wt/*` branches) | **PASS** (`0` path or actor violations) |
| Python tests | `pytest -q -rs` (offline unit + `-m live` stack + `hilum/**` + `openpacs/**`) | **PASS** (`1,500` offline unit + `220` golden-path passed, `0` failed, `0` skipped) |
| JS / TS & dist | `openpacs/extension` (`check:dist`), `apps/clinician`, `apps/patient`, `hilum/sdk/ts` | **PASS** (`215` passed: `77` extension + `86` clinician + `39` patient + `13` `@hilum/sdk`; `check:dist` byte-identical) |
| Playwright E2E | `beat1..beat5`, `wave2_*`, `beat4_agentic_pacs_and_wire`, `replay_fallback`, `stage_panic_drills` | **PASS** (`26/26` in `live` AND `26/26` in pure offline `replay` across `25` verified replay assets) |
| Live curtain & SIIM | `make preflight` + `.siim-reseed-receipt.json` (post-`02:15 CT` Dec 1) | **PASS** (`AGENT_RUNTIME=native`, `gpt-6.2-sol` live warmed & closed cleanly (`open_threads=0`), `chaos=false`, `audit/verify` `ok: true`, SIIM `OK`; click `Reset` on `Case A` at `T-2 min` per Section 1.2) |
| Secrets | `make scan-secrets` (`gitleaks` git history + working tree) | **PASS** (`0` leaks) |
| PACS width | `/stage` at `1600 x 960` & `1920 x 1080`, `AgentWire` open | **PASS** (`760 px` at `1600x960` / `1,064 px` at `1920x1080` `>= 660 px` floor; OpenPACS cockpit visible) |
