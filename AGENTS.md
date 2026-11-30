# Engineering contract

Build from the normative architecture, contracts, clinical rulings and golden paths.
Use synthetic charts and public de-identified imaging. Keep the repository at
<=40k LOC. Ship only three scenarios, three guidelines and three ordersets.
Cut Helm, Keycloak, the Hermes/Squid stack in Waves 0-1, parallel relay engines,
extra viewer plug-ins and standalone admin/reading-panel apps.

## Ownership and verification

Work within the active wave and branch's owned_paths in ownership.yaml. Resolve
overlapping policies by the most specific path. External workers need a trusted
base policy, owner-authored issue, lane:external label and assignee. Block
symlinks, submodules and paths outside the assigned slice. Never run make up-v2
inside ../wt-* worktrees. The integration owner runs the stack on staging.
Keep keys and generated .env files local. Run gitleaks. Never scan or load-test SIIM.

## Safety spine

- Keep hilum/relay/ and hilum/agents/patient/gateway.py (:8140) free of LLM and
  outbound HTTP client imports. Screen every patient free-text input before any
  companion call. A red flag opens the circuit breaker immediately.
- The runtime returns an unsigned draft. ClinicalGroundingGate alone holds the
  clinical agent signing handle. Re-fetch cited evidence, validate it, and record
  UNLOCKED before Ed25519 signing. Fail closed on unverifiable evidence.
- Executor receipts populate private agent_traces. Bind them using
  tr:<hash32>:<trig16> = tr:<sha256(JCS(trace_hashes))[:32]>:<trigger_id[:16]>.
  Verify the binding and the signed envelope in the relay audit chain.
- Freeze hilum/protocol/v1 at contract_version: "1.1.0". Keep object schemas
  closed (additionalProperties: false). Omit provenance and draft_provenance on
  agent-signed envelopes. Pin role registry hashes outside the thread wire shape.
- Require a named ordering/covering MD, DO, PA or NP for accountable receipt.
  A new Cat 1 gate requires its own acknowledgment. Order signature and instruction
  approval are separate human actions bound to the exact versioned subject.

## Clinical surfaces

Import clinical wording from read-only apps/shared/clinical-strings.ts. Change
approved copy only at config/question-library/core.v1.yaml and regenerate via
config/generate_clinical_strings.py. Run its --check mode before integration.
Clinician (:3100) and patient (:3200) apps use daylight #F8F9FA, #FFFFFF and
#1D4ED8. Prohibit prefers-color-scheme: dark, gradients, sparkles and banned jargon.
Keep Copilot, Imaging communication, open review gates, Bridge:, packet, staged,
grounded, relay and raw FHIR resource types off the primary clinical canvas.
Patient screens exclude reading-grade labels, technical status terms and unreleased
diagnoses. Clinical copy permits em dashes only in "Not FDA-cleared — research and evaluation use."
and "AI offline — deterministic". Require zero scripts/ui-lint.mjs violations.

## Four locks for Claude work

1. Gemini directs non-vault work. Keep Claude out of the clinical/crypto vault
   and every test path listed in ownership.yaml. On drift or stubs, Gemini stops
   the worker and assigns Codex the repair.
2. Import frozen generated clinical copy. Regeneration must produce identical bytes.
3. Workers cannot self-certify. Carbon checks reproducible failures, tests, UI lint,
   AST and gitleaks plus independent Gemini diff review. Reject weakened tests,
   swallowed errors, fabricated evidence and altered clinical text.
4. Opus advises only. Astra and Neon independently verify findings and hold voting authority.
