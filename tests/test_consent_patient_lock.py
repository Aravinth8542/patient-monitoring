"""Real HTTP and PostgreSQL contention tests for patient consent locking."""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.patient_lock import lock_patient
from tests.test_authenticated_runtime_http import (
    runtime_case, NOW, headers, patient_path, upload, process_due_jobs,
)


def wait_for_blocker(c, function, blocker):
    deadline = monotonic() + 15
    with c['owner'].connect().execution_options(isolation_level='AUTOCOMMIT') as conn:
        while monotonic() < deadline:
            pid = conn.execute(text('''SELECT pid FROM pg_stat_activity
                WHERE pid <> pg_backend_pid() AND query LIKE :pattern
                AND :blocker = ANY(pg_blocking_pids(pid))'''),
                {'pattern': '%' + function + '%', 'blocker': blocker}).scalar_one_or_none()
            if pid is not None:
                return pid
            sleep(.05)
    pytest.fail(f'{function} did not wait for expected PostgreSQL session {blocker}')


def open_alert(c, client):
    assert upload(c, client).status_code == 200
    process_due_jobs(NOW)
    response = client.get(patient_path(c) + '/alerts', headers=headers(c, 'clinician'))
    assert response.status_code == 200, response.text
    alert, = [a for a in response.json()['alerts'] if a['rule'] == 'low_spo2']
    assert alert['status'] == 'open'
    return alert['id']


def test_consent_revocation_waits_for_python_patient_lock(runtime_case):
    c, client = runtime_case
    with ThreadPoolExecutor(max_workers=1) as pool:
        with Session(c['owner']) as holder:
            pid = holder.execute(text('SELECT pg_backend_pid()')).scalar_one()
            lock_patient(holder, c['tenant'], c['patient'])
            future = pool.submit(client.post, patient_path(c) + '/consent/revoke',
                                 headers=headers(c, 'clinician'))
            try:
                wait_for_blocker(c, 'app_revoke_patient_consent', pid)
                assert not future.done()
                with c['owner'].connect() as conn:
                    assert conn.execute(text('SELECT consent_active FROM patients WHERE id=:id'),
                                        {'id': c['patient']}).scalar_one() is True
            finally:
                holder.rollback()
        response = future.result(timeout=30)
    assert response.status_code == 200, response.text
    with c['owner'].connect() as conn:
        assert conn.execute(text('SELECT consent_active FROM patients WHERE id=:id'),
                            {'id': c['patient']}).scalar_one() is False


def test_consent_alert_acknowledgement_waits_for_python_patient_lock(runtime_case):
    c, client = runtime_case
    alert = open_alert(c, client)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with Session(c['owner']) as holder:
            pid = holder.execute(text('SELECT pg_backend_pid()')).scalar_one()
            lock_patient(holder, c['tenant'], c['patient'])
            future = pool.submit(client.post, f'/v1/alerts/{alert}/acknowledge',
                                 headers=headers(c, 'clinician'))
            try:
                wait_for_blocker(c, 'app_transition_alert', pid)
                assert not future.done()
            finally:
                holder.rollback()
        response = future.result(timeout=30)
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'acknowledged'


def test_consent_revocation_precedes_waiting_acknowledgement(runtime_case):
    c, client = runtime_case
    alert = open_alert(c, client)
    h = headers(c, 'clinician')
    with ThreadPoolExecutor(max_workers=2) as pool:
        with Session(c['owner']) as holder:
            pid = holder.execute(text('SELECT pg_backend_pid()')).scalar_one()
            lock_patient(holder, c['tenant'], c['patient'])
            try:
                revoke = pool.submit(client.post, patient_path(c) + '/consent/revoke', headers=h)
                revoke_pid = wait_for_blocker(c, 'app_revoke_patient_consent', pid)
                ack = pool.submit(client.post, f'/v1/alerts/{alert}/acknowledge', headers=h)
                # PostgreSQL reports earlier incompatible waiters as soft blockers.
                wait_for_blocker(c, 'app_transition_alert', revoke_pid)
                assert not revoke.done() and not ack.done()
            finally:
                holder.rollback()
        response = revoke.result(timeout=30)
        assert response.status_code == 200, response.text
        response = ack.result(timeout=30)
    assert response.status_code == 404, response.text
    assert response.json() == {'detail': 'alert_not_found'}
    with c['owner'].connect() as conn:
        row = conn.execute(text('SELECT status, acknowledged_at, acknowledged_by FROM alerts WHERE id=:id'),
                           {'id': alert}).one()
        assert tuple(row) == ('open', None, None)
        assert conn.execute(text("SELECT count(*) FROM audit_events WHERE patient_id=:id AND action='alert_acknowledge'"),
                            {'id': c['patient']}).scalar_one() == 0
