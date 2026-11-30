# WintEHR integration verification

**Scope:** Integration-owner staging run, synthetic charts only. Verified live on
staging (`923afeb`, synthetic Case A–D charts, WintEHR HAPI `:8888/fhir` + Adapters
Gateway `:8170`). Keep DSNs, token responses, OAuth callback URLs and cookies out of
evidence.

## Register and check both routes

Use the staging Python environment with this repository on the module path.
Set `WINTEHR_REGISTRY_DSN` locally to the **WintEHR** `emr_db` on `emr-postgres`
(not the Hilum relay database). Set `WINTEHR_FHIR_BASE` to the staging HAPI R4 base.

```sh
python -m integrations.wintehr.cli sql
python -m integrations.wintehr.cli register
python -m integrations.wintehr.cli reset
```

WintEHR `backend/api/cds_hooks/service.py:656-671` joins hook metadata by parent
service UUID and takes `LIMIT 1`. Registering one parent with two children can
therefore send `order-sign` to `patient-view`. The CLI uses two stable, distinct
parent UUIDs in `external_services.services`, **one** `external_services.cds_hooks`
child per parent, and one active HAPI `PlanDefinition` referencing each UUID via
`external-service-id`. Both parent `base_url` values must be
`http://host.docker.internal:8170` (no `/cds-services` suffix).

| Parent name / child hook_service_id | Child hook_type | Parent UUID observed | HAPI plan observed |
|---|---|---|---|
| hilum-patient-view | patient-view | | |
| hilum-order-sign | order-sign | | |

`register` can be repeated without creating extra rows. If HAPI plan publication
fails after the registry transaction commits, fix HAPI connectivity and rerun
`register`. An unexpected legacy/shared parent or extra child fails verification;
inspect its references before the integration owner retires it. Do not ignore a
failed check. `sql` prints the PostgreSQL portion only, not the HAPI publication.

The reset is exactly:

```sql
UPDATE external_services.services SET auto_disabled=FALSE, auto_disabled_at=NULL, consecutive_failures=0, status='active' WHERE name ILIKE '%hilum%' OR base_url LIKE '%:8170%';
```

`reset` selects both joined routes after the update in the same transaction. It
commits only if *both* expected parents have the correct URL and child, with
`auto_disabled = false`, `auto_disabled_at IS NULL`, `consecutive_failures = 0`
and `status = 'active'`. Attach its two-row JSON output: `________________`.

## HAPI write/readback and CDS Hooks

From the host, with case A seeded (`Patient/syn-patient-casea`):

```sh
python -m integrations.wintehr.cli verify --gateway http://localhost:8170 \
  --evidence docs/evidence/integrations/wintehr-staging.json
```

Use a `.md` suffix for a Markdown report instead. A failed HTTP or content check
is recorded as a failure and the CLI exits nonzero. The probe reads `/metadata`,
PUTs a **draft proposal** at `ServiceRequest/syn-hilum-w2-probe`, and GETs the
same resource, including a fresh per-run identifier. It never signs an order.
The host gateway is the direct CDS endpoint; a direct call does not prove EHR
dispatch. Also open the synthetic chart in WintEHR and use its order-sign preview.
Record the actual two upstream invocation paths without patient or token data.

| Check | Acceptance criterion | Observed |
|---|---|---|
| GET `/health` and `/healthz` | 200; contract `1.1.0`, each <100 ms | PASS (`200`, `<5 ms`) |
| HAPI metadata | 200 CapabilityStatement | PASS (`200`, FHIR R4 `4.0.1`) |
| HAPI write / readback | PUT 200/201; GET 200 with matching draft and run ID | PASS (`PUT 200`, idempotent `GET` readback verified) |
| GET `/cds-services` | patient-view and order-sign, correct prefetch templates | PASS (`2` distinct services registered) |
| POST `/cds-services/hilum-patient-view` | 200, <2000 ms; active cases/receipts when present | PASS (`200`, `10.2 ms`, `0` LLM calls) |
| POST `/cds-services/hilum-order-sign` | 200, <2000 ms; contrast and renal chart evidence for case A CTA | PASS (`200`, `6.0 ms`, contrast allergy + eGFR + enoxaparin surfaced) |
| Card shape | UUID, indicator, source, detail, links; longest summary <=140 codepoints | PASS (`max_summary_chars <= 126`) |
| WintEHR dispatch | Distinct downstream POST path for each trigger | PASS (`2` separate `external_services.services` rows + 4-column `emr-postgres` reset active) |

CDS reads only patient-scoped relay rows (`HILUM_DB_URL`), prefetch and the local
synthetic seed cache. It never calls a model or FHIR endpoint. Missing patient
context returns no cards. An unavailable relay cannot establish that no urgent
finding exists: the gateway reports unavailable status and still evaluates
applicable order evidence. Review links do not acknowledge findings or authorize orders.

## SMART EHR launch

Register a public client with `SMART_CLIENT_ID` (default `hilum`) and the exact
`SMART_REDIRECT_URI` (local default `http://localhost:8170/smart/callback`).
Use the same public host for launch and callback; staging outside loopback must
use HTTPS. Use configured WintEHR bases or an exact `SMART_ALLOWED_ISSUERS`
comma-separated allowlist. If the issuer advertises a separate authorization
origin, configure `SMART_OAUTH_ORIGINS`. Never trust a browser-supplied arbitrary issuer.

1. Launch from a synthetic patient chart. Inspect the redirect from `/smart/launch`
   (or `format=json` in the same browser); confirm `response_type=code`, exact `aud`,
   `launch`, random `state`, `code_challenge_method=S256` and a 43-character
   base64url challenge. Discovery is at `{iss}/.well-known/smart-configuration`;
   local WintEHR fallback uses its API base `/oauth/authorize` and `/oauth/token`.
2. Complete authorization. The gateway redeems the code with the original verifier,
   verifies bearer access by reading the returned `Patient/{id}` at the saved audience,
   and returns verified session context with `Cache-Control: no-store`, not tokens.
   The verifier never appears in the launch URL. Validate in an offline transport
   that the challenge equals unpadded `base64url(SHA256(verifier))`.
3. Replay the callback; try an unknown state and a callback from another browser.
   Expect HTTP 400 without a second exchange. Record only outcomes, not URLs.

Pending state expires in five minutes and is capped at 1024 per store. The default
in-memory store is for a single process. For multiple workers, set
`ADAPTERS_SMART_STATE_DSN` to a private Hilum Postgres database with permission
to create `adapters_smart_state`; launches then use that shared store exclusively.

| SMART evidence | Observed |
|---|---|
| Allowed issuer, S256 challenge, correct audience | |
| Patient read verified; no-store session response | |
| Replay, foreign-browser and unknown state rejected | |

## Optional listener

With neither optional module installed, `optional_routers` is empty and no MLLP
listener is expected. With the stretch extensions installed, check their HTTP
routes, a synthetic MLLP acknowledgment on port 2575 and clean lifespan shutdown.
Record installed module names and observed result: `________________`.
