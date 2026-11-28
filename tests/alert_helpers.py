"""Database integration tests for explicit, idempotent alert evaluation."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4
from sqlalchemy import select
from app.models.tenant import Tenant
from app.models.patient import Patient
from app.models.device import Device
from app.models.observation import Observation
from app.models.alert import Alert
from app.services.episode_evaluator import plan_rule
from app.services.episode_persistence import apply_changes
from app.services.alert_rules import rules_for
from app.services.patient_lock import lock_patient

T = datetime(2026, 11, 20, 10, tzinfo=timezone.utc)


def setup_patient(db):
    tenant = Tenant(id=uuid4(), name='alert-test-' + uuid4().hex)
    db.add(tenant)
    db.flush()
    patient = Patient(id=uuid4(), tenant_id=tenant.id, external_id=uuid4().hex,
                      timezone='UTC', consent_active=True)
    db.add(patient)
    db.flush()
    device = Device(id=uuid4(), tenant_id=tenant.id, patient_id=patient.id)
    db.add(device)
    db.flush()
    return tenant, patient, device


def add_reading(db, tenant, patient, device, minute, kind, value):
    at = T + timedelta(minutes=minute)
    db.add(Observation(
        id=uuid4(), tenant_id=tenant.id, patient_id=patient.id, device_id=device.id,
        client_obs_id=uuid4().hex, type=kind, value=Decimal(str(value)),
        unit='%' if kind == 'spo2' else '/min',
        original_effective_at=at, effective_at=at, received_at=at,
        original_payload={}, clock_skew_flagged=False,
    ))


def evaluate_patient_alerts(db, tenant_id, patient_id, now):
    """Owner-backed measurement regression helper; real role/audit tested separately."""
    lock_patient(db, tenant_id, patient_id)
    patient = db.get(Patient, patient_id)
    if not patient.consent_active:
        return 0
    created = 0
    for rule in rules_for(db.get(Tenant, tenant_id).alert_rules):
        if rule['type'] == 'missing_data':
            continue
        times = db.scalars(select(Observation.effective_at).where(
            Observation.tenant_id == tenant_id, Observation.patient_id == patient_id,
            Observation.type == rule['metric'], Observation.effective_at <= now)).all()
        if times:
            changes = plan_rule(db, tenant_id, patient_id, rule, min(times), max(times), now)
            apply_changes(db, tenant_id, patient_id, rule['id'], changes, now,
                          audit=lambda *args: None)
            created += sum(c.action == 'create' for c in changes)
    return created
