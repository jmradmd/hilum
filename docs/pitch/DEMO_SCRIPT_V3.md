# Demo Script V3: 5:00 Live Run-of-Show + 2:00 Judge Q&A

| | |
| :--- | :--- |
| Speaker | Jake Mandel, MD |
| Venue | RSNA Chicago, Microsoft Teams screen share |
| Surface | One Chrome window `RSNA Demo`, `http://localhost:3100/stage` (`localhost` only so WebCrypto Ed25519 verification is active; never `http://<LAN-IP>`) at >= 1600 x 960 (OpenPACS left, AgentWire center, Clinician + Patient phones right). Never share below 1440 wide. |
| Hard stop | 4:55 scripted + 0:05 buffer = 5:00. Q&A 2:00 follows. |
| Slides | `docs/pitch/SLIDES_OUTLINE_V3.md` (0:00 to 0:55) |
| Cases | `Case A · Maribel` (US DVT), `Case B · Desmond` (CTPA, ED), `Case C · Corinne` (CT, adrenal incidental), `Case D · Leonard` (liver MRI, 3A / 3B) |

> Not FDA-cleared. Research and evaluation use. All demo screens use synthetic charts and identifiers, synthetic phantoms, and public de-identified research imaging (SYNTHETIC DATA).

**Rules on stage**

1. Agent-to-agent messages are live and unscripted. Wording changes every run. **Never read agent text aloud as if it were scripted.** Say the clinical meaning; let the screen show the words.
2. OptionCard labels are model-written. Click by meaning (the option shown in the DO column), not by exact text.
3. Quoted UI labels below (`Stop`, `Send finding`, `Confirm & Notify`, `Sign report`, `Sign anyway`, `Hold in draft`, `Document in Report`, `Insert`, `Reading`, `Between Studies`, `Acknowledge Receipt`, `Sign order`, `Approve`, `Demo ▾`, `Reset`) are fixed controls. Model output is not.
4. Any step stalled > 3 s: keep talking over it. Stalled > 10 s: go to the Fallback Card (Section 5). Never debug live.
5. Spoken lines never use: Copilot, relay, packet, staged, grounded, or raw FHIR resource names.
6. **Run-of-show locks (`G4-6`):** (a) On Beat 3 (`4:41`), use **only** the AgentWire `Log a verbal consultation` button; **never** use OHIF `Send finding > Phone readback` free-text. (b) On Beat 2 (`Case C · Corinne`), select **only** `chemical-shift adrenal MRI without contrast`; **never** click or ask about the pancreatic-cyst MRCP option. (c) On Beat 3 (`4:20`), open `Demo ▾` and click **`Callback 1-3 PM`** (do not use `Available Now`).

---

## 1. Pre-flight (T-30 min to T-0)

### 1.1 Stack and gates (integration owner, staging host)

- [ ] Staging rebuild done: `relay`, `radiologist-agent`, `provider-agent`, `navigator-agent`, `clinician-app`, `viewer` recreated from current `staging`. Role sockets registered for `radiologist-agent`, `provider-agent`, `navigator-agent`, `technologist-agent`.
- [ ] Gates green on the demo commit (verified in the external certification receipt bound to that SHA): `node scripts/ui-lint.mjs` (0), `python3 config/generate_clinical_strings.py --check`, `python3 scripts/check_anti_stub.py`, offline unit pytest, golden-path pytest `tests/pytest` (`-rs`), `make test-js` (`215` tests: `77` extension + `86` clinician + `39` patient + `13` SDK), patient handset browser checks (`5` tests), default Playwright `tests/e2e` (`26/26` covering `beat1` to `beat5`, `wave2_*`, `replay_fallback`, run separately in `Replay` mode and `Live AI` mode), standalone `stage_panic_drills.spec.ts` (`A1`-`A3` under `Replay` mode; `B1` Chaos drill with clean reset to `Live AI`), and `gitleaks`.
- [ ] Clinician phone `Alert -> Acknowledge Receipt -> Action -> Sign order` confirmed to unlock and sign the card-bound order proposal cleanly.
- [ ] Live model confirmed: `curl -s :8110/r/v1/models` shows the intended `selected: true` row (`gpt-6.2-sol`, effort `low`, tier `priority`; or `claude-sonnet-4-6` if the morning flip was not made). When `gpt-6.2-sol` is primary, a failed or stalled call falls back automatically to `gpt-6.1-terra`, then `claude-sonnet-4-6`, within the same call budget, so the badge shows the model actually served. Say what the badge says. With Sonnet selected as primary there is no automatic model fallback; use the Fallback Card.
- [ ] `APP_PROFILE=demo`, `DEMO_SAFE_DIAL=1`, `DEMO_MODE=live`, `AGENT_RUNTIME=native`, `LLM_CHAOS_OFFLINE=0` (`GET :8100/v1/demo/chaos` returns `{"llm_chaos_offline": false}`).
- [ ] Replay fallback rehearsed today: set `AGENT_RUNTIME=replay` (or `DEMO_MODE=replay`) and recreate `relay radiologist-agent provider-agent navigator-agent patient-gateway clinician-app patient-app` (< 15 s); badge reads `REPLAY` across `/stage`, OpenPACS and `:3200`, scripted prompts are entered verbatim (all `26/26` default golden-path scenarios are recorded in `data/replay/manifest.json`: `25` verified replay assets, `23` JSON cassettes + `2` WAV fixtures), and any unrecorded freeform input fails closed as `REPLAY_MISS` rather than being faked.
- [ ] Time-warp alive: `GET :8100/v1/demo/time-warp/<thread_id>` returns 200 (404 means the profile is not `demo`).
- [ ] `:8100/v1/audit/verify` returns `"ok": true`. `:8100/v1/jwks` lists relay, radiologist, ordering-provider, care-navigator and technologist keys.

