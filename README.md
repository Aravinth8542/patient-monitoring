# Remote Patient Monitoring — Backend Service

A FastAPI and PostgreSQL backend for device-originated patient observations, clinician access, time-based aggregates, alert evaluation, and FHIR R4 Observation search. Built for the Synapsis Medical backend engineering assignment.

## Features

- Authenticated bulk device ingestion with an `Idempotency-Key`, per-observation validation, duplicate handling, and original/effective/received timestamps.
- PostgreSQL tenant isolation using row-level security (RLS) and separate owner/runtime database roles.
- Staff identity and authorization, care-team access controls, consent revocation, emergency (break-glass) access, and audit records.
- Hourly and daily observation aggregates, including recomputation for delayed and out-of-order readings.
- Tenant-configurable sustained-threshold, rate-of-change, and missing-data alert rules; alert acknowledgment, resolution, and retrospective reconciliation.
- Periodic missing-data evaluation, including patients who have not yet reported observations.
- FHIR R4 Observation search and synthetic resource exports for independent validation.
- Deterministic test-clock support and scripts for concurrency and load testing.

## Stack

Python 3.12, FastAPI, Pydantic, SQLAlchemy, Alembic, PostgreSQL 17, Docker Compose, pytest. See `requirements.txt` for the precise Python dependencies.

## Quick start (Windows CMD)

Prerequisites: Docker Desktop with Compose and a project `.env` file. Create `.env` from `.env.example`, replace placeholder credentials, and keep `.env` private. Configure the owner and restricted runtime URLs, and add `ALERT_DATABASE_URL=postgresql+psycopg://patient_monitoring_alert_processor:YOUR_PASSWORD@127.0.0.1:5433/patient_monitoring` (replace the placeholder). This setting is already included in `.env.example`; replace its placeholder password.

```cmd
copy .env.example .env
docker compose config --quiet
docker compose up -d --build
docker compose ps -a
curl http://127.0.0.1:8000/health
```

Edit `.env` **before** starting Compose. The expected health response is `{"status":"healthy"}`. The `migrate` service runs Alembic and exits successfully; `db`, `api`, and `scheduler` remain running. PostgreSQL is mapped to localhost port 5433 and the API to localhost port 8000. Interactive API documentation is available at `http://127.0.0.1:8000/docs`.

The scheduler polls durable alert jobs continuously while work completes, sleeping one second when no work completes and runs the missing-data check periodically. It is a separate Compose service, not an additional public API. **Do not run `docker compose down -v` unless you intentionally want to delete the PostgreSQL volume.**

## API overview

| Method | Endpoint | Purpose |
| --- | --- | --- |
| GET | `/health` | Health check |
| POST | `/v1/devices/{device_id}/observations:batch` | Authenticated bulk ingestion; requires `Idempotency-Key` |
| GET | `/v1/staff/me` | Authenticated staff identity |
| GET | `/v1/patients/{patient_id}` | Authorized patient lookup |
| POST | `/v1/patients/{patient_id}/consent/revoke` | Revoke consent |
| POST | `/v1/patients/{patient_id}/break-glass` | Request emergency access |
| GET | `/v1/patients/{patient_id}/aggregates/hourly` | Hourly aggregates |
| GET | `/v1/patients/{patient_id}/aggregates/daily` | Daily aggregates |
| GET | `/v1/patients/{patient_id}/rollups` | Aggregate rollups; `granularity=hour` or `day` |
| GET | `/v1/patients/{patient_id}/alerts` | Patient alerts |
| POST | `/v1/alerts/{alert_id}/acknowledge` | Acknowledge alert |
| POST | `/v1/alerts/{alert_id}/resolve` | Resolve alert |
| GET | `/v1/audit/events` | Audit event query |
| GET | `/v1/audit/verify` | Audit-chain verification |
| GET | `/fhir/Observation` | FHIR R4 Observation search |

Protected endpoints require appropriate authentication and authorization. Use `/docs` for request schemas, query parameters, and response shapes. The FHIR endpoint supports patient, code, date, sort, count, and cursor-based pagination within the implemented constraints.

## Data and alert behavior

The ingestion pipeline stores both the device-supplied and corrected effective time, as well as receipt time. Late readings update the affected hourly and daily UTC aggregate buckets (a day is midnight-to-midnight UTC). Ingestion takes the idempotency lock then the patient lock and rechecks consent before returning even a cached response. Revocation and alert transitions use the same transaction-level patient lock. Ingestion commits a durable alert job with the observations, rollups and idempotency response. The scheduler reconciles affected episodes asynchronously, preserving history and recording system audits. Missing-data checks also run without new HTTP traffic and honor consent and tenant-configured windows.

Default rules are defined in `app/services/alert_rules.py`:

- `low_spo2`: sustained SpO₂ below 92, with three readings spanning at least ten minutes.
- `hr_rise`: heart-rate rise of at least 30 within 15 minutes.
- `no_data`: 24 hours without observations.

