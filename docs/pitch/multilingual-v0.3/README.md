# Multilingual Patient Check-In Locale Packs (v0.3 Roadmap)

**Status:** Staged roadmap artifact for the planned v0.3 multilingual rollout. **Not loaded by the v0.2 / `contract_version: "1.1.0"` runtime.**

## Scope & Frozen Runtime Boundary

- These 13 locale YAML packs are extracted verbatim from PR `#13` (`origin/patient-multilingual`, commit `d7fea475`) authored by Norio Nakata, MD, so they can be reviewed and referenced during RSNA pitch and v0.3 roadmap discussions.
- The active v0.2 / `contract_version: "1.1.0"` runtime stays frozen and untouched: `hilum/protocol/`, `config/question-library/core.v1.yaml`, and `apps/shared/clinical-strings.ts` are not modified here.
- PR `#13` remains open for the full v0.3 runtime, schema, and patient-gateway integration.

## Included Locale Packs (13)

| Locale | File | Review Status |
| :--- | :--- | :--- |
| Japanese (`ja`) | `ja.yaml` | Approved (`Norio Nakata, MD`, `2026-12-01`) |
| Arabic (`ar`) | `ar.yaml` | Draft pending qualified medical translator & clinician review |
| German (`de`) | `de.yaml` | Draft pending qualified medical translator & clinician review |
| Spanish (`es`) | `es.yaml` | Draft pending qualified medical translator & clinician review (retains Ruling #6's 13 `held_es_terms`) |
| French (`fr`) | `fr.yaml` | Draft pending qualified medical translator & clinician review |
| Indonesian (`id`) | `id.yaml` | Draft pending qualified medical translator & clinician review |
| Italian (`it`) | `it.yaml` | Draft pending qualified medical translator & clinician review |
| Korean (`ko`) | `ko.yaml` | Draft pending qualified medical translator & clinician review |
| Portuguese (Brazil) (`pt-BR`) | `pt-BR.yaml` | Draft pending qualified medical translator & clinician review |
| Swahili (`sw`) | `sw.yaml` | Draft pending qualified medical translator & clinician review |
| Thai (`th`) | `th.yaml` | Draft pending qualified medical translator & clinician review |
| Vietnamese (`vi`) | `vi.yaml` | Draft pending qualified medical translator & clinician review |
| Simplified Chinese (`zh-Hans`) | `zh-Hans.yaml` | Draft pending qualified medical translator & clinician review |

## Design Invariants Carried by These Packs

- **Wording-only overrides:** Packs replace patient-facing phrasing while leaving item IDs, option IDs, `red_flag` flags, `discloses_result: false`, and `{slot}` names governed by `core.v1.yaml`.
- **Fail-closed activation:** Only packs marked `review.status: approved` with clinical sign-off may be enabled when multilingual loading lands in v0.3.
- **US emergency path:** Emergency dialing stays `911` and the 911 EMS dispatcher card stays English across all locales.
- **No machine translation for the care team:** Care-team wire messages remain English; non-English free text directs clinicians and navigators to arrange a qualified medical interpreter.
