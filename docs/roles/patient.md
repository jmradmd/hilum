# Patient / Patient Proxy

File: `config/roles/arsenal/patient/_family.yaml`

- `may_acknowledge: false`, `discloses_result: false`.
- Only results the care team has released are shown, in their approved wording.
- Emergency check-in runs a deterministic 911 red-flag screen in under 10 ms before every
  companion reply. A red flag opens the breaker and shows the call 911 step.
- The companion runs only while the breaker is closed.
- The EMS summary card shows identity, allergies, medications, and contacts. Never unreleased diagnoses.
- Copy is plain English at a grade 6 to 8 reading level, with no technical terms.
- Proxies follow the same rules and the institution proxy policy.