### 1.2 Thread state

- [ ] Run pre-flight first (`make preflight`), then use `Reset` only when clearing the active `/stage` binding back to an unstarted state (historical relay threads persist in PostgreSQL). Stage case pill on `Case A · Maribel` at curtain.
- [ ] `Case A`: within 60 seconds before Slide 1 (the demo Category 2 timer is `PT3M`, so dispatching within 60 s leaves more than 45 s of margin inside `PT3M` at the 1:14 symptom tap), click the circular Hilum launcher -> `⋯` -> `Send finding` -> `Confirm & Notify` to dispatch the Cat 2 DVT finding. Verify Maribel's enrollment on `:3200` (`Start Urgent Symptom Check` and the above-the-fold Care Companion chat card visible on the portal home), then click the circular Hilum launcher once more to re-collapse the sidebar for the full-width 0:55 opener. **Do not press `Reset` afterward.** Keep Case A in one unbroken arc through the 911 check-in, Dr. Rostova's inbox row selection + `Alert -> Acknowledge Receipt`, and `Report -> Document in Report -> Insert` before clicking `Case B` (re-selecting Case A later clears its active stage binding back to unstarted).
- [ ] `Case B`: no thread open yet. Selecting the `Case B · Desmond` pill loads the unstarted study cleanly (full-width viewport, `Hilum Radiologist Agent` sidebar closed by default). Clicking the circular Hilum launcher, typing `"patient has an acute saddle PE"`, pressing **`Send`** (or **`Enter`**), waiting for **`Confirm Finding Notification`**, and clicking **`Confirm & Notify`** posts the Cat 1 finding (`"Acute bilateral central pulmonary embolism; RV risk stratification advised"`, `FUMPE PAT005`, `RV/LV = 0.89`) and starts the technologist exchange and 60 s timer.
- [ ] Vision prompt `find the pulmonary artery bifurcation` on `Case B` rehearsed 3 times live, landing correctly each time. Automated regression certifies the liver prompts (`scroll to the liver`, `find the focal liver observation`), not this one. If it is not reliable, cut the 1:45 vision line (and optional 1:36 vision step) and give the time to the AgentWire exchange. Never swap in an unrehearsed prompt.
- [ ] `Case C`: report in Draft. Header pill preserves `Reading` across case switches (if starting in `Between Studies`, click `Reading` right after the case pill). The counter starts at 0 with no preset; at 2:54 open `Demo ▾` and click `40`. Patient pane shows `Patient Portal Idle · Clinical team coordinating first`.
- [ ] `Case D` (Category 2 actionable liver MRI): sub-pill on `3A: Known Outside Cancer`. Selecting Case D or switching between `3A` and `3B` clears the active `/stage` binding to unstarted while keeping the viewer mounted, so each variant starts a clean thread only when dispatched (`Hilum launcher -> ⋯ -> Send finding -> Confirm & Notify`). Report in Draft. Pre-copy `Does this patient have any history of cancer or outside oncology reports?` to the clipboard so 3:40 and 4:06 paste instantly.
- [ ] Expect real wall-clock timers on Cat 1 threads (escalation at 60 s, chain exhausted near 3 min). Per-message model and latency badges in AgentWire appear only when `?dev=1` is set (in `?dev=1`, system and staging rows show `Deterministic policy` and LLM agent rows show the served model, e.g. `gpt-6.2-sol`); keep `?dev=1` off on stage and do not comment on internal badges.

