# Architecture and implementation notes

## Runtime topology

```text
Device client --authenticated batch--> FastAPI API --> PostgreSQL 17
Staff client  --authenticated reads--> FastAPI API --> PostgreSQL 17
                                                ^
Periodic scheduler --queued alerts / missing data----|
One-shot migration container --Alembic----------|
```

Docker Compose defines `db`, `migrate`, `runtime-provision`, `seed`, `test-db-init`, `pytest`, `api`, and `scheduler`. Migrations must finish before the API and scheduler start. The database persists in the named `postgres_data` volume. This is a **single-container API deployment**; no proxy or load balancer is included.

## Ingestion and time semantics

`POST /v1/devices/{device_id}/observations:batch` authenticates the device, establishes tenant context, checks patient consent, and validates individual observations and bulk persists accepted rows. The `Idempotency-Key` identifies a request; reusing it with a different payload produces a conflict. Transaction-level advisory locking serializes competing requests with the same device/key. Per-observation outcomes distinguish accepted, duplicate, and rejected entries.

Stored observations retain device-supplied time, corrected effective time, and server receipt time. Aggregate refresh targets affected UTC hour/day buckets based on **persisted effective timestamps**. Delayed readings can trigger retrospective alert reevaluation.

## Security boundaries

- PostgreSQL row-level security enforces tenant boundaries on protected data.
- HTTP runtime connections use a restricted database role, distinct from the owner/migration role.
- Device and staff authorization establish database-backed tenant/identity context.
- Staff access is constrained by role and care-team assignment; consent and emergency access have explicit handling.
- Audit events support traceability and integrity checks; they are not ordinary editable application records.

Authentication tokens and database credentials must stay out of Git. The `.env.example` contains placeholders only; real values belong in `.env` or an equivalent private secret store.

## Aggregates

Hourly and daily aggregates are materialized in PostgreSQL and refreshed when accepted observations affect a bucket. Clinician endpoints enforce access checks. The `/rollups` endpoint maps `hour` and `day` to the existing hourly/daily implementation instead of maintaining a second aggregation pipeline.

## Alert evaluation

The rule engine supports sustained thresholds, rate of change, and missing data. Tenant rule configuration is stored on the tenant. Threshold/rate evaluation is asynchronous. Ingestion atomically persists observations, rollups, idempotency response and pending evaluation job. The scheduler polls jobs continuously while work completes, sleeping one second when no work completes and independently checks missing data every 300 seconds by default.

Missing-data eligibility starts from the monitoring start or the latest relevant observation, as appropriate. Late observations may invalidate, shift, or preserve an existing missing-data episode. Alerts support acknowledgment and resolution; historical records remain available for review. Reconciliation avoids duplicating the same episode.

The worker authorizes a job under a restricted alert processor role, locks the patient, reads relevant past and subsequent observations, excludes future effective timestamps, and reconciles affected episodes. Existing episode IDs are preserved where possible; splits, merges, retractions and supersessions retain history. Future readings remain pending until eligible. Job completion and alert/audit changes commit together; failures roll back and leave work retryable. Patient locks serialize ingestion, evaluation and competing instances. Migration `234d5e6f7081` extends the same lock to consent revocation and alert transitions. Ingestion takes the idempotency lock before the patient lock and refreshes consent before cached-response lookup; alert transitions take the patient lock before the alert row lock and recheck access. The periodic missing-data scan retains its owner-backed session and records creation audits atomically; this privileged path is a residual security risk.

### Scheduler and missing-data optimization

`ALERT_WORKERS` defaults to 1 (range 1–8). With multiple workers, jobs are grouped by tenant and patient; each group is processed sequentially, with independent transactions per job. Patient advisory locks coordinate competing instances. The scheduler processor pool is sized to its worker count, without overflow.

For missing-data rules, the worker passes persisted due timestamps to `plan_rule`. The evaluator retrieves the nearest preceding and following timestamps, bounded by monitoring start and evaluation time. If every consecutive gap in this subset is strictly below the configured window and no valid alert overlaps the interval, it returns no changes. Additional readings can only shorten gaps. Otherwise the original localized evaluation expands context as needed and reconciles existing episodes. This does not replace the periodic no-data scan.

## Testing and replay

`TEST_MODE=1` enables deterministic simulated timestamps through `X-Test-Now` where supported by the application. Never enable test mode in production. Database-backed pytest coverage includes ingestion, security boundaries, aggregates, alerting, FHIR, and delayed observations. Separate scripts measure concurrent ingestion and latency. Load-test measurements are environment-specific.

## FHIR integration

`GET /fhir/Observation` returns FHIR R4 Observation search results with authorization and cursor-based pagination. The synthetic exporter writes six Observation resources and one searchset Bundle for validation without exposing real patient data. The official validator results and caveats are in `VALIDATION.md`.

## Admission and connection budgets

`app/admission.py` admits requests before body parsing and database checkout. With default runtime pool 8 plus overflow 2, each API worker admits at most 10 active requests, at most 5 non-ingestion requests, and up to 100 waiting non-ingestion requests for 400 ms. Ingestion does not wait in this queue. Saturation returns 503 with Retry-After: 1; database checkout timeout is 2 seconds. Four API workers and four scheduler workers have a configured upper budget of 62 connections (40 runtime, 8 API owner, 8 API processor, 2 scheduler owner, 4 scheduler processor), excluding transient setup and monitoring. Live and backlog ingestion are not separately classified by the server.

## Final security and historical evaluation

Signed transaction-local tenant, staff and device contexts bind identity to backend PID and transaction ID. Device policies scope access to its patient/device; clinician rollup policies compute the readable patient set once per statement. Audit verification compares the chain to a protected private head, detecting tail deletion as well as interior tampering; a privileged administrator remains trusted. FHIR export has a dedicated audit action. FHIR pagination combines keyset ordering, receipt/insertion watermarks and insertion transaction visibility; legacy rows use timestamp fallback. Consent is rechecked on each page.

Rate-of-change evaluation includes the forward influence window of late readings and separate baseline context; it expands only to affected episode boundaries as needed. Periodic missing-data evaluation uses indexed latest-reading retrieval, early due filtering and rechecks under the patient lock. Long continuous episodes can still require extended context. See PERFORMANCE.md for measured limits.

New device ingestion audit events are guarded by signed device identity, patient association and consent (`012b3c4d5e6f`). Migration `123c4d5e6f70` fills audit purposes before hashing new events, preserving historical entries. These controls do not make the privileged database owner untrusted.
