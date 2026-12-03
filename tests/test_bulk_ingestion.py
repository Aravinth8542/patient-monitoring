"""Regression coverage for bulk persistence and authenticated overlapping uploads."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.main import app
from app.models.device import Device
from app.models.observation import Observation
from app.models.hourly_aggregate import HourlyAggregate
from app.models.daily_aggregate import DailyAggregate
from app.models.pending_alert_evaluation import PendingAlertEvaluation
from app.services.device_auth import hash_device_token
from app.services import observation_service as service
from tests.alert_helpers import setup_patient
from tests.test_ingestion import seed_device
from tests.test_batch_aggregate_optimization import post_batch

NOW = datetime(2026, 11, 28, 10, 15, tzinfo=timezone.utc)


def reading(key, value=80):
    return dict(client_obs_id=key, type='heart_rate', value=value, unit='/min',
                effective_at='2026-11-19T10:00:00+05:30')


def statuses(response):
    assert response.status_code == 200, response.text
    items = response.json()['results']
    assert [item['index'] for item in items] == list(range(len(items)))
    for item in items:
        if item.get('reason') == 'duplicate_observation' or item['status'] == 'duplicate':
            assert item['status'] == 'duplicate'
            assert item.get('reason') == 'duplicate_observation'
    return [item.get('reason', item['status']) for item in items]


def snapshot(db, patient_id):
    rows = db.scalars(select(Observation).where(Observation.patient_id == patient_id)).all()
    jobs = db.scalars(select(PendingAlertEvaluation).where(PendingAlertEvaluation.patient_id == patient_id)).all()
    for model in (HourlyAggregate, DailyAggregate):
        aggregates = db.scalars(select(model).where(model.patient_id == patient_id)).all()
        assert sum(a.count for a in aggregates) == len(rows)
        assert sum(a.value_sum for a in aggregates) == sum(r.value for r in rows)
    queued = [oid for job in jobs for oid in job.observation_ids]
    assert sorted(queued) == sorted(r.id for r in rows)
    return sorted((r.device_id, r.client_obs_id, r.value) for r in rows), sorted(j.id for j in jobs)


def test_bulk_mixed_duplicates_and_invalid(api_client, db_session):
    d = seed_device(db_session)
    a, b = reading('a'), reading('b', 85)
    assert statuses(post_batch(api_client, d.id, 'seed', [a])) == ['accepted']
    batch = [a, reading('a', 90), reading('b', -1), b, b, reading('b', 95), reading('c')]
    assert statuses(post_batch(api_client, d.id, 'mixed', batch)) == [
        'duplicate_observation', 'conflicting_duplicate', 'validation_error', 'accepted',
        'duplicate_observation', 'conflicting_duplicate', 'accepted']
    before = snapshot(db_session, d.patient_id)
    assert len(before[0]) == 3
    assert statuses(post_batch(api_client, d.id, 'duplicates', [a,b])) == ['duplicate_observation']*2
    assert statuses(post_batch(api_client, d.id, 'invalid', [reading('z', -1)])) == ['validation_error']
    assert snapshot(db_session, d.patient_id) == before


def test_bulk_mixed_normalization(api_client, db_session):
    d = seed_device(db_session)
    spo2 = dict(reading('spo2', .97), type='spo2', unit='1')
    temp = dict(reading('temp', 98.6), type='body_temp', unit='[degF]')
    assert statuses(post_batch(api_client, d.id, 'normalize', [spo2, temp, reading('hr')])) == ['accepted']*3
    rows = {r.client_obs_id:r for r in db_session.scalars(select(Observation).where(Observation.device_id == d.id))}
    assert (rows['spo2'].value, rows['spo2'].unit, rows['spo2'].original_unit) == (97, '%', '1')
    assert (rows['temp'].value, rows['temp'].unit, rows['temp'].original_unit) == (37, 'Cel', '[degF]')
    assert service.observation_adapter.validate_python(rows['temp'].original_payload).value == service.observation_adapter.validate_python(temp).value
    snapshot(db_session, d.patient_id)


def test_bulk_real_unique_violation_fallback(db_session, monkeypatch):
    t,p,d = setup_patient(db_session)
    a,b = [service.observation_adapter.validate_python(reading(k)) for k in ('a','b')]
    kwargs = dict(received_at=NOW, device_offset=timedelta(0))
    service.save_observation(db_session,a,t.id,p.id,d.id,**kwargs)
    # Hide the existing row only from the initial bulk lookup. PostgreSQL itself
    # raises the uniqueness violation; fallback uses real individual lookups.
    original = db_session.scalars
    calls = []
    def hide_once(*args, **kw):
        calls.append(True)
        if len(calls) == 1:
            return iter(())
        return original(*args, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(db_session,'scalars',hide_once)
        assert service.process_batch(db_session,[a,b,b],t.id,p.id,d.id,**kwargs) == ['duplicate','accepted','duplicate']
    assert len(db_session.scalars(select(Observation).where(Observation.device_id == d.id)).all()) == 2


def test_bulk_nonduplicate_constraint_not_swallowed(db_session, monkeypatch):
    t,p,d = setup_patient(db_session)
    a,b = [service.observation_adapter.validate_python(reading(k)) for k in ('a','b')]
    original = service.build_observation
    def invalid_row(obs,*args,**kwargs):
        row = original(obs,*args,**kwargs)
        if obs.client_obs_id == 'b':
            row.type = 'invalid_metric'
        return row
    monkeypatch.setattr(service,'build_observation',invalid_row)
    with pytest.raises(IntegrityError) as error:
        service.process_batch(db_session,[a,b],t.id,p.id,d.id,received_at=NOW,device_offset=timedelta(0))
    assert error.value.orig.sqlstate == '23514'
    assert not db_session.scalars(select(Observation).where(Observation.device_id == d.id)).all()


@pytest.mark.parametrize('mode',['overlap','same_key','different_devices','key_conflict','value_conflict','late'])
def test_bulk_concurrent_authenticated_uploads(monkeypatch, mode):
    for url in (settings.database_url,settings.test_database_url,settings.runtime_database_url,settings.alert_database_url):
        assert url and make_url(url).database == 'patient_monitoring_test'
    assert not app.dependency_overrides
    monkeypatch.setattr(settings,'test_mode',True)
    owner = create_engine(settings.test_database_url)
    tenant_id = None
    try:
        with Session(owner) as db:
            t,p,d = setup_patient(db)
            tenant_id,patient_id,device_id = t.id,p.id,d.id
            token = uuid4().hex
            d.token_hash = hash_device_token(token)
            second_id,second_token = device_id,token
            if mode == 'different_devices':
                second_id,second_token = uuid4(),uuid4().hex
                db.add(Device(id=second_id,tenant_id=tenant_id,patient_id=patient_id,token_hash=hash_device_token(second_token)))
            db.commit()
        barrier = Barrier(2)
        def upload(device,secret,key,ids,second=False):
            observations = [dict(reading(i),effective_at=NOW.isoformat()) for i in ids]
            if second and mode == 'value_conflict':
                observations[0]['value'] = 95
            if second and mode == 'late':
                observations[0]['effective_at'] = (NOW-timedelta(minutes=5)).isoformat()
            with TestClient(app) as client:
                barrier.wait(timeout=15)
                return client.post(f'/v1/devices/{device}/observations:batch',
                    headers={'Authorization':f'Bearer {secret}','Idempotency-Key':key,'X-Test-Now':NOW.isoformat()},
                    json={'batch_id':key,'sent_at_device':NOW.isoformat(),'observations':observations})
        with ThreadPoolExecutor(max_workers=2) as pool:
            f = pool.submit(upload,device_id,token,'first',['a','b'])
            g = pool.submit(upload,second_id,second_token,'first' if mode in ('same_key','key_conflict') else 'second',
                            ['a','c'] if mode in ('overlap','key_conflict','value_conflict') else (['c','d'] if mode=='late' else ['a','b']), True)
            r1,r2 = f.result(timeout=60),g.result(timeout=60)
        if mode == 'key_conflict':
            assert sorted([r1.status_code,r2.status_code]) == [200,409]
            winner, loser = (r1,r2) if r1.status_code == 200 else (r2,r1)
            assert statuses(winner) == ['accepted','accepted']
            assert loser.json()['detail'] == 'idempotency_key_reused_with_different_payload'
            s1,s2 = [],[]
        else:
            s1,s2 = statuses(r1),statuses(r2)
        if mode=='same_key':
            assert r1.json()==r2.json()
            assert s1==s2==['accepted','accepted']
        elif mode=='overlap':
            assert sorted(s1+s2)==['accepted']*3+['duplicate_observation']
        elif mode == 'value_conflict':
            assert sorted(s1+s2)==['accepted']*3+['conflicting_duplicate']
        elif mode != 'key_conflict':
            assert s1==s2==['accepted','accepted']
        with Session(owner) as db:
            rows,jobs = snapshot(db,patient_id)
            assert len(rows)=={'overlap':3,'same_key':2,'different_devices':4,'key_conflict':2,'value_conflict':3,'late':4}[mode]
            assert len(jobs)==(1 if mode in ('same_key','key_conflict') else 2)
            events = db.execute(text("SELECT actor_id, patient_id, reason::jsonb->>'accepted_count' AS accepted_count FROM audit_events WHERE tenant_id=:t AND action='device_ingestion'"), {'t':tenant_id}).all()
            assert len(events) == len(jobs)
            assert sum(int(e.accepted_count) for e in events) == len(rows)
            assert all(e.patient_id == patient_id and e.actor_id in (device_id, second_id) for e in events)
    finally:
        try:
            if tenant_id is not None:
                with owner.begin() as conn:
                    # Only committed synthetic fixtures in the isolated test database.
                    assert conn.execute(text('SELECT current_database()')).scalar_one() == 'patient_monitoring_test'
                    conn.execute(text('ALTER TABLE audit_events DISABLE TRIGGER audit_no_update_delete'))
                    conn.execute(text('DELETE FROM audit_events WHERE tenant_id=:id'), {'id': tenant_id})
                    conn.execute(text('ALTER TABLE audit_events ENABLE TRIGGER audit_no_update_delete'))
                    conn.execute(text('DELETE FROM ingestion_requests WHERE device_id IN (SELECT id FROM devices WHERE tenant_id=:id)'),{'id':tenant_id})
                    for table in ('pending_alert_evaluations','observation_hourly_aggregates','observation_daily_aggregates','observations','devices','patients','tenants'):
                        column = 'id' if table=='tenants' else 'tenant_id'
                        conn.execute(text(f'DELETE FROM {table} WHERE {column}=:id'),{'id':tenant_id})
        finally:
            owner.dispose()


@pytest.mark.parametrize('stage', ['app_refresh_device_hourly','app_refresh_device_daily','app_queue_alert_job','app_record_device_ingestion'])
def test_bulk_transaction_failure_and_retry(monkeypatch, stage):
    from app.models.ingestion_request import IngestionRequest
    for url in (settings.database_url, settings.test_database_url, settings.runtime_database_url, settings.alert_database_url):
        assert url and make_url(url).database == 'patient_monitoring_test'
    assert not app.dependency_overrides
    monkeypatch.setattr(settings, 'test_mode', True)
    owner = create_engine(settings.test_database_url)
    tenant_id = None
    try:
        with Session(owner) as db:
            t,p,d = setup_patient(db)
            tenant_id,patient_id,device_id = t.id,p.id,d.id
            token = uuid4().hex
            d.token_hash = hash_device_token(token)
            db.commit()
        def upload():
            with TestClient(app, raise_server_exceptions=False) as client:
                return client.post(f'/v1/devices/{device_id}/observations:batch',
                    headers={'Authorization':f'Bearer {token}','Idempotency-Key':'retry','X-Test-Now':NOW.isoformat()},
                    json={'batch_id':'retry','sent_at_device':NOW.isoformat(),
                          'observations':[dict(reading(k),effective_at=NOW.isoformat()) for k in ('a','b')]})
        original = Session.execute
        triggered = []
        def fail_after(self, statement, *args, **kwargs):
            result = original(self, statement, *args, **kwargs)
            if stage in str(statement):
                triggered.append(True)
                raise RuntimeError('injected failure after database operation')
            return result
        with monkeypatch.context() as patch:
            patch.setattr(Session,'execute',fail_after)
            assert upload().status_code == 500
        assert triggered == [True]
        with Session(owner) as db:
            assert snapshot(db,patient_id) == ([],[])
            assert db.execute(text('SELECT count(*) FROM audit_events WHERE tenant_id=:t'), {'t':tenant_id}).scalar_one() == 0
            assert not db.scalars(select(IngestionRequest).where(IngestionRequest.device_id==device_id)).all()
        assert statuses(upload()) == ['accepted','accepted']
        with Session(owner) as db:
            rows,jobs = snapshot(db,patient_id)
            assert len(rows)==2 and len(jobs)==1
            assert db.execute(text("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='device_ingestion'"), {'t':tenant_id}).scalar_one() == 1
            assert len(db.scalars(select(IngestionRequest).where(IngestionRequest.device_id==device_id)).all())==1
    finally:
        try:
            if tenant_id is not None:
                with owner.begin() as conn:
                    # Only committed synthetic fixtures in the isolated test database.
                    assert conn.execute(text('SELECT current_database()')).scalar_one() == 'patient_monitoring_test'
                    conn.execute(text('ALTER TABLE audit_events DISABLE TRIGGER audit_no_update_delete'))
                    conn.execute(text('DELETE FROM audit_events WHERE tenant_id=:id'), {'id': tenant_id})
                    conn.execute(text('ALTER TABLE audit_events ENABLE TRIGGER audit_no_update_delete'))
                    conn.execute(text('DELETE FROM ingestion_requests WHERE device_id IN (SELECT id FROM devices WHERE tenant_id=:id)'),{'id':tenant_id})
                    for table in ('pending_alert_evaluations','observation_hourly_aggregates','observation_daily_aggregates','observations','devices','patients','tenants'):
                        column = 'id' if table=='tenants' else 'tenant_id'
                        conn.execute(text(f'DELETE FROM {table} WHERE {column}=:id'),{'id':tenant_id})
        finally:
            owner.dispose()