### 1.3 Screen and Teams

- Share **Window > RSNA Demo** only, opened strictly at `http://localhost:3100/stage` (`localhost` secure context required for WebCrypto Ed25519 signature verification), at >= 1600 x 960. Never share below 1440 wide: narrower windows cannot keep the cockpit open with both phones. Computer sound off. Do Not Disturb on. Dock hidden.
- AgentWire column open as the 2nd column (or expanded via the bottom Coordination Feed pill), displaying all coordination messages directly. Confirm the OpenPACS iframe is >= 660 px wide, the right **`Hilum Radiologist Agent`** sidebar starts closed by default (full-width study viewport) and expands via the circular Hilum launcher (`#openpacs-input` + `Send` at the top of the drawer), and the Clinician, AgentWire, and Case A Patient controls are cleanly accessible above the fold (`scrollTop === 0`).
- Top bar on `/stage` shows the `Harness Wizard` button, opening the full-viewport `Hilum | Role-Harness Wizard` page overlay (`Back to Live Stage`, numbered `25`-role directory + `+ Create Custom Role Harness`, `01 Model backend` / `02 Capabilities, tools & APIs` / `03 Escalation & handoff` workbench, and `#0F172A` `Enforced on the Hilum Wire` rail with live `harness.yaml`). Leave it closed at curtain; open it in Q&A for role or harness questions. Clicking `Back to Live Stage` is non-destructive: every pane stays mounted underneath.
- The `Hilum Radiologist Agent` sidebar is default-closed on case load so the study viewport opens full-width; click the circular Hilum launcher to open the sidebar. Warm-up or Q&A prompt: `open right popliteal vein images` opens the 104-frame `RIGHT POPLITEAL VEIN, COMPRESSION` cine.
- One tab away: slides, `:8100/v1/audit/verify`, `:8100/v1/jwks`, uncut backup clip of this build.

---

## 2. Opener (0:00 to 0:55)

Run `SLIDES_OUTLINE_V3.md` Slides 1 to 5 verbatim. On Slide 5's last word, switch to the `:3100/stage` tab.

---

## 3. Live run-of-show (0:55 to 4:55)

### Beat 1 (0:55 to 2:15): Live multimodal agentic PACS + acute loop

