"""Exercise queued ingestion and the real restricted processor against PostgreSQL."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
import pytest
from sqlalchemy.exc import DBAPIError
from app.models.staff import StaffUser, CareTeamMembership
from app.services.staff_auth import hash_staff_token

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.config import settings
from app.database import open_alert_session
from app.main import app
from app.models.alert import Alert
from app.models.patient import Patient
from app.models.pending_alert_evaluation import PendingAlertEvaluation
from app.services.device_auth import hash_device_token
from app.services import pending_alert_processor as processor
from app.services.pending_alert_processor import process_job
from tests.alert_helpers import setup_patient


def test_queued_pipeline(monkeypatch):
    for url in (settings.database_url, settings.test_database_url,
                settings.runtime_database_url, settings.alert_database_url):
        assert url and make_url(url).database == 'patient_monitoring_test'
    assert not app.dependency_overrides
    monkeypatch.setattr(settings, 'test_mode', True)
    owner = create_engine(settings.test_database_url)
    now = datetime(2026, 11, 28, 10, 11, tzinfo=timezone.utc)
    start = now - timedelta(minutes=11)
    token = uuid4().hex
    tenants = []
    try:
        with Session(owner) as db:
            tenant, patient, device = setup_patient(db)
            other, other_patient, _ = setup_patient(db)
            device.token_hash = hash_device_token(token)
            patient.monitoring_started_at = start - timedelta(hours=1)
            tenant_id, patient_id, device_id = tenant.id, patient.id, device.id
            other_id = other_patient.id
            staff_id = uuid4()
            digest = hash_staff_token(uuid4().hex)
            db.add(StaffUser(id=staff_id, tenant_id=tenant_id, role='clinician', token_hash=digest))
            db.flush()
            db.add(CareTeamMembership(tenant_id=tenant_id, patient_id=patient_id, staff_id=staff_id))
            same_patient_id = uuid4()
            db.add(Patient(id=same_patient_id, tenant_id=tenant_id, external_id=uuid4().hex,
                           timezone='UTC', consent_active=True))
            db.flush()
            same_alert_id = uuid4()
            db.add(Alert(id=same_alert_id, tenant_id=tenant_id, patient_id=same_patient_id,
                         rule='low_spo2', severity='high', status='open', episode_start=start, created_at=now))
            other_alert_id = uuid4()
            db.add(Alert(id=other_alert_id, tenant_id=other.id, patient_id=other_id,
                         rule='low_spo2', severity='high', status='open', episode_start=start, created_at=now))
            db.commit()
            tenants = [tenant_id, other.id]

        def upload(readings, at):
            key = uuid4().hex
            with TestClient(app) as client:
                response = client.post(f'/v1/devices/{device_id}/observations:batch',
                    json={'batch_id': key, 'sent_at_device': at.isoformat(),
                          'observations': [{'client_obs_id': uuid4().hex, 'type': 'spo2',
                              'effective_at': (start + timedelta(minutes=m)).isoformat(),
                              'value': v, 'unit': '%'} for m, v in readings]},
                    headers={'Authorization': f'Bearer {token}', 'Idempotency-Key': key,
                             'X-Test-Now': at.isoformat()})
            assert response.status_code == 200, response.text
            assert [r['status'] for r in response.json()['results']] == ['accepted'] * len(readings)
            with Session(owner) as db:
                return db.scalars(select(PendingAlertEvaluation.id).where(
                    PendingAlertEvaluation.patient_id == patient_id)).one()

        def process(job, at, commit=True):
            with open_alert_session() as db:
                due = db.execute(text('SELECT * FROM public.app_due_alert_jobs(:now, 1000)'), {'now': at}).all()
                assert job in {r.id for r in due}
                assert db.execute(text('SELECT public.app_authorize_alert_job(:job)'), {'job': job}).scalar_one()
                assert db.execute(text('SELECT count(*) FROM patients WHERE id=:id'), {'id': other_id}).scalar_one() == 0
                assert process_job(db, job, tenant_id, patient_id, at)
                if commit:
                    db.commit()
                else:
                    db.rollback()

        def alerts():
            with Session(owner) as db:
                return db.scalars(select(Alert).where(Alert.patient_id == patient_id,
                    Alert.rule == 'low_spo2')).all()

        job = upload([(0, 90), (5, 90), (10, 90)], now)
        assert alerts() == []
        process(job, now, commit=False)
        assert alerts() == []
        original = processor.process_job
        def fail_after_processing(db, *args):
            result = original(db, *args)
            if args[0] == job:
                assert result
                raise RuntimeError('simulated worker failure before commit')
            return result

        with monkeypatch.context() as patch:
            patch.setattr(processor, 'process_job', fail_after_processing)
            processor.process_due_jobs(now)
        assert alerts() == []
        with Session(owner) as db:
            assert db.get(PendingAlertEvaluation, job) is not None
            assert db.execute(text('SELECT count(*) FROM audit_events WHERE tenant_id=:id AND action LIKE \'alert_system_%\''),
                              {'id': tenant_id}).scalar_one() == 0

        barrier = Barrier(2, timeout=15)
        def synchronized_job(db, *args):
            if args[0] == job:
                barrier.wait()
                db.execute(text("SET LOCAL lock_timeout = '15s'"))
            return original(db, *args)

        with monkeypatch.context() as patch:
            patch.setattr(processor, 'process_job', synchronized_job)
            with ThreadPoolExecutor(max_workers=2) as pool:
                workers = [pool.submit(processor.process_due_jobs, now) for _ in range(2)]
                for worker in workers:
                    worker.result(timeout=30)
        with Session(owner) as db:
            assert db.get(PendingAlertEvaluation, job) is None
        rows = alerts()
        assert len(rows) == 1 and rows[0].status == 'open'
        alert_id = rows[0].id
        assert rows[0].episode_start == start

        # A clinician holds the alert row while the worker starts reconciliation.
        job = upload([(9, 90)], now)
        started = Event()
        def worker():
            with open_alert_session() as db:
                db.execute(text("SET LOCAL lock_timeout = '15s'"))
                started.set()
                assert process_job(db, job, tenant_id, patient_id, now)
                db.commit()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with Session(owner) as db:
                db.execute(text('SET LOCAL ROLE patient_monitoring_runtime'))
                db.execute(text('SELECT * FROM public.app_authorize_staff(:digest)'), {'digest': digest})
                assert db.execute(text("SELECT public.app_transition_alert(:id,'acknowledge',:now)"),
                                  {'id': alert_id, 'now': now}).scalar_one() == 'acknowledged'
                future = pool.submit(worker)
                assert started.wait(10)
                db.commit()
            future.result(timeout=30)
        assert alerts()[0].status == 'acknowledged'
        assert alerts()[0].acknowledged_by == staff_id

        # Resolution during reconciliation of evidence within the reviewed interval.
        job = upload([(8, 90)], now)
        started.clear()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with Session(owner) as db:
                db.execute(text('SET LOCAL ROLE patient_monitoring_runtime'))
                db.execute(text('SELECT * FROM public.app_authorize_staff(:digest)'), {'digest': digest})
                assert db.execute(text("SELECT public.app_transition_alert(:id,'resolve',:now)"),
                                  {'id': alert_id, 'now': now}).scalar_one() == 'resolved'
                future = pool.submit(worker)
                assert started.wait(10)
                db.commit()
            future.result(timeout=30)
        assert alerts()[0].status == 'resolved'
        assert alerts()[0].resolved_by == staff_id

        job = upload([(7, 96)], now)
        with open_alert_session() as db:
            assert db.execute(text('SELECT public.app_authorize_alert_job(:job)'), {'job': job}).scalar_one()
            assert db.execute(text('SELECT count(*) FROM alerts WHERE id=:id'), {'id': other_alert_id}).scalar_one() == 0
            assert db.execute(text("UPDATE alerts SET status='resolved' WHERE id=:id"), {'id': other_alert_id}).rowcount == 0
            with pytest.raises(DBAPIError):
                with db.begin_nested():
                    db.execute(text("SELECT public.app_record_system_alert_audit(:id,'update',:now,CAST('{}' AS jsonb))"), {'id': other_alert_id, 'now': now})
            assert db.execute(text('SELECT count(*) FROM patients WHERE id=:id'), {'id': same_patient_id}).scalar_one() == 0
            assert db.execute(text('SELECT count(*) FROM alerts WHERE id=:id'), {'id': same_alert_id}).scalar_one() == 0
            assert db.execute(text("UPDATE alerts SET status='resolved' WHERE id=:id"), {'id': same_alert_id}).rowcount == 0
            with pytest.raises(DBAPIError):
                with db.begin_nested():
                    db.execute(text("SELECT public.app_record_system_alert_audit(:id,'update',:now,CAST('{}' AS jsonb))"), {'id': same_alert_id, 'now': now})
            db.commit()
            assert db.execute(text('SELECT count(*) FROM alerts WHERE id=:id'), {'id': alert_id}).scalar_one() == 0
            db.rollback()
        process(job, now)
        rows = alerts()
        assert len(rows) == 1 and rows[0].id == alert_id and rows[0].status == 'retracted'

        job = upload([(13, 96)], now)
        with open_alert_session() as db:
            due = db.execute(text('SELECT * FROM public.app_due_alert_jobs(:now, 1000)'), {'now': now}).all()
            assert job not in {r.id for r in due}
        process(job, now + timedelta(minutes=2))
        with Session(owner) as db:
            assert db.get(PendingAlertEvaluation, job) is None
            actions = db.execute(text('SELECT action FROM audit_events WHERE tenant_id=:id ORDER BY chain_sequence'), {'id': tenant_id}).scalars().all()
            assert actions.count('alert_system_create') == 1
            assert actions.count('alert_system_retract') == 1
        # The scheduled detector and queued reconciliation share the same patient.
        from app.services.no_data_alerts import evaluate_no_data_alerts
        overdue = start + timedelta(hours=25)
        with Session(owner) as db:
            assert evaluate_no_data_alerts(db, overdue, tenant_id=tenant_id, patient_id=patient_id) == 1
            assert evaluate_no_data_alerts(db, overdue, tenant_id=tenant_id, patient_id=patient_id) == 0
            missing = db.scalars(select(Alert).where(Alert.patient_id == patient_id,
                Alert.rule == 'no_data')).one()
            assert missing.status == 'open'
            assert missing.episode_start == start + timedelta(minutes=13)
            missing_id = missing.id
            db.commit()

        # A late reading disproves the original 24-hour gap.
        job = upload([(23 * 60, 98)], overdue)
        process(job, overdue)
        with Session(owner) as db:
            missing = db.get(Alert, missing_id)
            assert missing.status == 'retracted'
            assert missing.retraction_reason == 'late_observation_correction'
            assert evaluate_no_data_alerts(db, overdue, tenant_id=tenant_id, patient_id=patient_id) == 0
            assert db.execute(text("SELECT count(*) FROM audit_events WHERE tenant_id=:id AND action='alert_system_retract'"),
                              {'id': tenant_id}).scalar_one() == 2
            # The new baseline becomes overdue exactly 24 hours after the backfill.
            next_due = start + timedelta(hours=47)
            assert evaluate_no_data_alerts(db, next_due - timedelta(seconds=1), tenant_id=tenant_id, patient_id=patient_id) == 0
            assert evaluate_no_data_alerts(db, next_due, tenant_id=tenant_id, patient_id=patient_id) == 1
            assert evaluate_no_data_alerts(db, next_due, tenant_id=tenant_id, patient_id=patient_id) == 0
            db.commit()
    finally:
        try:
            if tenants:
                with owner.begin() as conn:
                    # Test-only cleanup of committed fixtures, including append-only audit rows.
                    conn.execute(text('ALTER TABLE audit_events DISABLE TRIGGER audit_no_update_delete'))
                    for tenant_id in tenants:
                        conn.execute(text('DELETE FROM ingestion_requests WHERE device_id IN (SELECT id FROM devices WHERE tenant_id=:id)'), {'id': tenant_id})
                        for table in ('audit_events', 'pending_alert_evaluations', 'alerts',
                                      'observation_hourly_aggregates', 'observation_daily_aggregates',
                                      'observations', 'devices', 'care_team_memberships', 'staff_users', 'patients', 'tenants'):
                            column = 'id' if table == 'tenants' else 'tenant_id'
                            conn.execute(text(f'DELETE FROM {table} WHERE {column}=:id'), {'id': tenant_id})
                    conn.execute(text('ALTER TABLE audit_events ENABLE TRIGGER audit_no_update_delete'))
        finally:
            owner.dispose()
