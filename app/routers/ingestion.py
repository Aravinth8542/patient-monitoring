"""Batch ingestion with device authentication and request idempotency."""
import hashlib
import os
import logging
from time import perf_counter
import json
from datetime import datetime, timezone
from uuid import UUID
from collections import defaultdict

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.clock import get_current_time
from app.database import get_db, get_runtime_db
from app.security.tenant_context import require_device_context
from app.models.device import Device
from app.models.patient import Patient
from app.models.ingestion_request import IngestionRequest
from app.schemas.observation import BatchInput, BatchOutput, ObservationPayload
from app.services.observation_service import process_batch
from app.services.patient_lock import lock_patient
from app.services.clock_skew import estimate_device_offset
from app.services.device_auth import authenticate_device
from app.services.normalization import normalize_spo2, normalize_temperature
from app.schemas.observation import SpO2Input, BodyTempInput
from app.models.observation import Observation

router = APIRouter(prefix="/v1/devices", tags=["Ingestion"])
observation_adapter = TypeAdapter(ObservationPayload)


def request_fingerprint(batch: BatchInput) -> str:
    """Stable for JSON key ordering, but deliberately retains raw numeric forms."""
    encoded = json.dumps(batch.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def lock_idempotency_key(db: Session, device_id: UUID, key: str) -> None:
    """PostgreSQL transaction-level advisory lock serializes same device/key requests."""
    digest = hashlib.sha256(f"{device_id}:{key}".encode()).digest()
    lock_id = int.from_bytes(digest[:8], "big", signed=True)
    db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})


def validation_errors(exc: ValidationError) -> list[dict]:
    # Never echo arbitrary discriminator values, extra field names or input messages.
    safe_fields = {"client_obs_id", "type", "effective_at", "value", "unit",
                   "systolic", "diastolic", "medication_ref"}
    return [{"field": error["loc"][-1] if error["loc"] and error["loc"][-1] in safe_fields else "observation",
             "message": "Invalid observation field", "type": error["type"]}
            for error in exc.errors(include_input=False, include_context=False)]


@router.post("/{device_id}/observations:batch", responses={200: {"model": BatchOutput},
    409: {"description": "Idempotency key reused with different payload"}})
