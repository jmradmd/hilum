# Morning Brief and Holes: Hilum V0.3 (Tuesday)

**For:** Jake M., Dr. Liz Hecht, Keith Hentel, Jacob Kazam
**Updated:** 2026-12-01 05:10 CT (live `gpt-6.2-sol` latencies and full gate receipts populated)
**Read time:** 4 minutes. Five items in Section 4 plus one LOINC item in Section 5 need a 1-minute human clinical sign-off.

> Not FDA-cleared — research and evaluation use. All data SYNTHETIC.

---

## 1. Bottom line

| Area | Status |
| :--- | :--- |
| Pitch | `docs/pitch/SLIDES_OUTLINE_V3.md` (5 slides, 55 s) and `docs/pitch/DEMO_SCRIPT_V3.md` (5:00 run-of-show + 2:00 Q&A) synchronized on `staging`. |
| Live model verified | `gpt-6.2-sol` (OpenAI, `reasoning_effort: low`, `requested_service_tier: priority`, served `fast`), live, non-replay (`from_replay: false`). See Section 2. |
| Gate receipts | UI lint `0` / clinical-strings `--check` `PASS` / anti-stub `0` (`5` OpenAPI apps) / allowed-paths `PASS` / pytest `1,418 passed, 0 failed, 0 skipped` (`1,382` unit + `36` live) / JS unit `157 passed` / Playwright `22/22` in both `live` and pure offline `replay` / `gitleaks` `0`. |
| Decision needed before rehearsal | Confirm live model choice (Section 3), plus the 6 clinical/policy sign-offs (Sections 4 and 5). |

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

**Offline conference-Wi-Fi fallback (`$0` external calls):** recreate with `AGENT_RUNTIME=replay DEMO_MODE=replay` across `relay radiologist-agent provider-agent navigator-agent patient-gateway clinician-app patient-app`. All `19` V0.3 cassettes and `2` ASR WAVs are SHA-256 verified (`22/22` Playwright pass with `OPENAI_API_KEY=""` and honest `REPLAY` badges). Keep `AGENT_RUNTIME=native` for live stage runs, and run `make preflight` at T-5 min.

---

## 4. Five 1-minute clinical sign-offs

### 4.1 Case D MRI phase tags, Series 7 to 10 (Liz or Jake)

Current curated `SeriesDescription` on `SYN-ACC-D002` (Leonard, 20 images each):

| Series | Label today | Confirm |
| ---: | :--- | :--- |
| 6 | `T1 FLASH (6)` | pre-contrast? |
| 7 | `T1 FLASH arterial` | arterial? |
| 8 | `T1 FLASH portal` | portal venous? |
| 9 | `T1 FLASH delayed` | delayed? |
| 10 | `T1 FLASH (10)` | unlabeled: later delayed / hepatobiliary / other? |

**Ask:** scroll Series 6 to 10 in OpenPACS and confirm or correct each phase. **Do not change anything overnight.** A relabel is a coordinated change: `hilum/agents/radiologist/tests/test_http.py:132` (pins Series 8 UID `...0614` for "Show portal venous phase"), `tests/e2e/beat1_voice_hanging.spec.ts:74`, `openpacs/hanging/tests/test_hanging_v2.py:184-186`, `config/scenarios/followup.incidental.yaml`, `scripts/fetch_assets.py`, `THIRD_PARTY.md:37`.

Decision: [ ] labels correct  [ ] relabel as: ________

### 4.2 Case B wording: "right ventricular strain" (Jake)

Where the Case B finding wording lives today:

| File | Text |
| :--- | :--- |
| `openpacs/extension/src/Finding.tsx:35` | `Bilateral central pulmonary embolism with right ventricular strain` |
| `apps/clinician/src/StageView.tsx:57` | same as above |
| `apps/clinician/src/Questions.tsx:12` | Case B Imaging prompt: `...central emboli and right ventricular strain?` |
| `config/scenarios/critical.two-party.yaml:9` | `Bilateral central/saddle-type PE with RV enlargement and strain` |
| `data/seed/case-b-fhir.json:1952` | `Bilateral central/saddle-type PE with RV enlargement and strain.` |

