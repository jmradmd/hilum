# Morning Brief and Holes: Hilum V0.3 (Tuesday)

**For:** Jake M., Dr. Liz Hecht, Keith Hentel, Jacob Kazam
**From:** `opus-55-pitch-qa` (draft 2026-11-30 23:30 CT); live latencies filled by `chief-carbon` from Wave D
**Read time:** 4 minutes. Five items need a 1-minute human clinical sign-off (Section 4).

> Not FDA-cleared — research and evaluation use. All data SYNTHETIC.

---

## 1. Bottom line

| Area | Status |
| :--- | :--- |
| Pitch | `docs/pitch/SLIDES_OUTLINE_V3.md` (5 slides, 55 s) and `docs/pitch/DEMO_SCRIPT_V3.md` (5:00 run-of-show + 2:00 Q&A) on `wt/w2-pitch`. |
| Live model tonight | `claude-sonnet-4-6` (Anthropic), live, non-replay. See Section 2. |
| Gate receipts | `{{WAVE_D: ui-lint / clinical-strings --check / anti-stub / allowed-paths / pytest / Playwright beat1-4 / gitleaks}}` |
| Decision needed before rehearsal | Which model goes on stage (Section 3), plus the 5 sign-offs (Section 4). |

---

## 2. Live model status and measured latency

**Observed at 23:25 CT (read-only checks, no model calls):**

- Running `radiologist-agent`, `provider-agent`, `navigator-agent` containers: `LIVE_LLM_PROVIDER=anthropic`, `LIVE_LLM_MODEL=claude-sonnet-4-6`, `LLM_SERVICE_TIER=default`, `AGENT_RUNTIME=native`, `DEMO_MODE=live`, `LLM_CHAOS_OFFLINE=0`, OpenAI key empty inside the containers. `GET :8110/r/v1/models` reports served `claude-sonnet-4-6`, tier `standard`, `from_replay: false`.
- **Drift to resolve:** `wt-staging/.env` on disk was changed after those containers started. It now has `OPENAI_API_KEY` populated and `LIVE_LLM_PROVIDER=openai`, `LIVE_LLM_MODEL=gpt-6.2-sol`, `LLM_REASONING_EFFORT=low`, `LLM_SERVICE_TIER=priority`. **The Wave D container recreate will therefore come up on `gpt-6.2-sol`, not Sonnet**, unless `.env` is reverted. Record which model Wave D actually measured.

**Measured latencies (fill from Wave D; p50 / p95 over >= 5 live runs each):**

| Path | Model served | p50 | p95 | Budget |
| :--- | :--- | ---: | ---: | ---: |
| PACS typed command, 1 turn (`open the right great saphenous vein`) | `{{model}}` | `{{ms}}` | `{{ms}}` | 15,000 per call |
| PACS pixel vision, coarse + dense (`find the focal liver observation`) | `{{model}}` | `{{ms}}` | `{{ms}}` | 25,000 per turn |
| A2A `Rad <-> Tech` location check (Case B) | `{{model}}` | `{{ms}}` | `{{ms}}` | n/a |
| A2A `Provider <-> Rad` protocol consult (Case C) | `{{model}}` | `{{ms}}` | `{{ms}}` | n/a |
| A2A `Provider <-> Scheduler` slot + prior-auth card (Case C) | `{{model}}` | `{{ms}}` | `{{ms}}` | n/a |
| Chart Q&A Imaging preset (`beat2`) | `{{model}}` | `{{ms}}` | `{{ms}}` | 14,000 |
| 911 red-flag render (deterministic, no model) | none | `{{ms}}` | `{{ms}}` | < 10 |

Source for each row: the served `{provider, model, service_tier, latency_ms}` badge (PACS) or the AgentWire `{model} · {latency_ms}ms` label, cross-checked against `agent_traces`.

---

## 3. Flip to `gpt-6.2-sol` Low Effort Fast Mode (zero code changes)

Requires `OPENAI_API_KEY` in `wt-staging/.env` (present as of 23:25 CT). Run from `wt-staging`:

```bash
grep -q '^OPENAI_API_KEY=.' .env && echo "OpenAI key present" || echo "STOP: add OPENAI_API_KEY to .env first"
sed -i '' -E 's/^LIVE_LLM_PROVIDER=.*/LIVE_LLM_PROVIDER=openai/; s/^LIVE_LLM_MODEL=.*/LIVE_LLM_MODEL=gpt-6.2-sol/; s/^LLM_REASONING_EFFORT=.*/LLM_REASONING_EFFORT=low/; s/^LLM_SERVICE_TIER=.*/LLM_SERVICE_TIER=priority/' .env
docker compose -f docker-compose.yml -f docker-compose.v2.yml --env-file .env up -d --force-recreate radiologist-agent provider-agent navigator-agent
```

