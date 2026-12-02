from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.alert import Alert
from app.services.alert_rules import DEFAULT_RULES
from app.services.no_data_alerts import evaluate_no_data_alerts
from tests.alert_helpers import T, setup_patient, add_reading
from tests.test_authenticated_runtime_http import runtime_case, NOW


def test_periodic_disabled_rules(db_session):
    tenant, patient, _ = setup_patient(db_session)
    tenant.alert_rules = []
    patient.monitoring_started_at = T
    db_session.flush()
    assert evaluate_no_data_alerts(db_session, T + timedelta(days=2), tenant_id=tenant.id, patient_id=patient.id) == 0


def test_periodic_multiple_windows_and_metadata(db_session):
    tenant, patient, device = setup_patient(db_session)
    tenant.alert_rules = [dict(DEFAULT_RULES[2], id='short', window_hours=1),
                          dict(DEFAULT_RULES[2], id='long', window_hours=2)]
    patient.monitoring_started_at = T
    add_reading(db_session, tenant, patient, device, -60, 'spo2', 98)
    db_session.flush()
    def evaluate(now):
        return evaluate_no_data_alerts(db_session, now, tenant_id=tenant.id, patient_id=patient.id)
    assert evaluate(T + timedelta(hours=1, microseconds=-1)) == 0
    assert evaluate(T + timedelta(hours=1)) == 1
    assert evaluate(T + timedelta(hours=2)) == 1
    assert evaluate(T + timedelta(hours=3)) == 0
    rows = {a.rule: a for a in db_session.scalars(select(Alert).where(Alert.patient_id == patient.id))}
    assert set(rows) == {'short', 'long'}
    for name, hours in [('short', 1), ('long', 2)]:
        a = rows[name]
        assert a.episode_start == a.last_observation_at == T
        assert a.qualified_at == T + timedelta(hours=hours)
        assert a.episode_end is None and a.is_retrospective is False


def test_two_periodic_transactions_create_once(runtime_case):
    c, _ = runtime_case
    barrier = Barrier(2)
    def run():
        with Session(c['owner']) as db:
            db.execute(text("SET LOCAL lock_timeout = '10s'"))
            barrier.wait(timeout=10)
            count = evaluate_no_data_alerts(db, NOW + timedelta(days=1), tenant_id=c['tenant'], patient_id=c['patient'])
            db.commit()
            return count
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(run) for _ in range(2)]
        assert sorted(t.result(timeout=25) for t in tasks) == [0, 1]
    with c['owner'].connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM alerts WHERE patient_id=:p AND rule='no_data'"), {'p': c['patient']}).scalar_one() == 1
        assert conn.execute(text("SELECT count(*) FROM audit_events WHERE patient_id=:p AND action='alert_system_create'"), {'p': c['patient']}).scalar_one() == 1
