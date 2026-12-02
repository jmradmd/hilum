# Clinical and Regulatory Q&A Playbook (RSNA Finals)

> **SYNTHETIC DATA** · Not FDA-cleared. Research and evaluation use.

Hilum: interoperability protocol for closed-loop clinical communication and coordination via human-led, role-specific AI agents.

Companion to [`JUDGE_QA_ARSENAL.md`](JUDGE_QA_ARSENAL.md). That file covers the product and the build. This file covers the questions a radiology chair, a CMIO, or a risk officer asks in the 2-minute Q&A.

How to use it: say the **20-second answer** out loud. Reach for the **backup** bullets only if the judge pushes. Every patient and clinician named here is synthetic: Maribel Rivera (Case A, 68F, outpatient leg DVT five days after right knee replacement), Desmond (Case B, 61M, ED CTPA `FUMPE PAT005` with published `RV/LV = 0.89`, Category 1 `"Acute bilateral central pulmonary embolism; RV risk stratification advised"`), Corinne (Case C, 54F, Category 3 adrenal incidentaloma), Leonard (Case D, 63M, Category 2 multiphasic liver MRI with 3A outside-oncology continuity and 3B first-diagnosis workflows), Dr. Marcus Chen (radiologist, paired with **`Hilum Radiologist Agent`**, wire ID `radiologist-agent`), Dr. Elena Rostova, MD (ordering clinician).

Citation rule: every cited source below was verified directly against the published text. Repo facts point to files in this repo. Nothing here is legal advice.

---

## A. Joint Commission and closed-loop accountability

### Q1. How does this help a hospital meet the Joint Commission critical results requirement?

**20-second answer**

> "The Joint Commission asks every hospital to define its critical results, who reports them to whom, how fast, and then to measure that timing. Hilum turns each of those into enforced settings on the wire. The hospital writes the list and the clocks, the system runs the clocks, and every acknowledgment is timestamped and signed. The timeliness report is a query, not a chart review."

**Backup**

- The Joint Commission requirement for critical results is **NPG.01.02.01 (formerly NPSG.02.03.01)** (report critical results of tests and diagnostic procedures on a timely basis). Its elements: written procedures defining critical results, by whom and to whom they are reported, the acceptable time, and evaluation of timeliness.
- Category definitions, recipients, and timers live in hospital-owned config (`config/guidelines/acr-actionable-findings-2014.yaml`, `config/institution.yaml`), not in vendor code.
- Each acknowledgment is an Ed25519-signed envelope checked on relay admission and stored in a hash-chained audit log, so the timeliness evidence is tamper-evident.

### Q2. Read-back is the gold standard for critical results. Who can actually close the loop here?

**20-second answer**

> "Only a named, licensed ordering or covering clinician: an MD, DO, NP or PA. When Dr. Chen phones Dr. Rostova, that call is logged as result communicated, which does not close anything. Closure happens when Dr. Rostova acknowledges under her own credential. A navigator, a scheduler or the AI can never close a critical result, and a new Category 1 always needs its own acknowledgment."

**Backup**

- `may_acknowledge: true` only for the MD/DO and NP/PA role families (`config/roles/arsenal/`); `hilum/relay/policy.py` enforces accountable receipt strictly for named MD, DO, NP, or PA credentials on `ordering_provider` or `covering_provider` (stricter than `roles.json` `department_on_call` metadata alone). Radiologist, technologist, scheduler, navigator, and patient are all `false`.
- Radiologist read-back is recorded as `result_communicated`, a non-closing status (`hilum/protocol/v1/`).
- The report sentence names the acknowledging clinician, credential, role, time and verification ID.

### Q3. It is 2 a.m. and the ordering clinician does not answer. Now what?

**20-second answer**

> "The clock does not care whether anyone is awake. If Dr. Rostova does not acknowledge in time, the system steps to the covering clinician, then to the department on-call, on server-side timers. Every step is logged. Nobody has to remember to call again, and the radiologist can see exactly where the result is sitting."