Related: `config/ordersets/critical_pe.yaml` (`tte_rv_strain`), `config/roles/arsenal/radiologist/chest.yaml:43`. The Case B Imaging prompt is not `JUDGE_PRESETS.Imaging` (Case A only) and no test pins the phrase, so a change is low-risk.

**Ask:** keep "right ventricular strain" (imaging descriptor: RV/LV ratio, septal bowing) or move to "RV risk assessment" wording? Also align the two variants ("right ventricular strain" vs "RV enlargement and strain").

Decision: [ ] keep  [ ] change all 5 to: ________

### 4.3 NY vs TX incidental follow-up presets (Keith, Manjil, Jake K.)

`config/institution.yaml` `incidental_followup_presets` today:

| Preset | Label | Awareness | Radiology responsibility ends at | Tracks scheduling |
| :--- | :--- | :--- | :--- | :--- |
| `ACR` (default) | ACR Actionable Findings Default | 48 h | `verified_referrer_receipt` | yes |
| `NY` | New York Direct Notification Preset | 48 h | `referrer_and_patient_letter_queued` | yes |
| `TX` | Texas Referrer-Led Follow-Up Preset | 48 h | `verified_referrer_receipt` | yes |

**Ask:** (a) Is there a NY or TX statute or regulation behind each preset? If yes, give the citation. If no, we relabel them "illustrative institutional policy presets" on screen and in Q&A. (b) Does radiology's duty stop at verified referrer receipt, or should radiology also track scheduling to completion? All three presets currently track scheduling readiness. The demo says only "institutional policy presets" until this is signed off.

Decision: NY cite ________  TX cite ________  [ ] relabel as illustrative  Duty ends at: ________

### 4.4 Liz's 4-situation communication framework: citation check (Liz)

Today the repo (README Section 2) presents four post-report failure points (wrong or unreachable recipient; acknowledgment never captured; acknowledgment never documented; patient never reached safely) as "our engineering design framing", and cites only the Mashar aggregate: *J Am Coll Radiol* 2025;22(8):912-916, DOI 10.1016/j.jacr.2025.04.030, PMID 40320190, 69 of 302 communication errors (22.8%) across 285 incidents. The demo's scenarios map to acute (Case A/B), incidental (Case C) and new vs known cancer (Case D 3A/3B).

**Ask:** (a) Are these your four situations, or is your framework different? (b) Is it published (give the citation) or should we credit it as clinical framing, "L. Hecht, MD"? (c) Confirm Slide 2 may say "22.8% of radiology communication errors: no closed loop" with no per-situation numbers attributed to Mashar.

Decision: framework = ________  cite / credit as ________

### 4.5 Name for the radiologist's personal agent (all four)

Must avoid "RA" (collides with the credentialed Registered Radiologist Assistant role, and with common clinical abbreviations). Display name only; the wire id stays `radiologist-agent`.

| Option | Note |
| :--- | :--- |
| Hilum RadRep | Clear role, short. Sounds like sales rep to some ears. |
| Hilum Partner | Warm, generic. |
| Hilum Wingman | Memorable; informal for a clinical UI. |
| Hilum Reading Partner | Says exactly where it lives. |
| Hilum Second Chair | Legal metaphor: assists, never leads. |

Decision: ________ (if adopted, the visible label changes in `config/question-library/core.v1.yaml` and is regenerated into `apps/shared/clinical-strings.ts`).

---

## 5. Orderset LOINC verification (`config/ordersets/adrenal_incidentaloma.yaml`)

Checked each code against loinc.org on 2026-11-30:

| `order_key` | Code | LOINC long name | Display in YAML | Match |
| :--- | :--- | :--- | :--- | :--- |
| `adrenal_mri_or_ct_followup` (default) | `24556-3` | MR Abdomen (no contrast qualifier) | MR abdomen without and with IV contrast, adrenal protocol | **Mismatch.** `24557-1` = MR Abdomen WO and W contrast IV |
| `plasma_metanephrines` (default) | `57772-6` | Metanephrine.free and Normetanephrine.free panel, Serum or Plasma | Plasma free metanephrines | OK |
| `serum_aldosterone` (default) | `1763-2` | Aldosterone [Mass/volume] in Serum or Plasma | Serum aldosterone | OK |
| `adrenal_mri_chemical_shift` | `30668-8` | MR Abdomen WO contrast | MR abdomen without IV contrast, chemical-shift adrenal protocol | OK (generic abdomen, no adrenal-specific term used) |
| `adrenal_ct_12m_noncontrast` | `36953-8` | CT Adrenal gland WO contrast | CT abdomen without IV contrast, 12-month adrenal follow-up | OK |
| `adrenal_ct_washout` | `36950-4` | CT Adrenal gland WO and W contrast IV | CT abdomen without and with IV contrast, adrenal washout protocol | OK |
| `pancreatic_cyst_mrcp_6m` | `58740-2` | MRCP Abdomen WO contrast | MRCP abdomen without IV contrast, 6-month pancreatic cyst follow-up | OK |

Notes:

- The seam contract's placeholder codes (`24557-1`, `24558-9`, `24559-7`, `24560-5`) named other exams; the YAML correctly does not use them for the protocol choices.
- Proposed fix: default order `24556-3` -> `24557-1`. No test references `24556-3`. Owner: `wt/w2-replay-sec` (`config/**`; Claude workers are banned there). Needs Jake's OK; the 3 default orders are test-pinned in `hilum/agents/provider/tests/test_orders_and_stream.py`, which a Wave D run must re-confirm after the code change.
- Corinne has **no pancreatic cyst** on her chart, only maternal endocrine/pancreatic family history. `pancreatic_cyst_mrcp_6m` is for multi-incidental demos; never present it as following a cyst in this patient.

---

## 6. Holes closed overnight and items to watch at rehearsal

| # | Hole | Impact on stage | Status |
| ---: | :--- | :--- | :--- |
| 1 | `.env` vs running containers model drift (Section 2) | Wrong model badge vs what Jake says | **Closed.** Containers synced to `gpt-6.2-sol` (`low` / `priority`) and enforced by `make preflight`. |
| 2 | Time-warp dedupe & `+5m_snooze` auto-cancel | Double click = two reminders | **Closed.** Relay dedupes `(thread_id, milestone, outcome_hint)` and auto-cancels `+5m_snooze` on referrer reply. |
| 3 | Cat 1 demo timers run on the wall clock (escalate at 60 s, chain ends near 3 min) | `Deterministic policy` escalation rows appear mid-Beat 1 | **Expected.** Run `Reset` before rehearsal; script notes Jake need not comment. |
| 4 | Scenario 2: `order_signed` closes Cat 3 thread before scheduler card commits | Scheduler card missing after `Sign order` | **Closed.** Relay holds Cat 3 in `ACTIONED` until `scheduling_readiness` commits; verified in `beat4_agentic_pacs_and_wire`. |
| 5 | 3A citations: variant is never in HAPI; verifier must resolve from variant file + cryptographic `disclosure` gate | 3A answer or disclosure fails when HAPI is up | **Closed.** Verified live with HAPI up (`approval_request` `gate_type="disclosure"`, `409 SUBJECT_CHANGED` tamper test green). |
| 6 | Beat 1 vision prompt on Case B CTPA (`find the pulmonary artery bifurcation`) & Beat 3 `forgotten_doc` prompt are live-only (not in the 19 offline replay cassettes) | Both steps return `REPLAY_MISS` if run in offline `replay` | **Guarded.** Live `gpt-6.2-sol` handles both natively; in offline `replay`, skip optional Case B vision per script (`DEMO_SCRIPT_V3.md:43,127`), use the Fallback Card at Beat 3 `4:33`, and run `make seed` (`0.5 s`) before repeating a full `replay` run after signing an order. Also click `Reset` between Case D `3A` and `3B` on live stage. |
| 7 | `AGENT_RUNTIME=replay` overrides `DEMO_MODE=live` | Stale `AGENT_RUNTIME=replay` puts stage on cassettes | **Guarded.** `make preflight` asserts `mode=live`, `chaos_offline=false`, and `from_replay=false` at T-5 min. |
| 8 | Patient pane must stay inert on B/C/D (no patient participant enrolled) | Background patient requests or thread forks | **Closed.** Standalone `Patient` link disabled on clinical-only threads; `StageView` synchronizes `patientCase` with `patientSrc`; `:8140` returns `409` on unenrolled threads. |
| 9 | Sol -> Terra -> Sonnet fallback can serve a different model mid-demo | Badge vs spoken model mismatch | **Guarded.** Positive model-family badge shows exact served model; script says read the badge. |