Verify: `curl -s :8110/r/v1/models` shows `openai / gpt-6.2-sol` with `selected: true`, `reasoning_effort: low`, `requested_service_tier: priority`. On an HTTP 400 the adapter retries once on tier `default` and/or without `reasoning_effort`. Since staging `b5122c1` (#221), a failed or stalled Sol call also falls back inside the same turn budget to `gpt-6.1-terra` (effort `low`; `medium` when images are attached), then `claude-sonnet-4-6` (needs `ANTHROPIC_API_KEY` and `anthropic` in `OPENPACS_PHI_EGRESS_ALLOW`), each only if >= 1.5 s remain. The badge shows the model actually served; Wave D latencies must record it per row.

**Roll back to Sonnet (same shape):** replace line 2 with `sed -i '' -E 's/^LIVE_LLM_PROVIDER=.*/LIVE_LLM_PROVIDER=anthropic/; s/^LIVE_LLM_MODEL=.*/LIVE_LLM_MODEL=claude-sonnet-4-6/' .env`, then rerun line 3.

**Offline fallback:** `DEMO_MODE=replay` or `AGENT_RUNTIME=replay` (since #221 the router honors it and it wins over `DEMO_MODE`) + the same recreate. Keep `AGENT_RUNTIME=native` otherwise, or the stage silently runs on cassettes.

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

## 6. Holes to watch at rehearsal

| # | Hole | Impact on stage | Owner / status |
| ---: | :--- | :--- | :--- |
| 1 | `.env` vs running containers model drift (Section 2) | Wrong model badge vs what Jake says | `chief-carbon`: decide, then recreate. `{{WAVE_D}}` |
| 2 | Time-warp has no dedupe; relay does not auto-cancel `+5m_snooze` when the referrer answers | Double click = two reminders | Script says click once. `{{WAVE_D}}` |
| 3 | Cat 1 demo timers run on the wall clock (escalate at 60 s, chain ends near 3 min) | `Deterministic policy` escalation rows appear mid-Beat 1 | Expected; script tells Jake not to comment |
| 4 | Scenario 2: `order_signed` closes the Cat 3 thread; navigator card must commit before it | Scheduler card missing after `Sign Order` | Wave B/C sequencing. `{{WAVE_D: beat4 receipt}}` |
| 5 | 3A citations: variant is never in HAPI; verifier must resolve it from the variant file | 3A answer fails the gate when HAPI is up | `{{WAVE_D: 3A receipt}}` |
| 6 | Beat 1 vision prompt on Case B CTPA is not in the certified set | Vision step may miss | Script: rehearse 3x or cut |
| 7 | `AGENT_RUNTIME=replay` now overrides `DEMO_MODE=live` (#221) | A stale `AGENT_RUNTIME=replay` in `.env` silently puts the stage on cassettes | Confirm `AGENT_RUNTIME=native` and badge not `REPLAY` at T-5 min |
| 8 | Patient pane must stay inert on B/C/D (no patient participant enrolled) | Background patient requests on screen | `{{WAVE_D: stage receipt}}` |
| 9 | Sol -> Terra -> Sonnet fallback (#221) can serve a different model mid-demo | Badge vs spoken model mismatch | Script: say what the badge says |

---

## 7. Gate receipts (`chief-carbon` fills from Wave D)

| Gate | Command | Result |
| :--- | :--- | :--- |
| UI lint | `node scripts/ui-lint.mjs` | `{{0 violations?}}` |
| Clinical strings | `python3 config/generate_clinical_strings.py --check` | `{{}}` |
| Anti-stub | `python3 scripts/check_anti_stub.py` | `{{}}` |
| Allowed paths | `python3 scripts/check_allowed_paths.py` (per merged branch) | `{{}}` |
| pytest | `tests/pytest`, `hilum/**`, `openpacs/**` | `{{passed / failed}}` |
| Playwright | `beat1`, `beat2`, `beat3`, `beat4_agentic_pacs_and_wire` | `{{}}` |
| Secrets | `gitleaks` | `{{0 leaks?}}` |
| PACS width | `/stage` at 1600 x 960, AgentWire open | `{{iframe px; sidebar visible?}}` |
