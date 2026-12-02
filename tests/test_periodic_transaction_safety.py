"""Deterministic interleavings against committed data and real HTTP authentication."""
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services import no_data_alerts as periodic
from tests.test_authenticated_runtime_http import runtime_case, NOW, headers, patient_path, upload


@pytest.mark.parametrize('operation', ['ingestion', 'revocation'])
def test_periodic_rechecks_committed_change(runtime_case, monkeypatch, operation):
    c, client = runtime_case
    selected, resume = Event(), Event()
    real_lock = periodic.lock_patient

    def pause_before_lock(db, tenant_id, patient_id):
        selected.set()
        assert resume.wait(15), 'Timed out waiting for concurrent request'
        real_lock(db, tenant_id, patient_id)

    monkeypatch.setattr(periodic, 'lock_patient', pause_before_lock)
    # At NOW+23h the enrollment baseline is exactly 24h old, but a
    # reading uploaded at NOW is only 23h old.
    def evaluate():
        with Session(c['owner']) as db:
            db.execute(text("SET LOCAL lock_timeout = '10s'"))
            count = periodic.evaluate_no_data_alerts(db, NOW + timedelta(hours=23),
                tenant_id=c['tenant'], patient_id=c['patient'])
            db.commit()
            return count

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(evaluate)
        try:
            assert selected.wait(10), 'Scheduler did not select due patient'
            if operation == 'ingestion':
                assert upload(c, client).status_code == 200
            else:
                response = client.post(patient_path(c) + '/consent/revoke',
                                       headers=headers(c, 'clinician'))
                assert response.status_code == 200
        finally:
            resume.set()
        assert future.result(timeout=20) == 0
    with c['owner'].connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM alerts WHERE patient_id=:p AND rule='no_data'"), {'p': c['patient']}).scalar_one() == 0
        assert conn.execute(text("SELECT count(*) FROM audit_events WHERE patient_id=:p AND action='alert_system_create'"), {'p': c['patient']}).scalar_one() == 0


def test_periodic_audit_failure_rolls_back_and_retry(runtime_case, monkeypatch):
    c, _ = runtime_case
    now = NOW + timedelta(hours=23)
    scope = dict(tenant_id=c['tenant'], patient_id=c['patient'])
    with Session(c['owner']) as db:
        execute = db.execute
        def fail_audit(statement, *args, **kwargs):
            if 'INSERT INTO public.audit_events' in str(statement):
                # A real database error inside the alert/audit savepoint.
                return execute(text('SELECT 1 / 0'))
            return execute(statement, *args, **kwargs)
        from sqlalchemy.exc import DBAPIError
        with monkeypatch.context() as patch:
            patch.setattr(db, 'execute', fail_audit)
            with pytest.raises(DBAPIError):
                periodic.evaluate_no_data_alerts(db, now, **scope)
        # Even if the caller commits after catching the error, the failed
        # alert/audit pair must not survive its savepoint.
        db.commit()
    def counts():
        with c['owner'].connect() as conn:
            return tuple(conn.execute(text(sql), {'p': c['patient']}).scalar_one() for sql in (
                "SELECT count(*) FROM alerts WHERE patient_id=:p AND rule='no_data'",
                "SELECT count(*) FROM audit_events WHERE patient_id=:p AND action='alert_system_create'"))
    assert counts() == (0, 0)
    for expected in (1, 0):
        with Session(c['owner']) as db:
            assert periodic.evaluate_no_data_alerts(db, now, **scope) == expected
            db.commit()
    assert counts() == (1, 1)
