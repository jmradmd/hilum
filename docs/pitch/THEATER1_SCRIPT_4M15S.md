# Theater 1 Stage Script (Legacy Single-Case Reference: 4:15 + 0:45 buffer)

> **Superseded for the V0.3 finals presentation by [`DEMO_SCRIPT_V3.md`](DEMO_SCRIPT_V3.md) (`5:00` multi-scenario `/stage` run-of-show + `2:00` Judge Q&A) and [`SLIDES_OUTLINE_V3.md`](SLIDES_OUTLINE_V3.md) (`0:55` 5-slide opener).** Retained as the `v0.2.0` single-patient (`Case A · Maribel`) `4:15` reference walkthrough.

| | |
| :--- | :--- |
| Speaker | Jake Mandel, MD |
| Venue | RSNA Chicago, Theater 1, Microsoft Teams screen share |
| Build | `v0.3.0` build (`main` / `staging`) on top of the `v0.1.0` starter and `v0.2.0` milestone (repo: https://github.com/jmradmd/hilum, diff `compare/v0.1.0...v0.3.0`). |
| Story | One synthetic patient, one accession: Maribel SYNTHETIC-CASEA, `SYN-ACC-A001` |
| Hard stop | 4:15 scripted + 0:45 buffer = 5:00 |

> Not FDA-cleared. Research and evaluation use. All demo screens use synthetic charts and identifiers, synthetic phantoms, and public de-identified research imaging (SYNTHETIC DATA).

**Rules on stage**

1. Say only the lines in the SAY column. Quoted lines that also appear on screen are frozen copy from `apps/shared/clinical-strings.ts`; read them exactly.
2. One story arc. Case D (Whisper ASR + 1-click Undo) is held for the Beat 5 closer and Q&A. Do not open it mid-demo.
3. If any step stalls for more than 3 seconds, go to the Fallback Card (Section 4). Never debug live.

---

## 1. Pre-flight checklist (T-30 min to T-0)

### 1.1 Stack (integration owner, staging host only)

- [ ] Stack is started by the integration owner on the dedicated staging host via `COMPOSE_PROFILES=wave2 make up-v2` (or `make env && docker compose -f docker-compose.yml -f docker-compose.v2.yml --env-file .env --profile wave2 up -d --wait`).
- [ ] 13/13 containers healthy (Wave 2 profile active). `make smoke` prints `SMOKE PASS`, and `make siim-check` prints `SIIM: OK`.
- [ ] Environment: `APP_PROFILE=demo`, `DEMO_SAFE_DIAL=1` (the patient app refuses to start with `DEMO_SAFE_DIAL=1` outside `APP_PROFILE=demo`), `DEMO_MODE=live`, `LLM_CHAOS_OFFLINE=0` at curtain.
- [ ] `PUBLIC_PATIENT_BASE_URL` points at a host a phone on the venue network can reach, so the QR (`PUBLIC_PATIENT_BASE_URL/l/<token>`) actually scans.
- [ ] PHI egress: `.env.example`, `scripts/gen_env.py`, and `hilum/llm/egress.py` all default `OPENPACS_PHI_EGRESS_ALLOW=ollama,vllm,mlx`, blocking cloud providers unless an operator explicitly opts a cloud provider in (no automatic cloud egress opt-in). Confirm `DEMO_MODE=replay` (primary offline fallback, zero GPU/Ollama warm requirement) is tested and ready (<15 s switch); `DEMO_MODE=local` (Ollama/vLLM/MLX) is optional.
- [ ] `/stage` switcher is on `Case A · Maribel` (not Case B, C or D) before curtain.
- [ ] Fresh run thread for `SYN-ACC-A001`. On a repeat run, confirm the Level 0 Case dropdown selects the active run thread.
- [ ] WintEHR `:3400` loads Maribel; HAPI `:8888/fhir` answers.
- [ ] `http://127.0.0.1:8100/v1/audit/verify` returns `"ok": true` (baseline before curtain).
- [ ] `http://127.0.0.1:8100/v1/jwks` lists the relay key plus the radiologist, ordering-provider, and care-navigator agent keys.
- [ ] Every Wave 2 item named in the Beat 5 closer was exercised on staging today. Cut any item that was not.
- [ ] Diff link: `v0.3.0` is tagged and pushed before curtain so `https://github.com/jmradmd/hilum/compare/v0.1.0...v0.3.0` resolves cleanly (if not yet pushed, say "the Chicago diff from v0.1.0" and show `compare/v0.1.0...main`).
- [ ] Uncut backup clip of the full 5-beat run is open one tab away and plays from 0:00.

### 1.2 Screen: one "RSNA Demo" window

- Chrome, one window, named `RSNA Demo` (Window > Name Window), at least 1600 px wide (the Playwright 5-beat suite runs at 1600 x 960).
- **Left pane, `:3000` OpenPACS:** OHIF v3 on `SYN-ACC-A001`. The 420 px dark-slate `Hilum Radiologist Agent` sidebar starts closed by default (full-width viewport) and expands via the circular Hilum launcher. Inside the sidebar: `Assistant`, `Report`, and `Send finding` (reached via the `⋯` menu in embedded `/stage` view, or as a direct tab in standalone `:3000`), with the Chaos toggle reading "Chaos off".
- **Center pane, `:3100` Clinician Inbox:** daylight theme (`#F8F9FA`, `#FFFFFF`, `#1D4ED8`). Maribel's case open on the **Alert** tab. The case tabs run **Alert → Assistant → Action**: Alert holds the finding card, timer and Acknowledge Receipt; Assistant holds the Medication and Imaging presets and the agent trace drawer (closed); Action holds the ED instruction and order approvals.
- **Right pane, `:3200` patient app:** mobile width, on the signed-in Patient Care Portal home ("Hi, Maribel") with the red "Start Urgent Symptom Check" button. This 1-tap portal path opens the active check-in with no DOB prompt. A scanned SMS/QR link (`/l/<token>`) is the unsigned-in path and asks for date of birth first. QR visible under the OpenPACS "Patient check-in link".
- **One tab away, same window:** WintEHR `:3400`, HAPI `:8888/fhir` readback, `:8100/v1/audit/verify`, `:8100/v1/jwks`, GitHub compare page, uncut backup clip.
- Browser zoom pre-tested so the Report tab sentence stays readable after Teams compression.

### 1.3 Teams share

- Share **Window > RSNA Demo**, not the full screen, so notifications, chat and mail cannot leak.
- "Include computer sound": off. Nothing on stage plays audio.
- Do Not Disturb on. Dock hidden. Second display holds this script and the Fallback Card only.
- Zero venue-mic risk: the demo needs no external mic or webcam, and Whisper ASR is not used live on stage. Speak into the venue's own mic only.
- At T-5 min, the Teams producer confirms all 3 panes are visible and the `:3200` pane is legible.

### 1.4 Ready state at T-0

| Pane | Must show |
| :--- | :--- |
| `:3000` | `SYN-ACC-A001` compression clip loaded (full-width viewport, Hilum sidebar closed by default; click the circular Hilum launcher to open `Send finding`), "Chaos off" |
| `:3100` | Maribel case on the Alert tab (Assistant presets one tap away), SYNTHETIC DATA badge |
| `:3200` | Portal home with "Start Urgent Symptom Check", SYNTHETIC DATA badge |

---

## 2. Word-for-word script (0:00 to 4:15)

Pace target: about 150 spoken words per minute, with deliberate silence while the screen works.

### Beat 1 (0:00 to 0:35): Thesis + Maribel

| Time | SAY | DO / on screen |
| :--- | :--- | :--- |
| 0:00 | "DICOM made medical imaging scanner-agnostic. FHIR made medical records EMR-agnostic. Hilum makes clinical AI app-agnostic, LLM-agnostic, and institution-agnostic: an open-source, extensible-role protocol for role-specific clinical AI agents, and OpenPACS is the working proof across Orthanc/OHIF, WintEHR, SIIM, and a real patient phone." | Hands off. All 3 panes visible. Eyes on the room. |
| 0:16 | "Meet Maribel. Synthetic patient, 68, at home, five days after a right total knee replacement." | Cursor rests on the `:3000` patient banner. |
| 0:22 | "Her outpatient ultrasound shows an acute right popliteal DVT. Her blood thinner was stopped on day two for a surgical hematoma." | Point to the right popliteal compression clip in OHIF (`SYN-ACC-A001`). |
| 0:30 | "One patient. Three screens. Watch the loop close." | Sweep cursor left to right across the 3 panes. |

### Beat 2 (0:35 to 1:45): Category 2 dispatch + live judge-choice A2A

| Time | SAY | DO / on screen |
| :--- | :--- | :--- |
| 0:35 | "Dr. Marcus Chen, the radiologist, sends a Category 2 finding from inside the viewer." | Click the circular Hilum launcher > `⋯` -> `Send finding` (or `Send finding` tab in standalone `:3000`) > Category 2 > `Confirm & Notify`. |
| 0:42 | "It lands in front of the ordering provider, Dr. Elena Rostova, with an acknowledgment timer already running." | `:3100` Alert tab: finding card appears with timer. |
| 0:50 | "Judges, your call. Medication or imaging?" | `:3100`: switch to the Assistant tab. Pause up to 4 s. If no answer, choose Imaging. |

**Branch M: "Medication"** *(follow immediately with Imaging so both isolated agents sign live)*

| Time | SAY | DO / on screen |
| :--- | :--- | :--- |
| 0:55 | "Why was anticoagulation stopped?" | Click the Medication preset. |
| 0:58 | "The ordering provider's agent holds FHIR chart tools only. Zero peer hops. It quotes the medication order directly: enoxaparin, stopped day two for a surgical hematoma, hemoglobin 12.4 to 9.1." | `:3100` answer renders the quoted `statusReason` with clickable FHIR ref. |
| 1:09 | "Now watch an imaging question right beside it. Provider has no imaging tools, so it hops once to the radiologist's agent, which alone holds DICOMweb, and returns the exact clip, separately signed." | Click the Imaging preset immediately; peer answer arrives (`<=14 s` cap). |

**Branch I: "Imaging"**

| Time | SAY | DO / on screen |
| :--- | :--- | :--- |
| 0:55 | "Which ultrasound clip confirms the DVT?" | Click the Imaging preset. |
| 0:58 | "Here's the point. The ordering provider's agent has no imaging tools. So it discovers the radiologist's agent via the directory and makes one signed peer hop; the radiologist alone holds DICOMweb and guideline tools." | `:3100` shows the signed question, then the peer answer. |
| 1:10 | "The answer comes back separately signed, with the exact compression clip and frame. Capped at fourteen seconds end to end." | Answer marked agent-proposed, with verified image reference. |

**Both branches converge**

| Time | SAY | DO / on screen |
| :--- | :--- | :--- |
| 1:18 | "Now the receipts." | Open the agent trace drawer on the `:3100` Assistant tab. |
| 1:21 | "The model wrote a draft. It never held a signing key." | Highlight the streamed trace rows. |
| 1:26 | "A deterministic gate re-read every cited chart record, validated the imaging references, checked none was entered in error, and only then logged: grounding gate, UNLOCKED." | Highlight `grounding_gate: UNLOCKED`. |
| 1:35 | "Two different Ed25519 keys. Question and answer, separately signed." | Highlight the two distinct `kid` values. |
| 1:40 | "Forge a citation, and nothing gets signed." | Close the drawer. |

### Beat 3 (1:45 to 2:40): AI off, patient red flag, a human closes the loop

| Time | SAY | DO / on screen |
| :--- | :--- | :--- |
| 1:45 | "Now I turn the AI off. Every worker." | Open Hilum sidebar if closed: Chaos toggle to on (or click the `/stage` Live AI toggle). |
| 1:49 | (silence) | Badge switches to AI offline (deterministic). |
| 1:51 | "Maribel sees an urgent message from her care team and taps once." | `:3200`: tap "Start Urgent Symptom Check" (already signed in to her portal, so no DOB prompt). |
| 1:55 | "She reports chest pain." | `:3200`: "Select any symptoms you have right now:" > tap `Chest pain` (1-tap immediate trigger; no separate submit click). |
| 1:58 | "'Call 911 now.' Inserted on the phone itself in under ten milliseconds. No model, no round trip." | `:3200` inserts the `.emergency` "Call 911 now" card locally in under 10 ms (visibility asserted separately; EMS card opens on the next tap at 2:04); status goes "Alerting your care team..." then "Your care team has been alerted." Dial is intercepted on stage (`DEMO_SAFE_DIAL=1`). |
| 2:04 | "One tap: 'Show / Read to 911 Dispatcher.' 68 female, knee replacement, chest pain, stopped blood thinner, contrast allergy. Never the unreleased DVT." | Tap the dispatcher button; card opens (`discloses_result: false`). |
| 2:11 | "The assistant pauses itself." | Banner: "Assistant paused. Follow the emergency instructions above." |
| 2:13 | "Her care team: Category 2 just became Category 1, atomically. The old timer is cancelled." | `:3100` Alert tab: card now Category 1, chest pain shown. |
| 2:19 | "Dr. Elena Rostova, MD, acknowledges. AI still 100% off." | `:3100` Alert tab: Acknowledge Receipt as Dr. Elena Rostova, MD. |
| 2:24 | (silence) | `:3000` Hilum sidebar (open via circular launcher if closed) > `Report` tab > `Document in Report` -> `Insert`. Zoom on the communication sentence. |
| 2:28 | "This is the sentence you spend minutes on hold to write. Nobody typed it, and no AI wrote it." | Hold on the sentence. Do not talk over it. Silence until 2:40. |

The on-screen sentence is rendered from the frozen template: `Category {cat} finding communicated electronically to and acknowledged by {name}, {credential} ({role}), at {time} on {date}; verification {ack_id}.`

### Beat 4 (2:40 to 3:35): Two human approvals, EHR readback, Level 0, role families

| Time | SAY | DO / on screen |
| :--- | :--- | :--- |
| 2:40 | "Two separate human approvals, each bound to the exact version it approves." | `:3100`: switch to the Action tab (approvals). |
| 2:45 | "First, the patient instruction. Paramedics first if she called 911; otherwise, go now to Lakeside Memorial Emergency Department, configured from the curated institutional ER directory." | Approve the institutional ER instruction. |
| 2:55 | "Second, a signed CT angiogram for PE, drafted for the ED. It carries her active contrast allergy: IV premedication per institutional protocol, or consider a V/Q scan." | Show the contrast caution; sign the CTA PE draft. |
| 3:06 | "Active order read back live from WintEHR's FHIR server. Not a mock." | One tab over: WintEHR / HAPI (`:8888/fhir`) active `ServiceRequest` readback (idempotent order ID/version, `basedOn` draft). Return. |
| 3:13 | "No EHR integration yet? Level 0 is a URL and a QR code." | `:3100` > Level 0 Accession Lookup (`/?accession=SYN-ACC-A001`); point at the QR. |
| 3:19 | "This isn't a DVT app. One protocol, seven role families: radiologists, with protocoling built in; MD and DO; NP and PA; technologists; schedulers; care coordinators and navigators; patients and proxies." | Show the 7-family role card (Section 5). |
| 3:31 | "Same wire. Any role." | Return to the 3-pane view. |

### Beat 5 (3:35 to 4:15): Proof, global access + close

| Time | SAY | DO / on screen |
| :--- | :--- | :--- |
| 3:35 | "Proof, not promises. Two distinct signing keys." | `:8100/v1/jwks` tab, distinct `kid` values. |
| 3:38 | "Audit verify walks an append-only SHA-256 chain Postgres refuses to rewrite. OK." | `:8100/v1/audit/verify` shows `"ok": true`. |
| 3:42 | "Trace hashes bind every reasoning receipt, all in one tagged Chicago build diff." | Point at `tr:<hash32>:<trig16>`, then GitHub `v0.1.0...v0.3.0` compare tab. |
| 3:47 | "Also live now: Whisper dictation with undo, care navigator, cached CDS Hooks endpoints measured directly, SIIM, and DICOM SR." | Static list on screen; do not click (cached CDS Hooks endpoints are measured directly at the gateway; upstream EHR hook triggers remain unverified). |
| 3:54 | "Academic centers can buy multi-million-dollar AI suites; community, rural, and low-resource global health systems cannot. Hilum is Apache-2.0 on free Orthanc and OHIF, runs small local models, holds sub-ten-millisecond safety offline, and needs only a mobile web link." | Show Slide 6 (Academic → Rural → Global LMICs), or hold on the 3-pane view. |
| 4:09 | "Apps host the agents, the hospital owns the rules, and the Hilum wire enforces them. Thank you." | Return to the 3-pane view. Stop at 4:14 (`< 4:15`). |

---

## 3. Stage buffer (4:15 to 5:00)

Use only what the clock allows. Each block stands alone.

| Remaining | Use |
| :--- | :--- |
| 45 s | Free-text red flag: on `:3200` tap "Explain in my own words", type "my chest hurts", tap "Send to care team". The phone screens the words before any model call, mutes the companion, and shows the confirmation question ("You mentioned symptoms that could be urgent..."). Tap "Yes, get emergency help" and "Call 911 now" mounts. Say: "Typed words are screened before any model sees them. A red flag pauses the assistant and asks her to confirm the emergency symptoms first." |
| 30 s | Run the preset branch (Medication or Imaging) the judges did not pick. |
| 20 s | Toggle Chaos off. Say: "AI back on. The safety path never needed it." |
| 10 s | Repeat the anchor: "Apps host the agents, the hospital owns the rules, and the Hilum wire enforces them." |

---

## 4. Fallback Card (3 tiers)

Decide in 3 seconds. Narrate over the fallback; never spend more than one sentence on the failure.

| Tier | Trigger | Action | Say |
| :--- | :--- | :--- | :--- |
| 1. Replay swap | Live model slow or erroring in Beat 2 | Integration owner switches to `DEMO_MODE=replay` (primary offline fallback, <15 s, zero GPU/Ollama needed; badge reads `REPLAY`; relay, signing, audit, FHIR and 911 stay 100% live). Optional `DEMO_MODE=local` if Ollama is warm. | "Same wire, deterministic replay. Hilum is LLM-agnostic." |
| 2. Deterministic path | Any model path down | Toggle Chaos on early and run Beat 3 immediately. The safety path needs no model. | "This is the part that has to work with AI off, so let's show it now." |
| 3. Uncut clip | Network, Teams or stack failure | Switch to the backup clip tab, seek to the current beat, narrate the same SAY lines. | "Here's the uncut run from this build." |

**Specific recoveries**

| Symptom | Fix |
| :--- | :--- |
| QR will not scan | Use the `:3200` pane; tap "Start Urgent Symptom Check" for the same active check-in. |
| Patient pane shows a DOB prompt (opened via `/l/<token>` instead of the portal) | Enter `1958-03-14`. If still stuck, Tier 3 for Beat 3 only. |
| Judges pick nothing | Default to Imaging; it shows the peer hop. |
| WintEHR tab slow | Show the HAPI `:8888/fhir` readback instead. |
| `audit/verify` slow | Show the `tr:` key in the trace drawer and move on. |
| Compare link 404 | Say "the Chicago diff from v0.1.0" and show `compare/v0.1.0...main`. |

---

## 5. On-screen role card (Beat 4)

| Family | Harnesses |
| :--- | :--- |
| Radiologist | Abdominal, Chest, Neuro, MSK, IR, Breast (protocoling built into every radiologist harness) |
| MD / DO | ED, Hospitalist, Ortho, Oncology, PCP |
| NP / PA | By specialty |
| Radiology Technologist | CT, US, MRI, X-Ray/Fluoro |
| Scheduler | Scheduling |
| Patient Care Coordinator / Navigator | Care coordination and navigation |
| Patient / Patient Proxy | Patient, proxy |

Wire roles in `hilum/protocol/v1/roles.json` today: `radiologist`, `ordering_provider`, `covering_provider`, `department_on_call`, `care_navigator`, `technologist`, `patient`, `patient_proxy`, `caregiver`, plus the system `relay` role. New roles register through `POST /v1/directory/agents` with a `role_definition`; role registry hashes stay pinned outside the thread wire shape.