**Backup**

- Backup chain for Categories 1 and 2: ordering, then covering, then department on-call (`config/guidelines/acr-actionable-findings-2014.yaml`).
- Production timers in that file: Category 1 acknowledgment window 30 minutes with 15-minute escalation steps. The hospital changes them; we do not.
- Timers run on the server, so a dead phone battery or a closed app does not stop escalation.

---

## B. ACR actionable findings

### Q4. Walk me through Categories 1, 2 and 3. What are your clocks?

**20-second answer**

> "We use the ACR Actionable Reporting Work Group categories as published: Category 1 within minutes, Category 2 within hours, Category 3 within days. The radiologist picks the category. Hilum turns it into a clock, a recipient list and an escalation path, and Category 3 only closes when the follow-up actually happens, not when someone clicks read."

**Backup**

- Source: Larson PA et al., *J Am Coll Radiol* 2014;11(6):552-558, report of the ACR Actionable Reporting Work Group.
- Default production timers in `config/guidelines/acr-actionable-findings-2014.yaml`: Category 1 acknowledgment 30 minutes; Category 2 6 hours; Category 3 3 days to acknowledge and 90 days to act. All are hospital-editable.
- Categories 1 and 2 close on acknowledgment. Category 3 closes on action (`closure: actioned`).

### Q5. Who decides the category? Can the AI upgrade or downgrade it?

**20-second answer**

> "The radiologist decides. The guideline file is set so it does not assign categories on its own; the agent can draft a suggestion with the evidence, but Dr. Chen confirms it. If the patient's symptoms get worse, the system can escalate a Category 2 to a Category 1, never the other way. Downgrades are a human decision."

**Backup**

- `assigns_category: false` and `needs_clinician_confirmation: true` on every category in the ACR guideline config.
- Escalation from Category 2 to Category 1 is one atomic database transaction that also cancels the Category 2 timer.
- A prior Category 2 acknowledgment never clears a new Category 1.

### Q6. Category 3 incidentals are where patients get lost. Who owns follow-up?

**20-second answer**

> "That is exactly where the loop breaks, so we made ownership explicit. Dr. Rostova acknowledges and orders the follow-up. The navigator tracks it to completion, books it, and clears barriers like transport. The case stays open until the follow-up exam is completed, and a no-show routes straight back to a human."

**Backup**

- Published improvement is real but incomplete: in the ACR Learning Network pulmonary nodule collaborative, recommended follow-up imaging rose from 41.4% to 61.1% (Wandtke et al., *J Am Coll Radiol* 2025;22(9):1071-1081). Even after that work, a large share still slipped.
- **Illustrative institutional policy presets (`config/institution.yaml`, zero statutory claims):**
  - `ACR` (`"ACR Default (Referrer Receipt)"`, default) and `TX` (`"Referrer-Led Follow-Up (Illustrative)"`): 48-hour awareness target; radiology's communication duty ends at verified referrer receipt (`radiology_responsibility_ends_at: verified_referrer_receipt`, `track_scheduling_readiness: false`), while the ordering clinic and Care Navigator still coordinate scheduling readiness once a follow-up order is signed.
  - `NY` (`"Dual-Notice Safety-Net (Illustrative)"`): 48-hour awareness target; queues direct patient follow-up notice alongside referrer notification and adds radiology scheduling tracking (`radiology_responsibility_ends_at: referrer_and_patient_letter_queued`, `track_scheduling_readiness: true`).
- Adrenal incidentaloma orderset (`config/ordersets/adrenal_incidentaloma.yaml`): default `adrenal_mri_or_ct_followup` uses LOINC `24557-1` (`MR Abdomen WO and W contrast IV`), while non-contrast chemical-shift MRI (`adrenal_mri_chemical_shift`) uses LOINC `30668-8` (`MR Abdomen WO contrast`).
- Navigator harness: `followup.track`, barrier tools, `no_show` status; `may_acknowledge: false` (`config/roles/arsenal/navigator/`).
- Category 3 backup chain includes the covering clinician and the care navigator.