| Time | SAY | DO (click-by-click) | Expect on screen |
| :--- | :--- | :--- | :--- |
| 0:55 | "Maribel. Synthetic, 68, five days after a knee replacement. Outpatient leg ultrasound." | Start on `Case A · Maribel` (stay on Case A through 1:35; do not re-click the Case A pill). Click the circular Hilum launcher to expand **`Hilum Radiologist Agent`**, then click `#openpacs-input`. | Full-width dark PACS canvas on load (`Hilum Radiologist Agent` sidebar default-closed); clicking the launcher expands the chat composer cleanly. |
| 1:00 | "I just talk to the viewer." | Type `open the right great saphenous vein`, click `Send`. | Step line "Planning viewer action...", then Series 2 `RIGHT GREAT SAPHENOUS JUNCTION, COMPRESSION` loads. Served model + latency badge. |
| 1:05 | "Now scroll it for me." | Type `go and scroll through that series`, click `Send`. | Cine plays at ~19 fps, showing `"Playing cine (frame X/100)"` next to the `Stop` control. |
| 1:10 | "Real cine. One click undoes the whole thing." | After 2 to 3 s of playback, click `Stop`, then click `Undo` once (do not wait for all 100 frames). | Exact pre-scroll frame and window restored. |
| 1:14 | "Now Maribel, at home, reports chest pain." | Stay on Case A. On `:3200` tap `Start Urgent Symptom Check`, then tap `Chest pain` (triggers immediately; no separate submit click). | `"Call 911 now"` `.emergency` card inserts locally into the DOM in under 10 ms (visibility asserted separately; a separate tap on `"Show / Read to 911 Dispatcher"` opens the non-diagnostic EMS summary card). "Your care team has been alerted." Assistant pauses. Cat 1 escalation arrives on the clinician phone. |
| 1:21 | "Her phone inserts the local Call 911 alert in under ten milliseconds, with no model anywhere in that path. Dr. Rostova acknowledges the fresh Category 1 alert." | Clinician phone (`:3100`): click **Maribel's row in Clinician Inbox**, open **`Alert`** tab, and click **`Acknowledge Receipt`** as Dr. Elena Rostova, MD. | Fresh Category 1 finding acknowledged under named MD credential; verification ID recorded. |
| 1:28 | "And the communication note I'd normally spend minutes writing: verified against the signed acknowledgment, one confirmation." | OpenPACS **`Report`** tab > click **`Document in Report`**, then click **`Insert`** within 30 s to confirm (if not refreshed yet, click `Assistant` then `Report`). | Verified, timestamped communication line inserted into the report (named MD acknowledgment, time, verification ID, 911 instruction issued). Not a chat log. |
| 1:36 | "Desmond. CT angiogram in the ED." | Switch once to `Case B · Desmond` (loads unstarted study cleanly). Click the circular Hilum launcher, type `patient has an acute saddle PE`, press **`Send`** (or **`Enter`**), wait for **`Confirm Finding Notification`**, then click **`Confirm & Notify`**. Optionally type `find the pulmonary artery bifurcation`, click `Send`. | Cat 1 finding posted on human confirmation; technologist exchange and 60 s timer start. Optional vision pass: "Sampling N slices...", then "Refining slices around candidate C0x...", 56 px tile strip, viewer jumps to `Candidate region at slice N, for radiologist review`. |
| 1:45 | "It actually looks at pixels: a coarse pass, a fine pass, then a jump to a verified slice. Navigation only. I do the reading." | Hands off. | Tile strip visible. |
| 1:52 | "I confirmed and dispatched this critical finding. Before anyone picks up a phone, my agent already asked the technologist's agent one question: is he still here?" | No sidebar send. Point to the live `Rad <-> Tech` rows directly in AgentWire. | Live exchange already on screen in AgentWire. Technologist-agent answers from the chart: still in ED CT Bay 2, IV in place. Verified lock on each message. |
| 2:01 | "Still in CT Bay 2. Live, unscripted, signed, and checked against his chart." | Hands off. | Rad-agent options include holding him in the bay while paging the covering ED physician. |
| 2:05 | "Simulated ten-minute milestone, no acknowledgment." | Open **`Demo ▾`** > click **`+10m`** (simulated milestone). | Escalation card with 3 OptionCards: wait 5 more minutes / escalate to covering provider / institution-approved check-in. |
| 2:10 | "Three clarified options. One click." | Click the **escalate to covering provider** option. | Handoff approval request posts; AgentWire logs the human answer. |

### Beat 2 (2:15 to 3:40): Incidentals, `Case C · Corinne`

