from datetime import datetime, timedelta, timezone
from uuid import uuid4
import pytest
from sqlalchemy import select
from app.models.alert import Alert
from app.models.patient import Patient
from app.models.tenant import Tenant
from app.services.episode_detection import DetectedEpisode
from app.services.episode_reconciliation import Change
from app.services.episode_persistence import apply_changes

NOW = datetime(2026, 11, 20, 10, tzinfo=timezone.utc)
RULE = 'low_spo2'


def setup_patient(db):
    tenant = Tenant(id=uuid4(), name=uuid4().hex)
    db.add(tenant)
    db.flush()
    patient = Patient(id=uuid4(), tenant_id=tenant.id, external_id=uuid4().hex,
                      timezone='UTC', consent_active=True)
    db.add(patient)
    db.flush()
    return tenant.id, patient.id


def test_create_update_noop_retract(db_session):
    db = db_session
    tenant, patient = setup_patient(db)
    events = []
    def audit(db, row, action, before, after, now):
        events.append((row.id, action))
    ep = DetectedEpisode(RULE, 'high', NOW-timedelta(minutes=10), NOW, None, NOW)
    def apply(*changes):
        return apply_changes(db, tenant, patient, RULE, changes, NOW, audit=audit)
    assert apply(Change('create', None, ep, 'open')) == 1
    row = db.scalars(select(Alert).where(Alert.patient_id == patient)).one()
    assert row.last_observation_at == NOW
    assert apply(Change('update', row.id, ep, 'open')) == 0
    closed = DetectedEpisode(RULE, 'high', ep.start, ep.qualified_at, NOW, NOW)
    assert apply(Change('update', row.id, closed, 'open')) == 1
    assert row.episode_end == NOW
    assert apply(Change('retract', row.id)) == 1
    assert row.status == 'retracted'
    assert events == [(row.id, 'create'), (row.id, 'update'), (row.id, 'retract')]


def test_audit_failure_rolls_back_alert(db_session):
    db = db_session
    tenant, patient = setup_patient(db)
    ep = DetectedEpisode(RULE, 'high', NOW, NOW, None, NOW)
    def audit(*args):
        raise RuntimeError('audit failed')
    with pytest.raises(RuntimeError, match='audit failed'):
        apply_changes(db, tenant, patient, RULE, [Change('create', None, ep, 'open')], NOW, audit=audit)
    assert db.scalars(select(Alert).where(Alert.patient_id == patient)).all() == []
