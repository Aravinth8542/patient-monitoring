"""Real restricted worker and ingestion transactions contend on the patient lock."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.config import settings
from app.database import open_alert_session
from app.main import app
from app.routers import ingestion
from app.services import pending_alert_processor as processor
from app.services.device_auth import hash_device_token
from tests.alert_helpers import setup_patient
from tests.test_bulk_ingestion import NOW, statuses


@pytest.mark.parametrize('first', ['worker', 'ingestion'])
def test_worker_ingestion_contention(monkeypatch, first):
    for url in (settings.database_url, settings.test_database_url,
                settings.runtime_database_url, settings.alert_database_url):
        assert url and make_url(url).database == 'patient_monitoring_test'
    assert not app.dependency_overrides
    monkeypatch.setattr(settings, 'test_mode', True)
    owner = create_engine(settings.test_database_url)
    tenant_id = None
    token = uuid4().hex
    start = NOW - timedelta(minutes=10)
    held, entered, release = Event(), Event(), Event()
    pids = {}
    try:
        with Session(owner) as db:
            t,p,d = setup_patient(db)
            tenant_id, patient_id, device_id = t.id,p.id,d.id
            d.token_hash = hash_device_token(token)
            p.monitoring_started_at = start - timedelta(hours=1)
            db.commit()

        def upload(key, minutes):
            with TestClient(app) as client:
                return client.post(f'/v1/devices/{device_id}/observations:batch',
                    headers={'Authorization': f'Bearer {token}', 'Idempotency-Key': key,
                             'X-Test-Now': NOW.isoformat()},
                    json={'batch_id': key, 'sent_at_device': NOW.isoformat(),
                          'observations': [dict(client_obs_id=f'{key}-{m}', type='spo2',
                              value=90, unit='%', effective_at=(start+timedelta(minutes=m)).isoformat())
                              for m in minutes]})

        assert statuses(upload('seed', [0,5,10])) == ['accepted']*3
        with Session(owner) as db:
            job = db.execute(text('SELECT id FROM pending_alert_evaluations WHERE patient_id=:id'), {'id':patient_id}).scalar_one()

        def instrument(original, who):
            def wrapped(db, tenant, patient):
                db.execute(text("SET LOCAL lock_timeout = '25s'"))
                pids[who] = db.execute(text('SELECT pg_backend_pid()')).scalar_one()
                if who != first:
                    entered.set()
                original(db, tenant, patient)
                if who == first:
                    held.set()
                    assert release.wait(20), 'holder was not released'
            return wrapped

        def worker():
            with open_alert_session() as db:
                assert processor.process_job(db, job, tenant_id, patient_id, NOW)
                db.commit()

        with monkeypatch.context() as patch:
            patch.setattr(ingestion, 'lock_patient', instrument(ingestion.lock_patient, 'ingestion'))
            patch.setattr(processor, 'lock_patient', instrument(processor.lock_patient, 'worker'))
            tasks = {'worker': worker, 'ingestion': lambda: upload('late', [7])}
            second = 'ingestion' if first == 'worker' else 'worker'
            with ThreadPoolExecutor(max_workers=2) as pool:
                a = pool.submit(tasks[first])
                try:
                    assert held.wait(15)
                    b = pool.submit(tasks[second])
                    assert entered.wait(15)
                    deadline = monotonic()+10
                    with owner.connect() as conn:
                        while monotonic() < deadline:
                            blockers = conn.execute(text('SELECT pg_blocking_pids(:pid)'), {'pid':pids[second]}).scalar_one()
                            if pids[first] in blockers:
                                break
                            sleep(.05)
                        else:
                            pytest.fail('expected PostgreSQL lock contention')
                        assert conn.execute(text('SELECT count(*) FROM observations WHERE patient_id=:id'), {'id':patient_id}).scalar_one() == 3
                        assert conn.execute(text('SELECT count(*) FROM pending_alert_evaluations WHERE patient_id=:id'), {'id':patient_id}).scalar_one() == 1
                        assert conn.execute(text('SELECT count(*) FROM alerts WHERE patient_id=:id'), {'id':patient_id}).scalar_one() == 0
                    assert not b.done()
                finally:
                    release.set()
                results = {first:a.result(timeout=30), second:b.result(timeout=30)}
                assert statuses(results['ingestion']) == ['accepted']

        with Session(owner) as db:
            remaining = db.execute(text('SELECT id FROM pending_alert_evaluations WHERE patient_id=:id'), {'id':patient_id}).scalar_one()
            assert remaining != job
        with open_alert_session() as db:
            assert processor.process_job(db, remaining, tenant_id, patient_id, NOW)
            db.commit()
        with open_alert_session() as db:
            assert not processor.process_job(db, remaining, tenant_id, patient_id, NOW)
            db.commit()
        with Session(owner) as db:
            params = {'id':patient_id}
            assert db.execute(text('SELECT count(*) FROM observations WHERE patient_id=:id'), params).scalar_one() == 4
            assert db.execute(text('SELECT count(*) FROM pending_alert_evaluations WHERE patient_id=:id'), params).scalar_one() == 0
            assert db.execute(text("SELECT status FROM alerts WHERE patient_id=:id AND rule='low_spo2'"), params).scalar_one() == 'open'
            assert db.execute(text("SELECT count(*) FROM audit_events WHERE tenant_id=:id AND action='alert_system_create'"), {'id':tenant_id}).scalar_one() == 1
    finally:
        release.set()
        try:
            if tenant_id is not None:
                with owner.begin() as conn:
                    conn.execute(text('ALTER TABLE audit_events DISABLE TRIGGER audit_no_update_delete'))
                    conn.execute(text('DELETE FROM ingestion_requests WHERE device_id IN (SELECT id FROM devices WHERE tenant_id=:id)'), {'id':tenant_id})
                    for table in ('audit_events','pending_alert_evaluations','alerts','observation_hourly_aggregates','observation_daily_aggregates','observations','devices','patients','tenants'):
                        column = 'id' if table == 'tenants' else 'tenant_id'
                        conn.execute(text(f'DELETE FROM {table} WHERE {column}=:id'), {'id':tenant_id})
                    conn.execute(text('ALTER TABLE audit_events ENABLE TRIGGER audit_no_update_delete'))
        finally:
            owner.dispose()