def ingest_observations(
    device_id: UUID,
    batch: BatchInput,
    request: Request,
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    db: Session = Depends(get_runtime_db),
    received_at: datetime = Depends(get_current_time),

    _tenant: UUID = Depends(require_device_context),
):
    profiling = os.getenv("INGESTION_PROFILE") == "1"
    timings = {}
    started = last = perf_counter()

    def mark(stage):
        nonlocal last
        if profiling:
            now = perf_counter()
            timings[stage] = round((now - last) * 1000, 2)
            last = now

    # Capture once, before database lookups, for the entire batch.
    # Database authenticates token and establishes an unforgeable tenant context
    # before any table read. RLS stays active for the rest of the transaction.
    authorization = request.headers.get("Authorization")
    device = authenticate_device(db, db.get(Device, device_id), authorization)
    patient = db.get(Patient, device.patient_id)
    if patient is None or patient.tenant_id != device.tenant_id:
        raise HTTPException(status_code=404, detail="patient_not_found")
    if not patient.consent_active:
        raise HTTPException(status_code=403, detail="consent_inactive")

    mark("auth")
    fingerprint = request_fingerprint(batch)
    device_offset = estimate_device_offset(received_at, batch.sent_at_device)
    # Serialize competing requests using the same device/key until commit.
    lock_idempotency_key(db, device_id, idempotency_key)
    mark("idempotency_lock_and_hash")
    # Serialize all uploads and retries for this patient, across devices and API instances.
    # Lock order: idempotency key, patient, aggregate buckets.
    lock_patient(db, device.tenant_id, device.patient_id)
    mark("patient_lock")
    db.refresh(patient)
    if not patient.consent_active:
        raise HTTPException(status_code=403, detail="consent_inactive")

    previous = db.execute(select(IngestionRequest).where(
        IngestionRequest.device_id == device_id,
        IngestionRequest.idempotency_key == idempotency_key,
    )).scalar_one_or_none()
    if previous is not None:
        if previous.request_hash != fingerprint:
            raise HTTPException(status_code=409, detail="idempotency_key_reused_with_different_payload")
        return previous.response_body

    mark("idempotency_lookup")

    results = []
    accepted_ids = []
    validated = []
    for index, raw in enumerate(batch.observations):
        client_obs_id = raw.get("client_obs_id") if isinstance(raw, dict) else None
        try:
            observation = observation_adapter.validate_python(raw)
            if isinstance(observation, SpO2Input):
                normalize_spo2(observation.value, observation.unit)
            elif isinstance(observation, BodyTempInput):
                normalize_temperature(observation.value, observation.unit)
            validated.append((index, observation))

        except ValidationError as exc:
            results.append({"index": index, "client_obs_id": None,
                            "status": "rejected", "reason": "validation_error",
                            "errors": validation_errors(exc)})
        except ValueError as exc:
            results.append({"index": index, "client_obs_id": client_obs_id,
                            "status": "rejected", "reason": "invalid_value",
                            "errors": [{"field": "value", "message": str(exc), "type": "value_error"}]})

    mark("validation")
    statuses = process_batch(db, [obs for _, obs in validated], device.tenant_id,
                             device.patient_id, device.id, received_at=received_at,
                             device_offset=device_offset)
    mark("bulk_insert")
    for (index, observation), status in zip(validated, statuses):
        if isinstance(status, ValueError):
            results.append({"index": index, "client_obs_id": observation.client_obs_id,
                            "status": "rejected", "reason": "invalid_value",
                            "errors": [{"field": "value", "message": str(status), "type": "value_error"}]})
            continue
        item = {"index": index, "client_obs_id": observation.client_obs_id,
                "status": "rejected" if status == "conflicting_duplicate" else status}
        if status == "conflicting_duplicate":
            item["reason"] = status
        elif status == "duplicate":
            item["reason"] = "duplicate_observation"
        results.append(item)
        if status == "accepted":
            accepted_ids.append(observation.client_obs_id)
    results.sort(key=lambda item: item["index"])

    if accepted_ids:
        # Ensure accepted observations are available to aggregate queries.
        db.flush()

        # The effective timestamp must come from the persisted observation,
        # because observation normalization may correct the device's clock skew.
        accepted_rows = db.execute(
            select(
                Observation.client_obs_id,
                Observation.type,
                Observation.effective_at,
                Observation.id,
            ).where(
                Observation.device_id == device.id,
                Observation.client_obs_id.in_(accepted_ids),
            )
        ).all()

        hourly_buckets = {}
        daily_buckets = {}

        for obs_id, metric, effective_at, _persisted_id in accepted_rows:
            effective_utc = effective_at.astimezone(timezone.utc)

            hour = effective_utc.replace(
                minute=0, second=0, microsecond=0
            )
            day = effective_utc.replace(
                hour=0, minute=0, second=0, microsecond=0
            )

            hourly_buckets.setdefault((metric, hour), obs_id)
            daily_buckets.setdefault((metric, day), obs_id)

        # Owner-backed test sessions need the same device authorization context.
        # Production runtime connections already have authenticated context.
        if db.execute(text("SELECT current_user")).scalar_one() != "patient_monitoring_runtime":
            token = (authorization or "").removeprefix("Bearer ").strip()
            digest = hashlib.sha256(token.encode()).hexdigest()

            authorized_tenant = db.execute(
                text("SELECT public.app_authorize_device(:device_id, :digest)"),
                {"device_id": device.id, "digest": digest},
            ).scalar_one_or_none()

            if authorized_tenant != device.tenant_id:
                raise HTTPException(
                    status_code=401,
                    detail="invalid_device_credentials",
                )

        mark("aggregate_preparation")
        # Stable ordering reduces avoidable lock-order inversions.
        for bucket in sorted(hourly_buckets):
            db.execute(
                text("SELECT public.app_refresh_device_hourly(:device, :obs_id)"),
                {"device": device.id, "obs_id": hourly_buckets[bucket]},
            )

        mark("hourly")
        for bucket in sorted(daily_buckets):
            db.execute(
                text("SELECT public.app_refresh_device_daily(:device, :obs_id)"),
                {"device": device.id, "obs_id": daily_buckets[bucket]},
            )
    mark("daily")
    response = {"batch_id": batch.batch_id, "results": results}
    db.add(IngestionRequest(
        device_id=device_id, idempotency_key=idempotency_key,
        request_hash=fingerprint, response_body=response, status_code=200,
        created_at=received_at,
    ))
    # Queue persisted readings atomically with ingestion and idempotency.
    if accepted_ids:
        db.execute(text("SELECT public.app_queue_alert_job(:device, CAST(:ids AS uuid[]), :now)"),
                   {"device": device.id, "ids": [row.id for row in accepted_rows], "now": received_at})
        db.execute(text("SELECT public.app_record_device_ingestion(:count, :now)"),
                   {"count": len(accepted_ids), "now": received_at})
    mark("queue")
    db.commit()
    mark("commit")
    if profiling:
        logging.getLogger("uvicorn.error").info("ingestion_profile %s", json.dumps(timings))
    return response
