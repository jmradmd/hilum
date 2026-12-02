# Slides Outline V3: 5-Slide Opener (55 s), then Live `/stage`

| | |
| :--- | :--- |
| Speaker | Jake Mandel, MD |
| Format | Microsoft Teams screen share, one Chrome window named `RSNA Demo` |
| Budget | 5 slides in 55 s (hard cap 60 s), then 4:00 live on `:3100/stage` |
| Companion | `docs/pitch/DEMO_SCRIPT_V3.md` (click-by-click run-of-show + Q&A) |
| Source deck | `docs/pitch/deck/index.html` stays as the legacy 6-slide fallback; the V3 slides live in `docs/pitch/deck/v3/index.html` |

> Not FDA-cleared. Research and evaluation use. All slides and live screens use synthetic charts and identifiers, synthetic phantoms, and public de-identified research imaging (SYNTHETIC DATA).

**Design rules for all 5 slides**

- Daylight surface: `#F8F9FA` canvas, `#FFFFFF` cards, `#1B4D5C` primary, `#1D4ED8` accent, `#0F172A` text. No gradients, no sparkles, no dark mode.
- One idea per slide. Max 12 on-screen words outside the citation line. Speaker carries the rest.
- Mark: F1 Master single-path SVG at `docs/assets/hilum-mark.svg` (`viewBox 0 0 96 96`, one `<path>`, fill `#0F172A`). Never redraw, outline, or recolor it beyond `#0F172A` / `#FFFFFF`.
- Footer on every slide (12 px, `#475569`): `Not FDA-cleared. Research and evaluation use. SYNTHETIC DATA.`
- Keep `Copilot`, `relay`, `packet`, `staged`, `grounded` and raw FHIR resource names off every slide.
- Advance on the last word of each SAY line. No builds, no transitions, no animation.

---

## Slide 1 (0:00 to 0:05): Hilum

| Element | Content |
| :--- | :--- |
| Visual | F1 Master mark, 240 px, centered on `#F8F9FA`. Wordmark `Hilum` below in `#0F172A`, 72 px, semibold. |
| On-screen line | **The Open, Vendor-Neutral Clinical Agent Protocol** |
| SAY | "Hilum. The open, vendor-neutral protocol for clinical AI agents." |
| Credit (speaker notes) | "Clinical framing with E. M. Hecht, MD." |

---

## Slide 2 (0:05 to 0:24): The Failure Mode

| Element | Content |
| :--- | :--- |
| Visual | Hero stat `22.8%` in `#1B4D5C`, 160 px. Beneath it, four flat icon tiles in one row: stopwatch, dropped envelope, phone with loop arrow, phone with alert. |
| Tile labels | `Acute delays` · `Dropped incidentals` · `45-min phone tag` · `Raw portal cancer shock` |
| On-screen line | **of radiology communication errors: no closed loop** |
| Citation (14 px) | Mashar et al., *J Am Coll Radiol* 2025;22(8):912-916. 69 of 302 communication errors across 285 safety incidents. |
| SAY | "The read is right, and patients still get hurt. Acute results sit. Incidentals get dropped. Forty-five minutes of phone tag. A new cancer lands raw in the portal. In JACR 2025, 22.8 percent of radiology communication errors were a loop that never closed. It harms patients and burns out doctors." |

---

## Slide 3 (0:24 to 0:38): How Hilum Works

| Element | Content |
| :--- | :--- |
| Visual | Five role nodes on one horizontal line, joined by a single `#1D4ED8` wire with a small lock glyph at its center: Radiologist (**`Hilum Radiologist Agent`**, wire ID `radiologist-agent`), Technologist, Ordering Clinician, Scheduler / Navigator, Patient. Each node has a small chip beneath it (never abbreviate as `"RA"`): `Hilum Radiologist Agent`, `Tech Agent`, `Clinician Agent`, `Navigator Agent`, and **`Patient Portal (Safety Rail)`** for the patient node (patient-side agents are denied by default on the wire, `agent_actor_allowed: false`; the portal runs a deterministic zero-LLM safety rail plus a tightly bounded care companion). Under the wire: `Ed25519-signed` · `FHIR + DICOM verified`. |
| On-screen line | **Agents gather context in the background. Humans make 1-click clinical decisions.** |
| SAY | "Every care-team role gets its own agent. The patient gets a safety-railed portal. One signed wire, and every claim is checked against the chart and images before signing. Agents gather context in the background. Humans decide in one click." |

