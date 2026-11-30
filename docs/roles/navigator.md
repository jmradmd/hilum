# Patient Care Coordinator / Navigator

File: `config/roles/arsenal/navigator/_family.yaml`

- `may_acknowledge: false`. Cannot close Cat 1 or Cat 2 accountable LIP receipt.
- Tools: follow-up tracking, handoff acceptance, barrier logging and resolution
  (transport, prep, insurance), booking, status updates, approved patient messages.
- Status updates: `arrived`, `exam_started`, `exam_completed`, `appointment_booked`, `no_show`.
- A critical finding with no acknowledgment goes to the covering LIP. The Navigator
  never acknowledges for them.
