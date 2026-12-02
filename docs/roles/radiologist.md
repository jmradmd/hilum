# Radiologist

Files: `config/roles/arsenal/radiologist/`

- `may_acknowledge: false`. Findings go to the named ordering or covering LIP, who closes the loop.
- `discloses_result: false`. No direct patient messaging.
- `protocoling_builtin: true` on every harness. Protocoling reads the order indication,
  drafts the protocol selection for radiologist sign-off, and flags notes for the technologist.
- Tools: DICOMweb, viewer (navigate, measure, segment from a point, annotate, key images),
  prior comparison, guidelines, protocoling, preliminary report draft, finding notification.
- No EHR access. No orders. Reports stay unsigned drafts until a radiologist signs.

| Sub-harness | Guidelines | Extra tools and gates |
|---|---|---|
| Abdominal | ACR incidental adrenal, ACR actionable findings | none |
| Chest | Fleischner 2017, ACR actionable findings | none |
| Neuro | ACR actionable findings | none |
| MSK | ACR actionable findings | none |
| IR | ACR actionable findings | Draft consent, sedation plan, post-procedure orders. Each needs IR physician signature. |
| Breast | ACR actionable findings | Draft BI-RADS and MQSA lay letter. Radiologist approves both. |

Escalation: covering MD/DO, covering NP/PA, technologist.