---

## Slide 4 (0:38 to 0:52): Why Open Protocol Wins

| Element | Content |
| :--- | :--- |
| Visual | Left: a closed box labeled `Single-vendor agent` with Epic inside and Visage, Nuance, Orthanc and an outside clinic stranded outside it. Right: the same five logos as text labels, all joined by the Hilum wire. Bottom band, three equal cells: `DICOM: images` · `FHIR: records` · `Hilum: clinical AI agents`. |
| On-screen line | **Apache-2.0. Cross-vendor. Free to every hospital.** |
| SAY | "Epic's agent won't natively coordinate with Visage, Nuance, Orthanc, or the outside clinic. Community, rural and LMIC hospitals can't afford lock-in. DICOM for images, FHIR for records, Hilum for clinical AI agents. Open source, Apache 2.0." |

---

## Slide 5 (0:52 to 0:55): Live Workstation Demo

| Element | Content |
| :--- | :--- |
| Visual | Full-bleed screenshot `docs/pitch/deck/v3/stage-live-v3.png` (showing live `/stage` with `Harness Wizard`, `Hilum Radiologist Agent` on `RIGHT POPLITEAL VEIN, COMPRESSION` cine, `Urgent`/`In review` Clinician Inbox, and Patient portal; legacy `docs/pitch/deck/stage-live-3pane.png` stays untouched). Small `LIVE` pill top-right in `#1D4ED8`. |
| On-screen line | **Live: radiology workstation + care team** |
| SAY | "Enough slides. Here it is, live." |
| DO | On the last word, `Cmd+Tab` (or click the pre-opened tab) to `:3100/stage`. No slide exit animation. |

---

## Timing check

| Slide | Window | Seconds | SAY words | Spoken at ~165 wpm |
| :--- | :--- | ---: | ---: | ---: |
| 1 | 0:00 to 0:05 | 5 | 9 | 3.3 s |
| 2 | 0:05 to 0:24 | 19 | 50 | 18.2 s |
| 3 | 0:24 to 0:38 | 14 | 39 | 14.2 s |
| 4 | 0:38 to 0:52 | 14 | 36 | 13.1 s |
| 5 | 0:52 to 0:55 | 3 | 6 | 2.2 s |
| **Total** | | **55** | **140** | **51 s** |

If the rehearsal runs long, cut in this order: Slide 2 "Acute results sit ... raw in the portal." (the tiles already show it), then Slide 4 "DICOM for images ... agents." (the bottom band already shows it).

## Claims guardrails (all slides)

- Cite only the Mashar aggregate (69/302, 22.8%, 285 incidents). Do not attribute per-category sub-counts to Mashar; credit the four post-imaging clinical communication archetypes to clinical framing developed with Elizabeth M. Hecht, MD (Weill Cornell Medicine).
- "45-min phone tag" is the clinical team's illustrative estimate, not a cited figure. Do not put a citation next to it.
- Frame incidental follow-up presets strictly as illustrative institutional policy presets (`ACR Default (Referrer Receipt)`, `Dual-Notice Safety-Net (Illustrative)`, `Referrer-Led Follow-Up (Illustrative)`) with zero statutory claims.
- Say "won't natively coordinate", never "can't" or "refuses". No claims about any vendor's roadmap.
- Never say the agents diagnose. Agents coordinate, gather context and draft; humans decide and sign. Use `Hilum Radiologist Agent` for the radiologist's personal agent (never `"RA"` or `Copilot`).
