# Physician (MD/DO)

Files: `config/roles/arsenal/md-do/`

- `may_acknowledge: true`. The named ordering or covering LIP (MD, DO) gives accountable receipt.

- Tools: chart, medications and allergies, imaging results, key images, draft orders,
  draft patient instructions, reply to radiologist, assign follow-up to the Navigator.
- No raw image interpretation. No preliminary report drafting.
- Human gates, kept separate:
  - Order signature, bound to the exact versioned order.
  - Patient instruction approval, bound to the exact versioned instructions.
  - Accountable acknowledgment, one per Cat 1 gate.

Sub-harnesses: ED, Hospitalist, Ortho, Oncology, PCP. Same permissions; specialty
example scenarios.

Escalation: radiologist, Navigator.