---

## C. 21st Century Cures Act and patient access

### Q7. The patient app has `discloses_result: false`. Isn't that information blocking?

**20-second answer**

> "No. We do not indefinitely block finalized reports, and routine results release on the hospital's normal schedule. The flag means our symptom check-in will not announce a diagnosis. One narrow exception is a first-time suspected cancer, case 3B: Hilum briefly holds agent outreach and the draft summary until the clinician makes contact, under hospital policy, and tracks the callback so Leonard is not lost."

**Backup**

- Information blocking rules (45 CFR Part 171) target practices that interfere with access. ONC guidance says blanket delays on routine results do not qualify for the Preventing Harm exception. Hilum applies no blanket delay and does not indefinitely block finalized EHR reports.
- First-time suspected malignancy (Case D `3B`): `config/institution.yaml` sets `first_time_malignancy.require_clinician_outreach_first: true` and `hold_portal_release_until_clinician_contact: true`. Hilum holds automated agent outreach and draft summary release during a brief, policy-bounded clinician-contact window under the institution's Preventing Harm / compassionate direct-disclosure policy, and tracks a callback reminder (milestones `+3h`, `+6h`, `+24h`) so the patient does not fall through the cracks.
- The patient harness is `discloses_result: false` (`config/roles/arsenal/patient/_family.yaml`): the patient portal delivers clinician-approved plain-language instructions and symptom check-ins, never raw unreviewed diagnostic interpretations.
- Patients can still ask to delay their own results, and some states (for example California) set their own rules for certain results. Those stay hospital policy, outside the wire.

### Q8. Maribel is doing a symptom check-in and asks, "What did my scan show?" What does the agent say?

**20-second answer**

> "It tells her the truth about the process, not the diagnosis. Something like: your care team has your results and will go over them with you; would you like me to message them now? If she types chest pain or trouble breathing in the same sentence, the assistant pauses before any AI reply and asks her to confirm the emergency symptoms; one tap on "Yes, get emergency help" brings up "Call 911 now"."

**Backup**

- Patient copy comes from approved strings only (`apps/shared/clinical-strings.ts`, generated from `config/question-library/core.v1.yaml`).
- Agent answers to treatment questions return: "That's a clinician decision; here are the relevant facts."
- Reading level target is grade 6 to 8, with no technical status terms.

---

## D. Liability and deterministic safety rails

### Q9. If the agent mislabels or misses something, who is liable?

**20-second answer**

> "The same people who are liable today, because the agent never signs anything. It drafts. A radiologist signs the report, a licensed clinician signs the order, and the patient instructions are approved separately. What changes is the evidence: every step has a signed, timestamped record of who saw what and when, which protects the clinician who did the right thing."

**Backup**

- Reference-agent runtime output is an unsigned draft. Only `ClinicalGroundingGate` holds the clinical signing key, and it re-checks cited evidence before signing; unverifiable evidence fails closed. Relay admission checks Ed25519 signatures, and `GET /v1/audit/verify` cross-checks trace hashes against stored receipts.
- Order signature and patient instruction approval are two separate human actions, each bound to the exact versioned item.
- Communication gaps are a known risk area: Mashar et al., *J Am Coll Radiol* 2025;22(8):912-916 (DOI: `10.1016/j.jacr.2025.04.030`, PMID: `40320190`) found 302 communication errors across 285 radiology safety incidents, with lack of closed-loop communication accounting for 69 of 302 (22.8%). The four post-imaging clinical communication archetypes addressed in our build (acute emergent handoff, actionable incidental protocoling and loop closure, context-sensitive known vs. new malignancy communication, and direct patient safety-net screening) reflect clinical communication framing developed with **Elizabeth M. Hecht, MD (Weill Cornell Medicine)**; zero per-archetype percentages are attributed to Mashar et al.