| Time | SAY | DO (click-by-click) | Expect on screen |
| :--- | :--- | :--- | :--- |
| 2:15 | "Corinne. CT for something else. Indeterminate right adrenal nodule: exactly the finding that gets lost." | Case pill `Case C · Corinne` (confirm header pill reads `Reading`; click it if in `Between Studies`). | Patient pane: `Patient Portal Idle · Clinical team coordinating first`. Pill `Reading`. Study loads unstarted until the report is signed. |
| 2:22 | "I sign. Her doctor gets a follow-up card without opening my report." | Click the circular Hilum launcher > `Report` tab > `Sign report` (click `Sign anyway` if prompted). | Report `Signed`; clinician phone receives the incidental follow-up card (48 h awareness target). |
| 2:29 | "Dr. Rostova isn't sure which exam. Normally that's a page and phone tag. Instead, one tap." | Clinician phone: open Corinne's case > **`Action`** tab > tap the **Not sure which protocol** consult button (check with Radiology). | Live `Rad <-> Provider` exchange appears in AgentWire. |
| 2:36 | "The agents work it out in the background: iohexol allergy, eGFR 54, mild claustrophobia but she tolerated MRI in 2024, maternal family history, no genetic testing yet. Every fact cited to her chart." | Hands off. Point at the cited chart chips as they arrive. | Live provider-agent to radiologist-agent exchange with chart citations. Background-exchange counter increments. No popup on PACS. |
| 2:54 | "Meanwhile I keep reading. Nothing interrupts me." | Open **`Demo ▾`** > click **`40`**, then click **`Between Studies`**. | Header counter reads `40 read · {M} handled`. Banner shows `"While you read 40 cases, your agent completed {M} exchanges"` with the 1-click decision prompt. |
| 3:02 | "Forty cases, zero phone calls. Read the number on screen for exchanges." *(say the actual `{M}`)* | Hands off. | Protocol card: 3 bullets + 3 buttons. |
| 3:07 | "Three bullets, three buttons. Non-contrast chemical-shift MRI, open bore. Two seconds." | Click the **chemical-shift adrenal MRI without contrast** option (never select the pancreatic-cyst MRCP option on Corinne). | Rad choice posts as a human answer. |
| 3:14 | "Back to her doctor: Dr. Rostova acknowledges and signs that exact order." | Clinician phone: open **`Alert`** tab > click **`Acknowledge Receipt`**, then switch to **`Action`** tab > click **`Sign order`** (`Sign order` stays disabled until acknowledged). | Signed order for the chosen protocol only (no extra orders). |
| 3:20 | "The scheduler's agent is already on it: an open-bore slot pre-offered, prior auth prepped for staff sign-off." | Point to the new scheduling card in AgentWire. | Scheduling and prior-auth readiness card from `navigator-agent`: open-bore MRI slot, prior-auth readiness for staff sign-off. |
| 3:30 | "And a roadmap: consolidating same-day follow-ups into fewer visits. Each hospital picks an illustrative institutional policy preset. The patient portal stays quiet until the clinical team is ready." | Point at `Future Optimization Roadmap: Same-Day Scan Consolidation`; open **`Demo ▾`** to show the illustrative institutional policy preset selector (`ACR Default (Referrer Receipt)`, `Dual-Notice Safety-Net (Illustrative)`, `Referrer-Led Follow-Up (Illustrative)`). | Preset selector labeled as illustrative institutional policy presets. Patient pane still idle. |

### Beat 3 (3:40 to 4:55): Cancer, `Case D · Leonard` (3A vs 3B)

| Time | SAY | DO (click-by-click) | Expect on screen |
| :--- | :--- | :--- | :--- |
| 3:40 | "Leonard. Liver MRI, hepatic lesions. First question every radiologist asks: does he already have cancer?" | Case pill `Case D · Leonard`, sub-pill `3A: Known Outside Cancer`. Click the circular Hilum launcher -> `⋯` -> `Send finding` -> `Confirm & Notify`, then paste `Does this patient have any history of cancer or outside oncology reports?` and click `Send`. | Fresh `3A` thread opens on confirmation; PACS Assistant answers from the outside oncology report with citations. |
| 3:52 | "Outside oncology report: known metastatic disease, stable baseline liver lesions, already discussed with him. No panic call." | Hands off. | 1-click actions: insert outside comparison / notify oncologist if progression / `Request patient summary approval`. |
| 3:58 | "One click requests a plain-language summary. His clinician approves it for release, while the patient portal stays idle until he's enrolled." | Click **Request patient summary approval** (the patient-summary action). In AgentWire (or Clinician phone), click `Approve`. | Version-bound `disclosure` approval (`subject_hash` verified). Patient pane stays idle with note: `Summary approved by the care team. No patient is enrolled on this case yet.` |
| 4:06 | "Same images. Now flip it: no cancer history." | Click sub-pill `3B: First-Time Cancer` (clears active stage binding to unstarted while keeping the viewer mounted). Open the circular Hilum launcher if closed -> `⋯` -> `Send finding` -> `Confirm & Notify` (verify a fresh `3B` thread is active), then paste the same pre-copied question and click `Send`. | Fresh `3B` thread opens without `3A` outside-oncology messages; answer states no prior malignancy diagnosis (prior study had an indeterminate hepatic observation under surveillance). |
| 4:15 | "A first cancer should never land raw in the portal. Hold in draft while we reach his doctor." | Click `Hold in draft`. | Neutral draft-hold badge (`"Held in draft"`, awaiting clinician contact). `Sign report` disabled while held. |
| 4:20 | "Simulated three-hour milestone, a stack of cases later." | Open **`Demo ▾`** > click **`Callback 1-3 PM`** (simulated `+3h` referrer response; do not click `Available Now`). | Callback Reminder Card: Dr. Elena Rostova, MD · 555-0198 · Leonard · SYN-MRN-000004 · 1:00-3:00 PM CT · 2-line clinical summary. |
| 4:25 | "His doctor wants a callback between one and three. Everything on one card: name, direct line, MRN, window, two-line summary." | Hands off. | |
| 4:33 | "End of day, I sign. I talked to Dr. Rostova in the hallway and forgot to document it." | Click `Hold in draft` again to release the hold. Report tab > `Sign report`, then click `Sign anyway` (click `Between Studies` if AgentWire is still buffering in `Reading` mode). | Report `Signed`. Missing-outreach safety-net card appears in AgentWire (`Contact the ordering clinician` / `Log a verbal consultation`). |
| 4:41 | "The safety net catches it. Log the verbal consult, then one confirmation." | In AgentWire click **`Log a verbal consultation`** only (never use OHIF `Send finding > Phone readback` free-text), then on the OpenPACS `Report` tab (click `Assistant` then `Report` if not refreshed yet) click `Document in Report`, then click `Insert` within 30 s to confirm. | Verified human `result_communicated` status (non-closing; thread stays open). Report `Addendum`: `Findings discussed directly with ...` with timestamp and verification ID. |
| 4:48 | "Agents gather context. Humans decide. Open, signed, any vendor. Thank you." | Hands off. | Stop by 4:55. |