---

## 7. Gate receipts & 6 AM curtain readiness

| Gate / Deliverable | Command / Path | Result |
| :--- | :--- | :--- |
| V3 5-slide opener deck | `docs/pitch/deck/v3/index.html` + `docs/pitch/deck/hilum-rsna-2026-v3-5slide.pdf` | **PASS** (`5` pages `16in x 9in`, `export-v3-pdf.mjs` `0` issues at `1600x900` & `1920x1080`; legacy `docs/pitch/deck/*` fallback untouched) |
| Theater-1 dress rehearsal & panic drills | `tests/e2e/rehearse_v3_stage.mjs` + `tests/e2e/stage_panic_drills.spec.ts` | **PASS** (`22/22` beat captures at `1600x960` & `1920x1080`, `4/4` double-click / mid-cine `Undo` / case-cycle / `chaos` drills) |
| Submission & Judge Q&A arsenal | `docs/pitch/RSNA_HUB_SUBMISSION.md` + `docs/pitch/JUDGE_QA_ARSENAL.md` | **PASS** (`11/11` portal fields inside char/word budgets; Q1–Q16 cross-vendor, zero-diagnosis, `Zoop` medicolegal & LMIC ready) |
| UI lint | `node scripts/ui-lint.mjs` | **PASS** (`0` violations) |
| Clinical strings | `python3 config/generate_clinical_strings.py --check` | **PASS** (byte-identical) |
| Anti-stub & OpenAPI | `python3 scripts/check_anti_stub.py --paths hilum openpacs apps integrations scripts config tests --check-skips --check-openapi` | **PASS** (`5` OpenAPI apps, `0` violations) |
| Allowed paths | `python3 scripts/check_allowed_paths.py` (all merged `wt/*` branches) | **PASS** (`0` path or actor violations) |
| Python tests | `pytest -q -rs` (offline unit + `-m live` stack + `hilum/**` + `openpacs/**`) | **PASS** (`1,418 passed, 0 failed, 0 skipped`) |
| JS / TS & dist | `openpacs/extension` (`check:dist`), `apps/clinician`, `apps/patient`, `hilum/sdk/ts` | **PASS** (`158 passed, 0 failed`, `check:dist` byte-identical) |
| Playwright E2E | `beat1..beat5`, `wave2_*`, `beat4_agentic_pacs_and_wire`, `replay_fallback` | **PASS** (`22/22` in `live` AND `22/22` in pure offline `replay`) |
| 6 AM live curtain & SIIM | `make preflight` + `.siim-reseed-receipt.json` (post-`02:15 CT` Dec 1) | **PASS** (`AGENT_RUNTIME=native`, `gpt-6.2-sol` live warmed & closed cleanly (`open_threads=0`), `chaos=false`, `audit/verify` `ok: true`, SIIM `OK`; click `Reset` on `Case A` at `T-2 min` per Section 1.2) |
| Secrets | `make scan-secrets` (`gitleaks` git history + working tree) | **PASS** (`0` leaks) |
| PACS width | `/stage` at `1600 x 960` & `1920 x 1080`, `AgentWire` open | **PASS** (`760 px` at `1600x960` / `1,064 px` at `1920x1080` `>= 660 px` floor; OpenPACS cockpit visible) |
