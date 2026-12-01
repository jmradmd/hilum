# Patient-facing localization

Not FDA-cleared. Research and evaluation use. All examples use synthetic data.

This change lets the patient check-in speak the patient's language while the care team,
the wire protocol and every safety rule stay English and unchanged. The app is assumed to
run in the United States: the emergency number is 911 in every language.

## Status

| Locale | State |
|---|---|
| `en` | Base library (`core.v1.yaml`), unchanged wording |
| `ja` | Enabled. Clinically reviewed and approved (see `review` in `locales/ja.yaml`) |
| `es`, `zh-Hans`, `pt-BR`, `fr`, `de`, `it`, `ko`, `sw`, `vi`, `th`, `id`, `ar` | Machine drafts, held in `disabled_locales` until a qualified medical translator and a clinician approve them |

Spanish keeps the original hold reason (`held_pending_qualified_translator_ruling_6`), and
its draft pack contains all 13 original `held_es_terms`.

## How it works

- **Locale packs** (`config/question-library/locales/<tag>.yaml`) replace wording only.
  `hilum/protocol/locales.py` rejects a pack that changes item ids, option ids, `red_flag`,
  `flag_clinician`, `discloses_result` or any `{slot}`.
- **Enabling fails closed.** A locale is served only when it is in `supported_locales` and
  its pack has `review.status: approved` with `approved_by` and `approved_on`, and every
  patient-facing string is translated. Otherwise the relay, the patient gateway and
  `generate_clinical_strings.py` stop at startup.
- **Red-flag screen.** The free-text screen matches the English 34 terms plus the terms of
  every enabled pack, on the phone (`safety.ts`), in the gateway and in the relay.
  - All three now fold accents and other combining marks (NFKD), so "coracao" matches
    "coração". This only widens matches.
  - It also removes an existing difference: the relay and the phone already dropped marks,
    and the gateway did not.
  - Latin-script terms must be at least 5 characters after normalization, because every
    enabled pack screens every patient's text.
- **Wire stays English.** Clinicians approve the English instruction. The handset re-renders
  delivered items from `item_id` and slots with the reviewed translation (`gateway.ts`).
  No protocol change is needed for that.
- **The 911 dispatcher card stays English.** `ems_summary_card.field_templates` cannot be
  translated. Only the button the patient taps is localized.
- **Emergency number.** It comes from `config/institution.yaml` (`911`). Every enabled
  pack must name the same number, and a pack that mentions another country's number
  (for example 119) is rejected.
- **Companion.** It is English-only, so it gets no model call for a non-English locale or
  for non-Latin text. The phone also hides it outside English. Model replies in a
  non-Latin script are discarded.
- **Interpreter, not machine translation (design decision B).**
  - Free-text `symptom_report` bodies carry the phone's `locale`. This is an optional
    schema field.
  - The clinician case view shows "Arrange a qualified medical interpreter (no machine
    translation)", and the navigator proposes a `language` barrier.
  - The rationale is US language-access rules such as Section 1557.

## Protocol note

`thread-message.schema.json` changed in two places:
- `patient_instruction.locale` became a language tag instead of `const "en"`.
- `symptom_report` gained an optional `locale`.

`contract_version` was left at `1.1.0`. Whether this warrants a version bump is the
maintainer's call.

## Enabling a draft locale

1. A qualified medical translator and a clinician review all wording. This includes
   red-flag terms in colloquial and unaccented spellings.
2. Fill in `review` in the pack: `status: approved`, `approved_by`, `approved_on`.
3. Move the tag from `disabled_locales` to `supported_locales` in `core.v1.yaml`.
4. Run `python3 config/generate_clinical_strings.py` and the test suites.

## Tests

- `tests/pytest/test_locales.py` checks:
  - pack structure and approval gating
  - red-flag phrases in each language, including inflected and unaccented spellings
  - no false positives on everyday English or on any pack's everyday text
  - identical folding in the gateway and the relay
  - the 911 rules and design decision B
- `apps/patient/tests/locale.test.mjs` and `apps/clinician/tests/language.test.mjs` cover
  the UI.