**0:05 buffer (4:55 to 5:00):** silence, or "Happy to take questions."

---

## 4. Spoken word budget

| Segment | Window | Seconds | Spoken words (exact) |
| :--- | :--- | ---: | ---: |
| Opener | 0:00 to 0:55 | 55 | 140 |
| Beat 1 | 0:55 to 2:15 | 80 | 160 |
| Beat 2 | 2:15 to 3:40 | 85 | 163 |
| Beat 3 | 3:40 to 4:55 | 75 | 148 |

Each beat leaves 20 to 30 s of silence for live model latency. Pre-committed cut order if the clock tightens at 1:35 or 3:30: first cut Beat 1 1:45 line (and the optional 1:36 Case B vision step if behind 1:36); second cut Beat 2 3:30 roadmap line; third cut Beat 3 3:58 summary-approval step (mention it in Q&A instead).

---

## 5. Fallback Card

| Tier | Trigger | Action | Say |
| :--- | :--- | :--- | :--- |
| 1. Wait | A live agent turn is quiet for 3 to 10 s | Keep talking over it with the next SAY line. | "The agents are checking the chart." |
| 2. Replay swap | Model or venue network stalls > 10 s | Integration owner sets `AGENT_RUNTIME=replay` (or `DEMO_MODE=replay`) and runs `docker compose -f docker-compose.yml -f docker-compose.v2.yml --env-file .env --profile wave2 up -d --force-recreate relay radiologist-agent provider-agent navigator-agent patient-gateway clinician-app patient-app` (< 15 s). Badge reads `REPLAY` on `/stage`, OpenPACS, and `:3200`. Enter scripted prompts verbatim (all `26/26` default golden-path scenarios are recorded: `25` verified replay assets); any unrecorded freeform input fails closed as `REPLAY_MISS`, never faked. Signing, audit chain, chart checks, timers, and the 911 rail stay live. | "Same wire, recorded agent turns from this build. The model is swappable." |
| 3. Uncut clip | Teams, stack or browser failure | Switch to the backup clip tab, seek to the current beat, keep the same SAY lines. | "Here's the uncut run from this build." |

**Specific recoveries**

| Symptom | Fix |
| :--- | :--- |
| Vision jump fails or returns degraded | Say "Navigation only, and it fails honestly." Move to the AgentWire check. Never fake a jump. |
| OpenPACS sidebar collapsed | Window is too narrow for AgentWire as a column. Close AgentWire to the drawer (unread badge stays visible), then press `Reset` so the PACS sidebar resizes (the cockpit layout is fixed at iframe load). **Warning:** `Reset` clears the active `/stage` binding back to unstarted, so re-dispatch the active case finding (`Hilum launcher -> ⋯ -> Send finding -> Confirm & Notify`, or `Report -> Sign report` on Case C) before continuing. |
| `Document in Report` slow to appear after ack/consult | Click the `Assistant` tab and then back to `Report` in OpenPACS to trigger an immediate thread refresh without waiting for the 10 s poll. |
| `Demo ▾` `+10m` / `Callback 1-3 PM` / `+24h` returns nothing | Time-warp milestones are idempotent per `(thread_id, milestone, outcome_hint)` (simulated milestone journal; real escalation timers run in PostgreSQL). If 404, skip the simulated milestone step and describe it. |
| Patient pane shows a DOB prompt on Case A | Enter `1958-03-14`. |
| Beat 2 counter shows a different `{M}` | Say the number on screen. Never say "10" unless the screen says 10. |
| Navigator card missing after `Sign order` | Confirm Dr. Rostova clicked `Alert -> Acknowledge Receipt` first; otherwise say "the scheduler's agent picks it up from the signed order" and move to Beat 3. |

