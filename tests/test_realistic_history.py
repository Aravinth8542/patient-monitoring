"""Opt-in history benchmark: real HTTP ingestion and restricted alert worker.

Historical observations and baseline rollups are seeded directly; historical
alert episodes are established through the restricted worker. New and late
readings exercise production ingestion and rollup refresh.
Timings are diagnostic, not hardware-independent performance assertions.
"""
import os
from datetime import datetime, timedelta, timezone
from statistics import median
from decimal import Decimal, ROUND_HALF_UP
from collections import defaultdict
from time import perf_counter
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.config import settings
from app.database import open_alert_session
from app.main import app
from app.models.alert import Alert
from app.models.observation import Observation
from app.models.pending_alert_evaluation import PendingAlertEvaluation
from app.services.device_auth import hash_device_token
from app.services.pending_alert_processor import process_job
from tests.alert_helpers import setup_patient


@pytest.mark.skipif(os.getenv('RUN_HISTORY_BENCHMARK') != '1',
                    reason='opt-in historical data benchmark')
def test_realistic_history(monkeypatch):
    for url in (settings.database_url, settings.test_database_url,
                settings.runtime_database_url, settings.alert_database_url):
        assert url and make_url(url).database == 'patient_monitoring_test'
    assert not app.dependency_overrides
    monkeypatch.setattr(settings, 'test_mode', True)
    owner = create_engine(settings.test_database_url, hide_parameters=True)
    now = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
    history_end = now - timedelta(hours=26)
    tenants = []
    results = {}

    def cleanup(ids):
        if not ids:
            return
        with owner.begin() as conn:
            conn.execute(text('ALTER TABLE audit_events DISABLE TRIGGER audit_no_update_delete'))
            for tid in ids:
                conn.execute(text('DELETE FROM ingestion_requests WHERE device_id IN (SELECT id FROM devices WHERE tenant_id=:id)'), {'id': tid})
                for table in ('audit_events', 'pending_alert_evaluations', 'alerts',
                              'observation_hourly_aggregates', 'observation_daily_aggregates',
                              'observations', 'devices', 'patients', 'tenants'):
                    column = 'id' if table == 'tenants' else 'tenant_id'
                    conn.execute(text(f'DELETE FROM {table} WHERE {column}=:id'), {'id': tid})
            conn.execute(text('ALTER TABLE audit_events ENABLE TRIGGER audit_no_update_delete'))

    def verify_rollups(pid):
        """Independent Python oracle over persisted raw readings, including all buckets."""
        snapshots = {}
        with Session(owner) as db:
            raw = db.execute(select(Observation.type, Observation.effective_at,
                                    Observation.value).where(Observation.patient_id == pid)).all()
            for grain in ('hourly', 'daily'):
                expected = defaultdict(list)
                for kind, at, value in raw:
                    at = at.astimezone(timezone.utc)
                    bucket = at.replace(minute=0, second=0, microsecond=0)
                    if grain == 'daily':
                        bucket = bucket.replace(hour=0)
                    expected[kind, bucket].append(value)
                actual = db.execute(text(f'SELECT type, bucket_start, count, value_sum, value_min, '
                    f'value_max, value_avg, systolic_sum, systolic_min, systolic_max, systolic_avg, '
                    f'diastolic_sum, diastolic_min, diastolic_max, diastolic_avg '
                    f'FROM observation_{grain}_aggregates WHERE patient_id=:pid'), {'pid': pid}).all()
                assert len(actual) == len(expected), (grain, len(actual), len(expected))
                snapshot = {}
                for row in actual:
                    key = (row[0], row[1])
                    assert key not in snapshot
                    values = expected[key]
                    total = sum(values, Decimal(0))
                    avg = (total / len(values)).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
                    assert tuple(row[2:7]) == (len(values), total, min(values), max(values), avg), (grain, key, row)
                    assert all(v is None for v in row[7:])
                    snapshot[key] = tuple(row[2:])
                snapshots[grain] = snapshot
        return snapshots

    def active_alerts(pid):
        with Session(owner) as db:
            rows = db.scalars(select(Alert).where(Alert.patient_id == pid,
                Alert.status.not_in(['retracted', 'superseded']))).all()
            result = {(r.rule, r.episode_start): (r.id, r.status, r.episode_end, r.qualified_at) for r in rows}
            assert len(result) == len(rows), 'duplicate active episode'
            return result

    historical_start = history_end - timedelta(hours=1)
    historical_end = historical_start + timedelta(minutes=15)
    historical_hr_end = historical_start + timedelta(minutes=5)

    try:
        with TestClient(app) as client:
            for days in (1, 30):
                cohort = []
                count = 0
                seed_start = perf_counter()
                for _ in range(10):
                    with Session(owner) as db:
                        tenant, patient, device = setup_patient(db)
                        tid, pid, did = tenant.id, patient.id, device.id
                        token = uuid4().hex
                        device.token_hash = hash_device_token(token)
                        start = history_end - timedelta(days=days)
                        patient.monitoring_started_at = start
                        db.flush()
                        rows = []
                        historical_ids = []
                        for i in range(days * 288 + 1):
                            at = start + timedelta(minutes=5*i)
                            for kind, value, unit in (('spo2', 97, '%'), ('heart_rate', 70, '/min')):
                                oid = uuid4()
                                if kind == 'spo2' and historical_start <= at < historical_end:
                                    value = 90
                                    historical_ids.append(oid)
                                if kind == 'heart_rate' and at == historical_start:
                                    value = 110
                                    historical_ids.append(oid)
                                rows.append(dict(id=oid, tenant_id=tid, patient_id=pid,
                                    device_id=did, client_obs_id=uuid4().hex, type=kind,
                                    value=value, unit=unit, original_effective_at=at,
                                    effective_at=at, received_at=at, original_payload={},
                                    clock_skew_flagged=False))
                            if len(rows) >= 1000:
                                db.execute(insert(Observation), rows)
                                count += len(rows)
                                rows.clear()
                        if rows:
                            db.execute(insert(Observation), rows)
                            count += len(rows)
                        # Seed baseline summaries as fixture data, not as a test of production refresh.
                        for grain, trunc in (('hourly', 'hour'), ('daily', 'day')):
                            db.execute(text(f"""INSERT INTO observation_{grain}_aggregates
                                (id, tenant_id, patient_id, type, bucket_start, count, value_sum, value_min, value_max, value_avg)
                                SELECT gen_random_uuid(), tenant_id, patient_id, type,
                                    date_trunc('{trunc}', effective_at, 'UTC'), count(*), sum(value), min(value), max(value), avg(value)
                                FROM observations WHERE patient_id=:pid GROUP BY tenant_id, patient_id, type, 5"""), {'pid': pid})
                        job_id = uuid4()
                        db.add(PendingAlertEvaluation(id=job_id, tenant_id=tid, patient_id=pid,
                            observation_ids=historical_ids, evaluation_now=history_end))
                        db.commit()
                        tenants.append(tid)
                        with open_alert_session() as worker:
                            assert process_job(worker, job_id, tid, pid, history_end)
                            worker.commit()
                        alerts = active_alerts(pid)
                        assert set(alerts) == {('low_spo2', historical_start), ('hr_rise', historical_start)}
                        assert alerts['low_spo2', historical_start][1:] == ('open', historical_end, historical_start+timedelta(minutes=10))
                        assert alerts['hr_rise', historical_start][1:] == ('open', historical_hr_end, historical_start)
                        verify_rollups(pid)
                        cohort.append((tid, pid, did, token))
                print(f'\nHistory={days} days | patients=10 | seeded={count} | seed_seconds={perf_counter()-seed_start:.2f}', flush=True)
                with owner.begin() as conn:
                    conn.execute(text('ANALYZE observations'))
                samples = {stage: [] for stage in ('normal', 'abnormal', 'late_spo2', 'late_gap', 'late_history')}

                for tid, pid, did, token in cohort:
                    historical_alerts = active_alerts(pid)
                    previous_rollups = verify_rollups(pid)
                    def upload(stage, readings, at):
                        nonlocal previous_rollups
                        key = uuid4().hex
                        payload = {'batch_id': key, 'sent_at_device': at.isoformat(),
                            'observations': [dict(client_obs_id=uuid4().hex, type=kind,
                                effective_at=when.isoformat(), value=value,
                                unit='%' if kind == 'spo2' else '/min')
                                for kind, when, value in readings]}
                        t = perf_counter()
                        response = client.post(f'/v1/devices/{did}/observations:batch', json=payload,
                            headers={'Authorization': f'Bearer {token}', 'Idempotency-Key': key,
                                     'X-Test-Now': at.isoformat()})
                        ingest_ms = (perf_counter()-t)*1000
                        assert response.status_code == 200, response.text
                        assert [r['status'] for r in response.json()['results']] == ['accepted']*len(readings)
                        with Session(owner) as db:
                            job = db.scalars(select(PendingAlertEvaluation.id).where(
                                PendingAlertEvaluation.patient_id == pid)).one()
                        with open_alert_session() as db:
                            t = perf_counter()
                            assert process_job(db, job, tid, pid, at)
                            db.commit()
                            worker_ms = (perf_counter()-t)*1000
                        samples[stage].append((ingest_ms, worker_ms))
                        with Session(owner) as db:
                            assert db.get(PendingAlertEvaluation, job) is None
                        current_rollups = verify_rollups(pid)
                        for grain, before in previous_rollups.items():
                            touched = {(kind, when.replace(minute=0, second=0, microsecond=0,
                                **({'hour': 0} if grain == 'daily' else {}))) for kind, when, _ in readings}
                            after = current_rollups[grain]
                            assert {k:v for k,v in before.items() if k not in touched} == {k:v for k,v in after.items() if k not in touched}
                        previous_rollups = current_rollups
                        alerts = active_alerts(pid)
                        expected_history = historical_alerts if stage != 'late_history' else {
                            k:v for k,v in historical_alerts.items() if k[0] != 'low_spo2'}
                        assert {k:v for k,v in alerts.items() if k[1] <= history_end and k[0] != 'no_data'} == expected_history
                        recent = [(k, v) for k,v in alerts.items() if k not in expected_history]
                        assert len({k[0] for k,v in recent}) == len(recent), 'duplicate recent rule episode'
                        return {k[0]: (v[1], k[1], v[2], v[3]) for k,v in recent}

                    baseline = now - timedelta(minutes=15)
                    rows = upload('normal', [('spo2', baseline, 97), ('heart_rate', baseline, 70)], baseline)
                    assert set(rows) == {'no_data'}
                    assert rows['no_data'][1:] == (history_end, baseline, history_end+timedelta(hours=24))
                    start = now-timedelta(minutes=10)
                    rows = upload('abnormal', [('spo2', start, 90),
                        ('spo2', now-timedelta(minutes=5), 90), ('spo2', now, 90),
                        ('heart_rate', now, 110)], now)
                    assert set(rows) == {'no_data', 'low_spo2', 'hr_rise'}
                    assert rows['low_spo2'] == ('open', start, None, now)
                    assert rows['hr_rise'] == ('open', now, None, now)
                    rows = upload('late_spo2', [('spo2', now-timedelta(minutes=3), 97)], now)
                    assert set(rows) == {'no_data', 'hr_rise'}
                    rows = upload('late_gap', [('spo2', now-timedelta(hours=13), 97)], now)
                    assert set(rows) == {'hr_rise'}
                    rows = upload('late_history', [('spo2', historical_start+timedelta(minutes=3), 97)], now)
                    assert set(rows) == {'hr_rise'}
                    with Session(owner) as db:
                        retracted = set(db.scalars(select(Alert.rule).where(
                            Alert.patient_id == pid, Alert.status == 'retracted')).all())
                        assert {'low_spo2', 'no_data'} <= retracted
                        assert db.get(Alert, historical_alerts['low_spo2', historical_start][0]).status == 'retracted'
                        assert len(db.scalars(select(Alert).where(Alert.patient_id == pid)).all()) == 5
                results[days] = samples
                for stage, values in samples.items():
                    print(f'{stage:12} | ingestion median={median(v[0] for v in values):8.2f} ms | '
                          f'worker median={median(v[1] for v in values):8.2f} ms | '
                          f'worker max={max(v[1] for v in values):8.2f} ms', flush=True)
                cleanup([r[0] for r in cohort])
                for r in cohort:
                    tenants.remove(r[0])
        print('\n30-day / 1-day worker median ratios:')
        for stage in results[1]:
            print(f'{stage:12} {median(v[1] for v in results[30][stage])/median(v[1] for v in results[1][stage]):.2f}x')
        print('All 20 patient scenarios passed.')
    finally:
        try:
            cleanup(tenants)
        finally:
            owner.dispose()
