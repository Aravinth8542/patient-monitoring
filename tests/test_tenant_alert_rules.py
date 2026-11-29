"""Focused tenant configuration tests (database tests use existing fixtures)."""
from datetime import timedelta
from sqlalchemy import select
from app.models.alert import Alert
from app.services.alert_rules import Reading, DEFAULT_RULES
from app.services.episode_detection import detect_measurement
from tests.alert_helpers import evaluate_patient_alerts
from app.services.no_data_alerts import evaluate_no_data_alerts
from tests.alert_helpers import T, setup_patient, add_reading


def test_multiple_configured_rules_without_code_changes():
    """Regression coverage for rule evaluation and restricted runtime access where applicable."""
    rows=[Reading(T+timedelta(minutes=i), 'spo2', __import__('decimal').Decimal('94')) for i in (0,5,10)]
    rules=[dict(DEFAULT_RULES[0], id='clinic_spo2', value=95), dict(DEFAULT_RULES[0],id='strict_spo2',value=93)]
    assert [e.rule for e in [ep for rule in rules for ep in detect_measurement(rows, rule, T+timedelta(minutes=10))]] == ['clinic_spo2']


def test_two_tenants_use_distinct_thresholds(db_session):
    """Regression coverage for rule evaluation and restricted runtime access where applicable."""
    a, pa, da=setup_patient(db_session)
    b, pb, db=setup_patient(db_session)
    a.alert_rules=[dict(DEFAULT_RULES[0], value=92)]
    b.alert_rules=[dict(DEFAULT_RULES[0], value=95)]
    for minute in (0,5,10):
        add_reading(db_session,a,pa,da,minute,'spo2',94)
        add_reading(db_session,b,pb,db,minute,'spo2',94)
    db_session.flush()
    assert evaluate_patient_alerts(db_session,a.id,pa.id,T+timedelta(minutes=11)) == 0
    assert evaluate_patient_alerts(db_session,b.id,pb.id,T+timedelta(minutes=11)) == 1


def test_tenant_specific_no_data_window(db_session):
    """Regression coverage for rule evaluation and restricted runtime access where applicable."""
    a,pa,da=setup_patient(db_session)
    pa.monitoring_started_at = T
    a.alert_rules=[dict(DEFAULT_RULES[2], window_hours=12)]
    add_reading(db_session,a,pa,da,0,'spo2',98)
    db_session.flush()
    assert evaluate_no_data_alerts(db_session,T+timedelta(hours=11)) == 0
    assert evaluate_no_data_alerts(db_session,T+timedelta(hours=12)) == 1


def test_device_runtime_uses_tenant_threshold(db_session):
    """Regression coverage for rule evaluation and restricted runtime access where applicable."""
    from sqlalchemy import text
    from app.services.device_auth import hash_device_token
    tenant, patient, device = setup_patient(db_session)
    tenant.alert_rules = [dict(DEFAULT_RULES[0], value=95)]
    device.token_hash = hash_device_token('tenant-rule-device-token')
    for minute in (0, 5, 10):
        add_reading(db_session, tenant, patient, device, minute, 'spo2', 94)
    db_session.flush()
    db_session.execute(text('SET LOCAL ROLE patient_monitoring_runtime'))
    db_session.execute(text('SELECT public.app_authorize_device(:id,:digest)'),
        {'id': device.id, 'digest': hash_device_token('tenant-rule-device-token')})
    assert not db_session.execute(text("SELECT has_function_privilege(current_user, 'public.app_insert_device_alert(uuid,uuid,text,text,timestamptz,timestamptz)', 'EXECUTE')")).scalar_one()
    assert not db_session.execute(text("SELECT has_function_privilege(current_user, 'public.app_reconcile_device_alerts(uuid,uuid,timestamptz)', 'EXECUTE')")).scalar_one()
    db_session.execute(text('RESET ROLE'))
    assert evaluate_patient_alerts(db_session, tenant.id, patient.id, T + timedelta(minutes=11)) == 1
    assert db_session.scalar(select(Alert).where(Alert.patient_id == patient.id)).rule == 'low_spo2'
