"""Verify alert insertion under the restricted device database role."""
from datetime import timedelta
from sqlalchemy import text, select
from app.models.alert import Alert
from tests.alert_helpers import evaluate_patient_alerts
from app.services.device_auth import hash_device_token
from tests.alert_helpers import T, setup_patient, add_reading


def test_device_runtime_can_create_alert_without_reading_alert_history(db_session):
    """Regression coverage for rule evaluation and restricted runtime access where applicable."""
    tenant, patient, device = setup_patient(db_session)
    device.token_hash = hash_device_token('alert-test-token')
    for minute in (0, 5, 10):
        add_reading(db_session, tenant, patient, device, minute, 'spo2', 90)
    db_session.flush()
    db_session.execute(text('SET LOCAL ROLE patient_monitoring_runtime'))
    db_session.execute(text('SELECT public.app_authorize_device(:id,:digest)'),
        {'id': device.id, 'digest': hash_device_token('alert-test-token')})
    now = T + timedelta(minutes=11)
    assert db_session.execute(text('SELECT count(*) FROM alerts')).scalar_one() == 0
    assert not db_session.execute(text("SELECT has_function_privilege(current_user, 'public.app_insert_device_alert(uuid,uuid,text,text,timestamptz,timestamptz)', 'EXECUTE')")).scalar_one()
    assert not db_session.execute(text("SELECT has_function_privilege(current_user, 'public.app_reconcile_device_alerts(uuid,uuid,timestamptz)', 'EXECUTE')")).scalar_one()
    db_session.execute(text('RESET ROLE'))
    assert evaluate_patient_alerts(db_session, tenant.id, patient.id, T + timedelta(minutes=11)) == 1
    assert evaluate_patient_alerts(db_session, tenant.id, patient.id, now) == 0
    assert len(db_session.scalars(select(Alert).where(Alert.patient_id == patient.id)).all()) == 1


def test_device_runtime_retracts_invalidated_spo2_episode(db_session):
    """Regression coverage for rule evaluation and restricted runtime access where applicable."""
    tenant, patient, device = setup_patient(db_session)
    device.token_hash = hash_device_token('retract-test-token')
    for minute in (0, 5, 10):
        add_reading(db_session, tenant, patient, device, minute, 'spo2', 91)
    db_session.flush()
    assert evaluate_patient_alerts(db_session, tenant.id, patient.id, T + timedelta(minutes=11)) == 1
    add_reading(db_session, tenant, patient, device, 7, 'spo2', 96)
    db_session.flush()
    db_session.execute(text('SET LOCAL ROLE patient_monitoring_runtime'))
    db_session.execute(text('SELECT public.app_authorize_device(:id,:digest)'),
        {'id': device.id, 'digest': hash_device_token('retract-test-token')})
    assert db_session.execute(text('SELECT count(*) FROM alerts')).scalar_one() == 0
    assert not db_session.execute(text("SELECT has_function_privilege(current_user, 'public.app_insert_device_alert(uuid,uuid,text,text,timestamptz,timestamptz)', 'EXECUTE')")).scalar_one()
    assert not db_session.execute(text("SELECT has_function_privilege(current_user, 'public.app_reconcile_device_alerts(uuid,uuid,timestamptz)', 'EXECUTE')")).scalar_one()
    db_session.execute(text('RESET ROLE'))
    assert evaluate_patient_alerts(db_session, tenant.id, patient.id, T + timedelta(minutes=12)) == 0
    alert = db_session.scalars(select(Alert).where(Alert.patient_id == patient.id)).one()
    assert alert.status == 'retracted'
    assert alert.retracted_at == T + timedelta(minutes=12)
    assert alert.retraction_reason == 'late_observation_correction'