---

## 6. Judge Q&A cheat-sheet (2:00)

Answer in about 25 s each (55 to 70 words). Use proof bullets only on follow-up.

**Bridge line (anything off-topic):** "Short answer: the hospital owns the rules, and the wire enforces them. I can show you the endpoint."

### Q1. "Why won't Epic or Visage just crush this?"

> "Epic will build a great agent for Epic. But one patient's care crosses Visage, Nuance, an Orthanc archive at a partner site, and the outside oncologist. No single vendor's agent coordinates all of that natively. Hilum is the neutral wire, Apache 2.0, like DICOM and FHIR. It runs on free Orthanc and OHIF with small local models, so a district hospital gets the same safety rails as an academic center."

- Proof: one wire, separate Ed25519 keys per role (`:8100/v1/jwks`); roles register through `POST /v1/directory/agents`; frozen protocol `contract_version: "1.1.0"`.
- Proof: local-model path (`DEMO_MODE=local`: Ollama, vLLM, MLX) and PHI egress default `ollama,vllm,mlx` (an allowlist of provider names with local-host checks on local providers; base URLs are operator configuration).

### Q2. "If every message is Ed25519-signed, why still write a line into the report?"

> "Because the signed report is still the legal record. Standard of care and medicolegal review look for the communication line in the report, not in a cryptographic audit chain. So we do both: every message is signed and audit-chained, and the critical-result communication line comes straight from the verified acknowledgment, confirmed in two clicks: Document in Report, then Insert. Who, when, how, verification ID. Never a chat log. As agent signatures mature through regulatory pathways, that line can shrink."

- Proof: report line is rendered from frozen templates (`joint_commission_report_template`, `communication_timeline_template`, `verbal_consult_report_template`) and verified before insert; post-sign inserts become a human-confirmed `Addendum`.
- Proof: `GET :8100/v1/audit/verify` walks the append-only SHA-256 chain.

### Q3. "Does the AI diagnose anything?"

> "No. Communication and coordination only. Agents gather context: priors, labs, allergies, where the patient is. Then they package two or three options for a human. I read and diagnose. Clinicians sign orders. Nothing reaches a patient without clinician approval. The 911 rail is deterministic: under ten milliseconds, on the phone, no model in the path, and it works with AI switched off. Vision only navigates: 'candidate region, for radiologist review.'"

- Proof: agents hold no signing key; `ClinicalGroundingGate` re-reads cited FHIR records and validates imaging references (including peer-vouched references from a verified radiologist envelope), failing closed before signing.
- Proof: patient disclosure requires a human `disclosure` approval bound to the exact text version; agents cannot finalize orders.
- Not FDA-cleared. Research and evaluation use.

### Q4. "What if conference Wi-Fi or the model API dies mid-demo?"

> "Two layers. First, if a model stalls, the agent falls back to a backup model, then another vendor's, automatically. Second, one switch to replay: in under fifteen seconds the scripted agent turns come from recorded cassettes of this exact build, and the badge says REPLAY, while any unrecorded freeform prompt refuses honestly instead of faking an answer. Everything safety-critical stays live: signing, the audit chain, chart verification, timers, and the 911 rail, which never needed a model."

- Proof: either `DEMO_MODE=replay` or `AGENT_RUNTIME=replay` puts the LLM router in replay mode (`AGENT_RUNTIME=replay` wins over `DEMO_MODE`). Before replay is even needed, when `gpt-6.2-sol` is primary, a failed or stalled call already falls back to `gpt-6.1-terra`, then `claude-sonnet-4-6`, within the same call budget.
- Proof: `LLM_CHAOS_OFFLINE=1` displays the honest AI offline deterministic badge; it never fakes a model answer.
