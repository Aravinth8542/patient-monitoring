"""Scheduled missing-data detection; caller commits the transaction."""
import json
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4
from sqlalchemy import select, func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from app.models.patient import Patient
from app.models.observation import Observation
from app.models.alert import Alert
from app.models.tenant import Tenant
from app.services.alert_rules import rules_for
from app.services.patient_lock import lock_patient


def evaluate_no_data_alerts(db: Session, now: datetime, *,
                            tenant_id: UUID | None = None, patient_id: UUID | None = None) -> int:
    """Evaluate every consenting patient, including those without observations.

    A missing-data episode starts at the last observation's effective time, or
    monitoring start if none exists. Ingestion reconciles existing episodes;
    this job only detects missing-data episodes.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now must be timezone-aware')
    now = now.astimezone(timezone.utc)
    last_reading = (select(
        Observation.tenant_id.label('tenant_id'),
        Observation.patient_id.label('patient_id'),
        func.max(Observation.effective_at).label('last_at'),
    ).where(Observation.effective_at <= now, Observation.received_at <= now)
     .group_by(Observation.tenant_id, Observation.patient_id).subquery())
    if patient_id is not None and tenant_id is None:
        raise ValueError("patient_id requires tenant_id")
    query = (select(Patient.tenant_id, Patient.id, Patient.monitoring_started_at,
               last_reading.c.last_at, Tenant.alert_rules)
        .join(Tenant, Tenant.id == Patient.tenant_id)
        .outerjoin(last_reading, (last_reading.c.tenant_id == Patient.tenant_id) &
                             (last_reading.c.patient_id == Patient.id))
        .where(Patient.consent_active.is_(True), Patient.monitoring_started_at <= now))
    if tenant_id is not None:
        query = query.where(Patient.tenant_id == tenant_id)
    if patient_id is not None:
        query = query.where(Patient.id == patient_id)
    patients = db.execute(query.order_by(Patient.tenant_id, Patient.id)).all()
    inserted = 0
    for tenant_id, patient_id, _, _, _ in patients:
        lock_patient(db, tenant_id, patient_id)
        # Re-read after acquiring the shared lock: ingestion may have committed
        # while the scheduler was waiting.
        current = db.execute(query.where(Patient.tenant_id == tenant_id,
                                         Patient.id == patient_id)).one_or_none()
        if current is None:
            continue
        _, _, started_at, last_at, config = current
        # An observation recorded before enrollment must not move the baseline
        # earlier than the patient's monitoring start.
        baseline = max(started_at, last_at) if last_at is not None else started_at
        for rule in rules_for(config):
            if rule['type'] != 'missing_data':
                continue
            window = timedelta(hours=int(rule['window_hours']))
            overdue = baseline <= now - window
            if not overdue:
                continue
            statement = insert(Alert).values(
                id=uuid4(), tenant_id=tenant_id, patient_id=patient_id,
                rule=rule['id'], severity=rule['severity'], status='open',
                episode_start=baseline, created_at=now,
            ).on_conflict_do_nothing(index_elements=['tenant_id','patient_id','rule','episode_start'], index_where=text("status IN ('open','acknowledged','resolved')")).returning(Alert.id)
            with db.begin_nested():
                alert_id = db.execute(statement).scalar_one_or_none()
                if alert_id is not None:
                    db.execute(text("""INSERT INTO public.audit_events
                        (tenant_id, actor_id, patient_id, action, occurred_at, reason)
                        VALUES (:tenant, '00000000-0000-0000-0000-000000000000',
                                :patient, 'alert_system_create', :now, :reason)"""),
                        {'tenant': tenant_id, 'patient': patient_id, 'now': now,
                         'reason': json.dumps({'alert_id': str(alert_id), 'changes': {
                             'before': {}, 'after': {'rule': rule['id'], 'status': 'open',
                             'severity': rule['severity'], 'episode_start': baseline}}}, default=str)})
                    inserted += 1
    return inserted