### Q10. Why should I trust a "no-LLM" 911 breaker?

**20-second answer**

> "Because there is nothing clever in it. Tap a red-flag symptom and "Call 911 now" is on screen in under 10 milliseconds, decided on the phone. Typed words are checked against a fixed list of red-flag terms before any AI sees them. A match pauses the assistant and asks her to confirm; "Yes, get emergency help" brings up "Call 911 now". No model, no network, no guessing. It is the same idea as a hard-wired interlock on a scanner."

**Backup**

- 34-term normalized red-flag screen with negation suppression off (so "no chest pain" still trips it; we accept false alarms over misses).
- The patient gateway code is kept free of LLM and outbound HTTP imports by rule (`AGENTS.md`).
- A free-text match opens the companion circuit breaker immediately and shows the confirmation question (`pe.symptom_confirm`: "You mentioned symptoms that could be urgent..."). "Yes, get emergency help" mounts "Call 911 now"; "No" keeps the clinician review timer running. The same list is screened again at the patient gateway before any companion call.

### Q11. What if the AI or the network dies in the middle of a critical result?

**20-second answer**

> "The loop still closes. Click the Live AI button beside Reset to switch AI offline: even with AI off, deterministic safety screening, 911 escalation, and named clinician acknowledgment carry the case to closure. Timers stay on the server, messages queue and retry, and the 911 screen runs on the phone. AI speeds up the work; it is never what keeps the patient safe."

**Backup**

- `LLM_CHAOS_OFFLINE=1` forces every worker offline and switches the UI to its AI offline deterministic badge.
- Offline outbox with idempotent retry; acknowledgment timers keep running server-side.
- Category 2 to Category 1 escalation is a single atomic transaction.

---

## E. Adoption

### Q12. Radiologists and clinicians already drown in alerts. Isn't this more noise?

**20-second answer**

> "It should be less. Today a critical result is a phone call, a page, an inbox message and a sticky note, and nobody knows which one counted. Here there is one thread per finding, one owner, one acknowledgment. Only the named clinician gets the alert, it stops the moment they acknowledge, and the hospital tunes every clock."

**Backup**

- Role isolation: technologists, schedulers and navigators never see results, so they never get result alerts.
- Clinicians mostly agree with radiology follow-up recommendations (88.6% of 9,406 in one academic series); the most common reason for disagreement was that the recommendation was not clinically relevant (Flash et al., *J Am Coll Radiol* 2025;22(4):407-416). Fewer, clearer, better-targeted recommendations are the fix, which is what the categories and named recipients enforce.
- Reminder intervals are config, not code.

### Q13. Why would a busy ordering clinician actually use this?

**20-second answer**

> "Because it does the paperwork they hate. Dr. Rostova gets the finding, the key images, and a drafted order and patient instructions, already filled in. She reviews and signs. One tap acknowledges, and Hilum drafts the critical-result communication line straight from her verified acknowledgment. We are taking work off her plate, not adding a new portal."

**Backup**

- MD/DO and NP/PA harnesses draft orders and patient instructions; humans sign (`config/roles/arsenal/md-do/`, `config/roles/arsenal/np-pa/`).
- Messages arrive through the hospital's existing channels (HL7v2, CDS Hooks, FHIR), not a separate app.
- Follow-up tracking hands off to the navigator, so the clinician does not have to remember it.

### Q14. Why would a PACS or EHR vendor, or a hospital, adopt an open protocol instead of its own walled garden?

**20-second answer**

> "Because the patient's critical result crosses three vendors: the PACS, the EHR and the patient's phone. No single walled garden owns the whole loop. An open wire lets each vendor keep its product and plug in, and lets the hospital own the rules and pick its own AI, cloud or local. Apps host the agents, the hospital owns the rules, and the Hilum wire enforces them."

**Backup**

