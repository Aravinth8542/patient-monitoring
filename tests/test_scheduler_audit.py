from datetime import timedelta
import json
import pytest
from sqlalchemy import select, text
from app.models.alert import Alert
from app.services.no_data_alerts import evaluate_no_data_alerts
from tests.alert_helpers import T, setup_patient


def test_scheduler_creation_audit_once(db_session):
    tenant, patient, _ = setup_patient(db_session)
    patient.monitoring_started_at = T
    db_session.flush()
    now = T + timedelta(hours=24)
    for expected in (1, 0):
        assert evaluate_no_data_alerts(db_session, now, tenant_id=tenant.id, patient_id=patient.id) == expected
    alert = db_session.scalar(select(Alert).where(Alert.patient_id == patient.id))
    events = db_session.execute(text("SELECT actor_id, reason, event_hash FROM audit_events WHERE patient_id=:p AND action='alert_system_create'"), {'p': patient.id}).all()
    assert len(events) == 1
    assert events[0].actor_id.int == 0
    assert json.loads(events[0].reason)['alert_id'] == str(alert.id)
    assert events[0].event_hash


def test_scheduler_audit_failure_rolls_back_alert(db_session, monkeypatch):
    tenant, patient, _ = setup_patient(db_session)
    patient.monitoring_started_at = T
    db_session.flush()
    execute = db_session.execute
    def fail(statement, *args, **kwargs):
        if 'INSERT INTO public.audit_events' in str(statement):
            raise RuntimeError('simulated audit failure')
        return execute(statement, *args, **kwargs)
    monkeypatch.setattr(db_session, 'execute', fail)
    with pytest.raises(RuntimeError, match='simulated audit failure'):
        evaluate_no_data_alerts(db_session, T + timedelta(hours=24), tenant_id=tenant.id, patient_id=patient.id)
    assert db_session.scalar(select(Alert).where(Alert.patient_id == patient.id)) is None


def test_revoked_patient_has_no_scheduler_audit(db_session):
    tenant, patient, _ = setup_patient(db_session)
    patient.monitoring_started_at = T
    patient.consent_active = False
    db_session.flush()
    assert evaluate_no_data_alerts(db_session, T + timedelta(hours=24), tenant_id=tenant.id, patient_id=patient.id) == 0
    assert db_session.execute(text("SELECT count(*) FROM audit_events WHERE patient_id=:p AND action='alert_system_create'"), {'p': patient.id}).scalar_one() == 0