Tenants may supply their own supported rule configuration; an explicit empty list disables configured rules for that tenant.

## Verification

From the project root:

```cmd
docker compose --profile test run --build --rm pytest
python -m scripts.export_fhir_validation_samples
python -m scripts.load_test --requests 200 --concurrency 5 --batch-size 50
```

Use the default Compose pytest command to preserve test database routing. Provision synthetic load devices first with `python -m scripts.seed_load_devices` if needed. Keep `load-devices.json` and generated credential files private.

**Historical baseline (28 November 2026):** 175 tests passed on a fresh PostgreSQL volume; migrations, runtime provisioning, seed, test initialization and API health succeeded. Two API instances were separately verified with 2,010 persisted observations, one alert episode, one creation audit and correct hourly/daily counts and sums. Scheduler restart recovery was also verified. See [PERFORMANCE.md](PERFORMANCE.md) and [VALIDATION.md](VALIDATION.md).

**Final functional regression (2 December):** 276 tests passed after migration `234d5e6f7081`; three opt-in history benchmarks are excluded by default. Earlier fresh-volume validation at `e8f901a2b3c4` passed 233 tests and verified seed counts of 2 tenants, 3 clinicians, 20 patients and 20 devices. Generated OpenAPI 3.1.0 exposes 16 paths. Authenticated alert visibility was 1.156 seconds at normal load and 7.109 seconds in a single overlapping-load probe. Terminology-enabled FHIR validation of seven HTTP exports returned zero errors (20 warnings, 12 notes). `ALERT_WORKERS` defaults to 1 (1–8); measured scale tests used `ALERT_WORKERS=4` and `WEB_CONCURRENCY=4`.

**Test clock:** Set `TEST_MODE=1` for the API to interpret `X-Test-Now` (ISO-8601) as effective server time for request processing. In normal mode, the scheduler independently evaluates missing-data alerts every 300 seconds. In test mode, `GET /v1/patients/{patient_id}/alerts` with `X-Test-Now` also processes eligible queued measurements and performs a patient-scoped missing-data evaluation before reading alerts. This is a deterministic replay accommodation, not a production GET side effect. The scheduler itself uses real time and does not inherit a request header. Restore `TEST_MODE=0` after replay testing.

**AI coding tools:** ChatGPT was used to assist with architecture discussion, code review, debugging, test design, and documentation. Generated suggestions were integrated and verified using local tests and manual checks. I take responsibility for the implementation and its technical decisions.

See [VALIDATION.md](VALIDATION.md) for the reported FHIR validator results and reproduction commands, [ARCHITECTURE.md](ARCHITECTURE.md) for design notes, [docs/DATABASE.md](docs/DATABASE.md) and [docs/PYTHON_ARCHITECTURE.md](docs/PYTHON_ARCHITECTURE.md) for editable architecture diagrams, and [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md) for the threat model.

## Scope and limitations

**FHIR pagination concurrency limitation:** Cursor-based pagination prevents skipping or repeating existing observations when late data arrives. Receipt-time and insertion-time watermarks exclude ordinary late uploads, including uploads with identical simulated receipt timestamps. Insertion transaction IDs and PostgreSQL snapshot visibility also exclude newly inserted rows from transactions not visible on the first page. Legacy rows without insertion IDs retain the timestamp-watermark fallback. This is a stable insertion view, not a general historical MVCC snapshot of mutable data; authorization is checked on each page. Restart old cursors after upgrading.

**Future-dated observations:** Readings up to five minutes ahead of server time are accepted to accommodate minor device clock skew. These readings immediately contribute to aggregates but are excluded from alert evaluation until their effective timestamps. Delaying aggregation would require additional scheduled recalculation, while rejecting all future readings could discard valid data. The current approach is an intentional trade-off.

### Performance and production scope

Earlier standalone steady ingestion met the target; final-revision runs did not meet all delivery and latency targets. Standalone daily and alert queries met 500 ms P95, hourly and combined clinician queries did not. Both corrected full-scale reconnect runs failed; the best (40/20 workers) accepted 9.37M of 13.2M observations, with live scheduled P95 5.09 s. Rate-of-change retrieval uses condition-based episode boundaries and separate baseline context; exceptionally long qualifying episodes can still require extended retrieval. Monthly UTC partitions, a 12-month raw retention policy and separate live/backlog capacity are proposed, not implemented. See [PERFORMANCE.md](PERFORMANCE.md) for measurements and decisions. Default Compose uses one API container; set `WEB_CONCURRENCY=4` and `ALERT_WORKERS=4` for the measured configuration; the isolated two-instance configuration verifies shared database correctness, not production load balancing. Consent revocation blocks access and new ingestion; it is not physical deletion. A production retention and erasure policy remains to be implemented.