- Standards in and out: DICOMweb, FHIR R4/R5, HL7v2, CDS Hooks, signed envelopes.
- OpenPACS is the reference: a viewer that never had AI orchestration plugs in without rewriting its core.
- Open source means a hospital can audit the safety rails itself instead of trusting a vendor's claim. See [`docs/roles/`](../roles/README.md) for the role catalog.

---

## F. Generalization

### Q15. Your demo is outpatient DVT to PE. Does this work anywhere else?

**20-second answer**

> "DVT to PE is just the hardest version of the loop: outpatient, after hours, patient at home. The same wire runs a saddle PE on an ED CT, an incidental adrenal nodule on a hospitalist's discharge, a subdural on a neuro read, or a BI-RADS recall. We ship seven role families and twenty specialty harnesses so a hospital can switch them on one service at a time."

**Backup**

- Three shipped scenarios (`hero.dvt-pe`, `critical.two-party`, `followup.incidental` in `config/scenarios/`) exercised live across four cases on `/stage` (aligned with the four clinical communication archetypes developed with **Elizabeth M. Hecht, MD, Weill Cornell Medicine**): Case A acute outpatient DVT-to-PE escalation, Case B `FUMPE PAT005` (`RV/LV = 0.89`) unified `"Acute bilateral central pulmonary embolism; RV risk stratification advised"` with `Rad <-> Tech` ED bay check (`ED CT Bay 2`) + 10-minute escalation options, Case C `Rad <-> Provider` adrenal MRI protocoling (`iohexol` allergy, `eGFR 54`, claustrophobia; default LOINC `24557-1` `MR Abdomen WO and W contrast IV`, selected chemical-shift LOINC `30668-8`) + `Provider <-> Scheduler` open-bore slot/prior-auth readiness under illustrative institutional policy presets, and Case D clean `3A <-> 3B` variant switching between `3A` outside-oncology comparison + version-bound `disclosure` approval and `3B` `Hold in draft` + callback reminder + post-sign verbal-consult `Addendum`.
- Seven families with 20 sub-harnesses: Radiologist (`Hilum Radiologist Agent`, wire ID `radiologist-agent`, 6 subspecialties), MD/DO and NP/PA (5 specialties each), Technologist (4 modalities), Scheduler, Navigator, Patient (`config/roles/arsenal/index.yaml`).
- Guidelines are config: Fleischner 2017, ACR incidental adrenal 2017, ACR actionable findings 2014.

---

## Sources

- The Joint Commission. National Performance Goals, Hospital Program: NPG.01.02.01 (formerly NPSG.02.03.01), report critical results of tests and diagnostic procedures on a timely basis.
- Larson PA, Berland LL, Griffith B, Kahn CE Jr, Liebscher LA. Actionable findings and the role of IT support: report of the ACR Actionable Reporting Work Group. *J Am Coll Radiol* 2014;11(6):552-558.
- American College of Radiology. ACR Practice Parameter for Communication of Diagnostic Imaging Findings (revised 2020).
- Mashar M, et al. Radiology communication errors: single-center analysis of 285 incident reports. *J Am Coll Radiol* 2025;22(8):912-916 (DOI: 10.1016/j.jacr.2025.04.030, PMID: 40320190).
- Clinical communication framing (four post-imaging communication archetypes: acute emergent handoff, actionable incidental protocoling and loop closure, context-sensitive known vs. new malignancy communication, and direct patient safety-net screening) developed with Elizabeth M. Hecht, MD (Weill Cornell Medicine).
- Wandtke B, et al. The ACR Learning Network Recommendations Follow-Up Improvement Collaborative: ensuring quality surveillance of pulmonary nodules. *J Am Coll Radiol* 2025;22(9):1071-1081.
- Flash M, et al. Predictors of physician agreement with radiologist-recommended follow-up imaging. *J Am Coll Radiol* 2025;22(4):407-416.
- Office of the National Coordinator for Health IT. Information Blocking (45 CFR Part 171), Preventing Harm Exception FAQs.
