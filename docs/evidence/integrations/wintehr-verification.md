# WintEHR integration verification

**Scope:** Synthetic charts only. The historical staging observations below
(`923afeb`, HAPI `:8888/fhir`, adapters gateway `:8170`) cover direct requests.
Neither WintEHR-originated hook dispatch has been verified. Keep DSNs, chart
text, token responses, OAuth callback URLs, and cookies out of evidence.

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
| hilum-patient-view | patient-view | Not recorded | Not recorded |
| hilum-order-sign | order-sign | Not recorded | Not recorded |

`register` upserts the routes and performs the guarded reset in one registry
transaction. It then PUTs and independently GETs `/PlanDefinition/{service.id}`
for each service. The stored resource must have the expected type, ID, active
status, named-event trigger, and extensions, including `external-service-id`,
`hook-service-id`, and `hook-type`. Attach the registry and HAPI readbacks
separately. A failed plan check exits nonzero; the registry already committed.
Resolve the HAPI failure and rerun `register` without deleting unrelated routes.

For a persistent repair, use `cli reset`. Its UPDATE must return exactly the two
canonical `cds_hooks` parent UUIDs. Before commit, a wider **read-only** check
inspects all children of those parents and any CDS parent matching the legacy
name/URL criteria or serving either canonical `hook_service_id`. A missing,
extra, or misrouted row rolls back the transaction. Both parents must have
`auto_disabled = false`, `auto_disabled_at IS NULL`, `consecutive_failures = 0`
and `status = 'active'`. Inspect ambiguous routes; do not reset them by name
or port. `cli sql` prints a preview only, ending in `ROLLBACK;`; it does not
publish HAPI plans. No live reset receipt is attached here.

## HAPI write/readback and CDS Hooks

From the host, with case A seeded (`Patient/syn-patient-casea`):

```sh
python -m integrations.wintehr.cli verify --gateway http://localhost:8170 \
  --evidence docs/evidence/integrations/wintehr-staging.json
```

Use a `.md` suffix for a Markdown report instead. A failed HTTP or content check
is recorded as a failure and the CLI exits nonzero. The probe requires a `4.0.1`
R4 CapabilityStatement at `/metadata`,
PUTs a **draft proposal** at `ServiceRequest/syn-hilum-w2-probe`, and GETs the
same resource, including a fresh per-run identifier. It never signs an order.
The host gateway is the direct CDS endpoint. Its POST requests supply **no prefetch**;
cached chart evidence is permitted. An HTTP 200 with `Live case status unavailable`
retains card counts and timing but sets `lookup_available: false`, fails the
affected check and exits nonzero. No warning means only **no outage reported**.
For a positive control, pass `--expected-thread-id <already-open-synthetic-Cat-1-UUID>`.
Each hook must return a critical card with a `Review case` link for that exact
thread. The verifier never creates or acknowledges a gate.

| Check | Acceptance criterion | Observed |
|---|---|---|
| GET `/health` and `/healthz` | 200; contract `1.1.0`, each <100 ms | PASS (`200`, `<5 ms`) |
| HAPI metadata | 200 CapabilityStatement, FHIR `4.0.1` | PASS (`200`, FHIR R4 `4.0.1`) |
| HAPI write / readback | PUT 200/201; GET 200 with matching draft and run ID | PASS (`PUT 200`, idempotent `GET` readback verified) |
| Direct gateway GET `/cds-services` | Both hooks and their prefetch templates | PASS (two services advertised; not registry readback) |
| Direct gateway POST `/cds-services/hilum-patient-view` | 200, <2000 ms; no lookup outage | Historical `200`, `10.2 ms`; lookup availability not recorded |
| Direct gateway POST `/cds-services/hilum-order-sign` | 200, <2000 ms; no lookup outage; distinct contrast-allergy and Case A quantitative eGFR cards | Historical `200`, `6.0 ms`, contrast allergy + eGFR + enoxaparin surfaced; lookup availability not recorded |
| Card shape | UUID, indicator, source, detail, links; longest summary <=140 codepoints | PASS (`max_summary_chars <= 126`) |
| WintEHR chart open | Correlated gateway POST `/cds-services/hilum-patient-view` | NOT VERIFIED |
| WintEHR unsigned order-sign preview | Correlated gateway POST `/cds-services/hilum-order-sign` | NOT VERIFIED |

`upstream_dispatch: "not_verified"` is independent of the direct verifier's
`ok`. The direct timings above measure verifier request to gateway response,
not clinician click to card. Only the live-stack owner should exercise the two
WintEHR triggers. For each, match the EHR event to its gateway request by a
redacted correlation ID and retain method/path, status, duration, and timing
boundary. Mark only the matched trigger observed; registry rows, HAPI plans,
direct POSTs or a nearby uncorrelated request are not dispatch evidence.

CDS reads only patient-scoped relay rows (`HILUM_DB_URL`), prefetch and the local
synthetic seed cache. It never calls a model or FHIR endpoint. Missing patient
context returns no cards; an explicitly mismatched hook returns 400. Prefetch
references and draft subjects must match the context patient, either relatively
or under the configured FHIR base, never a request-supplied foreign base.
An unavailable relay cannot establish that no urgent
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
| Allowed issuer, S256 challenge, correct audience | NOT RECORDED (unit-tested in offline pytest; live WintEHR launch not recorded) |
| Patient read verified; no-store session response | NOT RECORDED (unit-tested in offline pytest; live WintEHR launch not recorded) |
| Replay, foreign-browser, and unknown state rejected | NOT RECORDED (unit-tested in offline pytest; live WintEHR launch not recorded) |

## Optional listener

With neither optional module installed, `optional_routers` is empty and no MLLP
listener is expected. With the stretch extensions installed, check their HTTP
routes, a synthetic MLLP acknowledgment on port 2575, and clean lifespan shutdown.
Installed module names and observed result: `NOT RECORDED` (optional MLLP listener run not recorded in this staging capture).
