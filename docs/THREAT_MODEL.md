# Threat model — remote patient monitoring backend

**Scope:** Synthetic-data local Compose deployment (API, PostgreSQL, migration/seed jobs and scheduler). Devices and staff are untrusted; PostgreSQL enforces tenant boundaries. Migration/seed credentials and the periodic scheduler owner session remain privileged. This is not production security certification.

| Threat | Implemented control | Residual risk / production action |
|---|---|---|
| Stolen device token, forged upload | Hashed token authentication, signed transaction-bound device/patient scope | TLS, expiry, rotation and per-device quotas |
| Cross-tenant access or missing SQL filter | Restricted runtime role, RLS, signed tenant/staff context | Review security-definer functions and least privilege |
| Unauthorized clinician access | Care-team checks, time-limited break-glass with reason and audit | Monitor emergency access abuse |
| Revoked consent, concurrent retry or transition | Shared patient lock, refreshed consent before cached response, lifecycle recheck; patient views/export and missing-data checks honor consent | In-flight reads are not a global snapshot; revocation is not deletion |
| Duplicate upload, overload | Idempotency fingerprint, atomic writes/jobs, bounded admission and retryable 503 | Live/backlog capacity reservation, quotas and monitoring |
| Audit modification/deletion | Append-only controls, HMAC chain, protected head, audit purposes | Privileged owner can rewrite chain; external anchoring |
| Clock skew, late readings, false alerts | Original/corrected/receipt times, explicit bounds, episode reconciliation | Monitor drift and alert latency; disable TEST_MODE in production |
| Export or log disclosure | Authorized FHIR export with audit, sanitized errors/access logging and SQL parameter hiding | Scoped log tests cannot prove absence of every leak |
| Scheduler privilege or failure | Restricted queued-job processor, atomic alert/audit/job completion | Periodic missing-data evaluator still uses owner credentials; isolate and restrict it |
| Secrets and local deployment | Private `.env`, localhost port bindings, synthetic fixtures | Managed secrets, TLS, network isolation, backups and patching |

**Verification:** Authenticated runtime/RLS tests cover cross-tenant and care-team access, break-glass, audit tampering, consent revocation, blocked cached retries, patient-lock contention and lifecycle ordering. Logging and FHIR evidence are in VALIDATION.md. Final functional regression: 276 passing tests.

**Production priorities:** Dedicated least-privilege periodic evaluator, token lifecycle, external audit anchoring, monitoring, tested backups and approved retention/erasure policy. Keep generated credentials private. Full-scale performance targets remain partly unmet (PERFORMANCE.md).
