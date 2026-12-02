# Hilum Role Harness Arsenal

Not FDA-cleared. Research and evaluation use. All examples use synthetic data.

> Apps host the agents, the hospital owns the rules, and the Hilum wire enforces them.

A role harness is a declarative spec that turns a general agent into a role-specific
assistant. Each harness defines what the agent may do, what it must never do, whom it
escalates to, and which steps require human sign-off. Specs live in
[`config/roles/arsenal/`](../../config/roles/arsenal/index.yaml).

## The 7 families

| Family | Harness files | Sub-harnesses | May acknowledge |
|---|---|---|---|
| [Radiologist](radiologist.md) | `radiologist/` | Abdominal, Chest, Neuro, MSK, IR, Breast | No |
| [Physician (MD/DO)](md-do.md) | `md-do/` | ED, Hospitalist, Ortho, Oncology, PCP | Yes (named LIP) |
| [NP / PA](np-pa.md) | `np-pa/` | ED, Hospitalist, Ortho, Oncology, PCP | Yes (named LIP, local scope) |
| [Radiology Technologist](rad-tech.md) | `rad-tech/` | CT, MRI, US, X-Ray/Fluoro | No |
| [Scheduler](scheduler.md) | `scheduler/` | none | No |
| [Navigator](navigator.md) | `navigator/` | none | No |
| [Patient / Proxy](patient.md) | `patient/` | none | No |

Each family has a `_family.yaml` parent harness. Sub-harnesses are complete files,
not overrides, so each one can be read and reviewed on its own.

## Shared fields

Every harness file carries: `role_id`, `family`, `display_name`, `sub_harness`,
`version`, `protocoling_builtin`, `may_acknowledge`, `allowed_tools`,
`forbidden_tools`, `escalation_targets`, `human_gates`, `example_scenarios`.
`discloses_result` appears where it applies (Radiologist, Patient). Families add
their own fields after these (for example `screening_checks`, `status_updates`).

## Asymmetric tool isolation

Each role sees only the tools its job needs. Tools are not shared upward or downward.

- Radiologists get images, viewer, guidelines, and protocoling. No EHR access, no orders.
- Ordering and covering LIPs get the chart and draft-only orders. No raw image interpretation.
- Technologists get screening and exam status. No protocol selection, no interpretation.
- Schedulers and Navigators get scheduling, barriers, and follow-up tracking. No results.
- Patients get approved, released content only, behind the 911 circuit breaker.

A tool listed in `forbidden_tools` is refused even if an app asks for it.

## LIP accountability boundaries

- Only a named ordering or covering MD, DO, NP, or PA can acknowledge an accountable
  result (`may_acknowledge: true`).
- Radiologists document and communicate. They never close the receipt loop.
- Navigators track and escalate. They cannot close Cat 1 or Cat 2 receipt.
- Each new Cat 1 gate needs its own acknowledgment.
- Order signature and patient instruction approval are two separate human actions,
  each bound to the exact versioned item.

## Protocoling

Protocoling is built into every Radiologist harness (`protocoling_builtin: true`).
There is no standalone protocoling role.

## Institution settings

Screening thresholds (contrast kidney function, fasting hours, MRI zones, NP/PA scope)
point to `institution_settings.*` keys. ACR-based defaults are listed for reference;
the hospital sets the real values.
