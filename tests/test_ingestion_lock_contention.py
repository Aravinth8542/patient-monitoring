"""Verify actual PostgreSQL blocking and consent recheck on the bulk path."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.config import settings
from app.main import app
from app.routers import ingestion
from app.services.patient_lock import lock_patient
from app.services.device_auth import hash_device_token
from tests.alert_helpers import setup_patient
from tests.test_bulk_ingestion import NOW, reading, snapshot, statuses
from tests.test_ingestion import seed_device
from tests.test_batch_aggregate_optimization import post_batch


def test_empty_bulk_batch(api_client, db_session):
    device = seed_device(db_session)
    assert post_batch(api_client, device.id, 'empty', []).status_code == 422
    assert snapshot(db_session, device.patient_id) == ([], [])


@pytest.mark.parametrize('revoke', [False, True])
def test_ingestion_waits_for_patient_lock(monkeypatch, revoke):
    for url in (settings.database_url, settings.test_database_url,
                settings.runtime_database_url, settings.alert_database_url):
        assert url and make_url(url).database == 'patient_monitoring_test'
    assert not app.dependency_overrides
    monkeypatch.setattr(settings, 'test_mode', True)
    owner = create_engine(settings.test_database_url)
    tenant_id = None
    entered = Event()
    pids = []
    original = ingestion.lock_patient

    def observe_lock(db, tenant, patient):
        pids.append(db.execute(text('SELECT pg_backend_pid()')).scalar_one())
        entered.set()
        return original(db, tenant, patient)

    monkeypatch.setattr(ingestion, 'lock_patient', observe_lock)
    try:
        with Session(owner) as db:
            t, p, d = setup_patient(db)
            tenant_id, patient_id, device_id = t.id, p.id, d.id
            token = uuid4().hex
            d.token_hash = hash_device_token(token)
            db.commit()

        def upload():
            with TestClient(app) as client:
                return client.post(f'/v1/devices/{device_id}/observations:batch',
                    headers={'Authorization': f'Bearer {token}', 'Idempotency-Key': 'locked',
                             'X-Test-Now': NOW.isoformat()},
                    json={'batch_id': 'locked', 'sent_at_device': NOW.isoformat(),
                          'observations': [dict(reading('a'), effective_at=NOW.isoformat())]})

        with ThreadPoolExecutor(max_workers=1) as pool:
            with Session(owner) as holder:
                holder_pid = holder.execute(text('SELECT pg_backend_pid()')).scalar_one()
                lock_patient(holder, tenant_id, patient_id)
                future = pool.submit(upload)
                try:
                    assert entered.wait(15), 'request did not reach patient lock'
                    deadline = monotonic() + 15
                    with owner.connect() as observer:
                        while monotonic() < deadline:
                            blockers = observer.execute(text('SELECT pg_blocking_pids(:pid)'), {'pid': pids[0]}).scalar_one()
                            if holder_pid in blockers:
                                break
                            sleep(.05)
                        else:
                            pytest.fail('PostgreSQL did not report expected blocking')
                    assert not future.done()
                    if revoke:
                        holder.execute(text('UPDATE patients SET consent_active=false WHERE id=:id'), {'id': patient_id})
                    holder.commit()
                finally:
                    holder.rollback()
            response = future.result(timeout=30)
        with Session(owner) as db:
            rows, jobs = snapshot(db, patient_id)
            count = db.execute(text('SELECT count(*) FROM ingestion_requests WHERE device_id=:id'), {'id': device_id}).scalar_one()
            if revoke:
                assert response.status_code == 403, response.text
                assert response.json()['detail'] == 'consent_inactive'
                assert not rows and not jobs and count == 0
            else:
                assert statuses(response) == ['accepted']
                assert len(rows) == len(jobs) == count == 1
    finally:
        try:
            if tenant_id is not None:
                with owner.begin() as conn:
                    # Only committed synthetic fixtures in the isolated test database.
                    assert conn.execute(text('SELECT current_database()')).scalar_one() == 'patient_monitoring_test'
                    conn.execute(text('ALTER TABLE audit_events DISABLE TRIGGER audit_no_update_delete'))
                    conn.execute(text('DELETE FROM audit_events WHERE tenant_id=:id'), {'id': tenant_id})
                    conn.execute(text('ALTER TABLE audit_events ENABLE TRIGGER audit_no_update_delete'))
                    conn.execute(text('DELETE FROM ingestion_requests WHERE device_id IN (SELECT id FROM devices WHERE tenant_id=:id)'), {'id': tenant_id})
                    for table in ('pending_alert_evaluations','observation_hourly_aggregates','observation_daily_aggregates','observations','devices','patients','tenants'):
                        column = 'id' if table == 'tenants' else 'tenant_id'
                        conn.execute(text(f'DELETE FROM {table} WHERE {column}=:id'), {'id': tenant_id})
        finally:
            owner.dispose()
