"""Opt-in periodic evaluator benchmark; synthetic data, rolled back per cohort."""
import os
from datetime import timedelta
from statistics import median
from time import perf_counter
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, text

from app.models.alert import Alert
from app.models.observation import Observation
from app.services.no_data_alerts import evaluate_no_data_alerts
from tests.alert_helpers import T, setup_patient


@pytest.mark.skipif(os.getenv('RUN_PERIODIC_BENCHMARK') != '1',
                    reason='opt-in periodic scheduler benchmark')
@pytest.mark.parametrize('days', [1, 30])
def test_periodic_history_benchmark(db_session, days):
    db = db_session
    # One tenant, ten patients, two metrics every five minutes.
    from app.models.patient import Patient
    from app.models.device import Device
    tenant, first, first_device = setup_patient(db)
    tid = tenant.id
    cohort = [(first, first_device)]
    for _ in range(9):
        p = Patient(id=uuid4(), tenant_id=tid, external_id=uuid4().hex,
                    timezone='UTC', consent_active=True)
        db.add(p)
        db.flush()
        d = Device(id=uuid4(), tenant_id=tid, patient_id=p.id)
        db.add(d)
        db.flush()
        cohort.append((p, d))
    seed_start = perf_counter()
    count = 0
    for i, (p, d) in enumerate(cohort):
        end = T - timedelta(hours=25 if i < 5 else 0)
        start = end - timedelta(days=days)
        p.monitoring_started_at = start
        rows = []
        for n in range(days * 288 + 1):
            at = start + timedelta(minutes=5*n)
            for kind, value, unit in [('spo2', 98, '%'), ('heart_rate', 70, '/min')]:
                rows.append(dict(id=uuid4(), tenant_id=tid, patient_id=p.id,
                    device_id=d.id, client_obs_id=uuid4().hex, type=kind,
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
    db.flush()
    print(f'\nPeriodic history={days} days | patients=10 | seeded={count} | seed_seconds={perf_counter()-seed_start:.2f}', flush=True)
    def measure(label, now, expected, repetitions):
        samples = []
        for _ in range(repetitions):
            # Roll back each sample, releasing locks acquired in its savepoint.
            savepoint = db.begin_nested()
            try:
                start = perf_counter()
                actual = evaluate_no_data_alerts(db, now, tenant_id=tid)
                samples.append((perf_counter()-start)*1000)
                assert actual == expected
            finally:
                savepoint.rollback()
        print(f'{label:16} | median={median(samples):8.2f} ms | max={max(samples):8.2f} ms | created={expected}', flush=True)
    measure('normal', T-timedelta(hours=25), 0, 5)
    measure('mixed', T, 5, 5)
    measure('all overdue', T+timedelta(hours=24), 10, 5)
    assert evaluate_no_data_alerts(db, T, tenant_id=tid) == 5
    measure('repeat mixed', T, 0, 5)
    rows = db.scalars(select(Alert).where(Alert.tenant_id == tid)).all()
    expected_ids = {p.id for p, _ in cohort[:5]}
    assert len(rows) == 5 and {a.patient_id for a in rows} == expected_ids
    assert all(a.rule == 'no_data' and a.episode_start == T-timedelta(hours=25)
               and a.qualified_at == T-timedelta(hours=1) for a in rows)
    assert db.execute(text("SELECT count(*) FROM audit_events WHERE tenant_id=:tid AND action='alert_system_create'"), {'tid': tid}).scalar_one() == 5
