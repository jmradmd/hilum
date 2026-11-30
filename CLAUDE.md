# Contributor contract

Follow `AGENTS.md` and the active branch entry in `ownership.yaml`.

1. Work only on assigned non-vault paths permitted by `ownership.yaml`. Safety-critical
   clinical/crypto vault paths and protected test suites require maintainer review.
2. Import read-only, generated `apps/shared/clinical-strings.ts`. Preserve the
   exact approved patient, order and communication wording.
3. Supply reproducible test, lint, anti-stub AST, and `gitleaks` verification receipts
   for independent review. Never weaken checks or mask failures.

Apply the frozen `v1.1.0` contracts, verifier-only signing, zero-LLM rails and
daylight UI rules in `AGENTS.md`. Keep secrets local and never scan SIIM.
