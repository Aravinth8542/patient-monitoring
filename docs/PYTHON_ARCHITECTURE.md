# Python application and deployment architecture

Open `python_system_architecture.drawio` in [diagrams.net](https://app.diagrams.net/) for the editable, zoomable system diagram.

## Request lifecycle

1. FastAPI (`app/main.py`) mounts routers under `app/routers/`: `ingestion`, `alerts`, `aggregates`, `patients`, `staff`, `audit`, and `fhir`.
2. `app/clock.py` supplies the effective current time: normal UTC or `X-Test-Now` in TEST_MODE when supplied.
3. `app/security/` and authentication services establish device or staff authorization and database tenant context.
4. `app/services/` validates, normalizes, persists observations and queues alert evaluation.
5. PostgreSQL applies row-level security, transactional constraints, authorization functions, and audit controls.

## Ingestion pipeline

`POST /v1/devices/{device_id}/observations:batch` → device authentication → consent/tenant checks → idempotency lock → patient lock → refresh consent → cached response lookup or new batch → per-item normalization and clock-skew policy → bulk observation persistence → aggregate refresh → durable alert job and idempotency response → commit → per-item response.

The ingestion route does **not** run the complete time-only missing-data scan. That scan runs independently in the scheduler.

## Alerting and simulated time

- Normal operation: the scheduler polls pending jobs continuously while work completes, sleeping one second when no work completes and runs a missing-data check every 300 seconds, without requiring HTTP requests. Normal GET alerts reads persisted alerts.
- TEST_MODE: API routes can use `X-Test-Now` as the effective server time. The scoped replay path also processes eligible queued measurements and evaluates the requested patient's missing-data state before GET alerts returns, when TEST_MODE is enabled and the header is present. This is a deliberate test-replay behavior, not a normal production GET side effect.
- `pending_alert_processor` uses `episode_evaluator`, `episode_queries`, `episode_detection`, `episode_reconciliation`, `episode_persistence` and `system_alert_audit` to process durable jobs. The periodic `no_data_alerts` evaluator uses the same patient lock and records creation audits.

## Runtime containers

| Compose service | Purpose |
|---|---|
| `db` | PostgreSQL 17 with persistent named volume |
| `migrate` | One-shot Alembic migration runner, after database health |
| `seed` | One-shot development data seeding after migrations |
| `api` | FastAPI server, exposed on localhost port 8000 |
| `runtime-provision` | Provision restricted database roles |
| `test-db-init` / `pytest` | Isolated test setup and regression runner |
| `scheduler` | Durable alert jobs and missing-data checks, interval `NO_DATA_INTERVAL_SECONDS=300` |

`api` uses `TEST_MODE: ${TEST_MODE:-0}`; `migrate`, `seed`, and `scheduler` use `TEST_MODE: "0"` in the inspected Compose file. The scheduler uses its real clock and is not synchronized to a request's simulated time.

## Source of truth

The routers, services, Compose configuration and Alembic migrations are authoritative. The editable diagram is a high-level overview; see ARCHITECTURE.md for the transaction and recovery details.

## Scheduler optimization

The scheduler sleeps one second only when no jobs complete. `ALERT_WORKERS` defaults to 1 and supports 1–8 workers, grouping jobs by tenant/patient with one transaction per job. The missing-data evaluator reuses persisted due timestamps plus nearest boundaries; it skips the full context query only when all gaps are below the threshold and no existing alert overlaps. Otherwise it runs the original reconciliation path. See ARCHITECTURE.md.

## Final request admission and evaluation

`app/admission.py` bounds active HTTP requests and asynchronous staff waiting per Uvicorn worker. `app/database.py` separates owner, runtime and alert processor pools, checks restricted roles and uses a two-second checkout timeout. `app/main.py` maps pool timeout to retryable 503. Optional ingestion and clinician profiling remain in source and were disabled for final measurements. `episode_queries.rate_context` separates rate baselines from affected episode reconciliation; periodic missing-data processing filters due patients and rechecks under lock. The final FHIR router uses insertion transaction visibility and records dedicated export audits. See ARCHITECTURE.md and PERFORMANCE.md for limits and measured configuration.

Consent revocation and alert transitions delegate to PostgreSQL functions that share the patient advisory lock with ingestion and evaluation. Cached retries are subject to the refreshed consent check. This ordering is covered by deterministic authenticated concurrency tests.
