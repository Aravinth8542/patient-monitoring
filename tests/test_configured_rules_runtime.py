"""Reproduce a missed alert across independent authenticated ingestion transactions."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.config import settings
from app.main import app
from app.models.alert import Alert
from app.services.device_auth import hash_device_token
from app.services.pending_alert_processor import process_due_jobs
from tests.alert_helpers import setup_patient


from app.services.alert_rules import DEFAULT_RULES

def test_configured_rules_real_runtime(monkeypatch):
    """All matching configured rules run through real device and processor connections."""
    for url in (settings.database_url, settings.test_database_url,
                settings.runtime_database_url, settings.alert_database_url):
        assert url and make_url(url).database == 'patient_monitoring_test'
    assert not app.dependency_overrides
    owner = create_engine(settings.test_database_url, pool_pre_ping=True)
    token = uuid4().hex
    now = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
    start = now - timedelta(minutes=10)
    monkeypatch.setattr(settings, 'test_mode', True)
    tenant_id = patient_id = device_id = None
    try:
        with Session(owner) as db:
            tenant, patient, device = setup_patient(db)
            tenant.alert_rules = [
                dict(DEFAULT_RULES[0], id='spo2_a', value=95),
                dict(DEFAULT_RULES[0], id='spo2_b', value=96),
                dict(DEFAULT_RULES[0], id='spo2_no_match', value=93),
                dict(DEFAULT_RULES[1], id='hr_a', delta=20),
                dict(DEFAULT_RULES[1], id='hr_b', delta=30),
                dict(DEFAULT_RULES[1], id='hr_no_match', delta=50),
                dict(DEFAULT_RULES[2], id='silence_a', window_hours=1),
                dict(DEFAULT_RULES[2], id='silence_b', window_hours=2),
            ]
            device.token_hash = hash_device_token(token)
            patient.monitoring_started_at = start - timedelta(hours=3)
            tenant_id, patient_id, device_id = tenant.id, patient.id, device.id
            db.commit()
        observations = [
            {'client_obs_id': f'{kind}-{minute}', 'type': kind,
             'effective_at': (start + timedelta(minutes=minute)).isoformat(),
             'value': value, 'unit': unit}
            for kind, unit, values in [('spo2', '%', [94, 94, 94]),
                                       ('heart_rate', '/min', [70, 85, 105])]
            for minute, value in zip((0, 5, 10), values)
        ]
        key = uuid4().hex
        with TestClient(app) as client:
            response = client.post(
                f'/v1/devices/{device_id}/observations:batch',
                json={'batch_id': key, 'sent_at_device': now.isoformat(),
                      'observations': observations},
                headers={'Authorization': f'Bearer {token}',
                         'Idempotency-Key': key, 'X-Test-Now': now.isoformat()},
            )
        assert response.status_code == 200, response.text
        assert [r['status'] for r in response.json()['results']] == ['accepted'] * 6
        process_due_jobs(now)
        with Session(owner) as db:
            alerts = db.scalars(select(Alert).where(Alert.patient_id == patient_id)).all()
            assert sorted(a.rule for a in alerts) == sorted([
                'spo2_a', 'spo2_b', 'hr_a', 'hr_b', 'silence_a', 'silence_b'])
    finally:
        try:
            if tenant_id is not None:
                with owner.begin() as conn:
                    conn.execute(text('DELETE FROM ingestion_requests WHERE device_id=:id'), {'id': device_id})
                    conn.execute(text('ALTER TABLE audit_events DISABLE TRIGGER audit_no_update_delete'))
                    conn.execute(text('DELETE FROM audit_events WHERE tenant_id=:id'), {'id': tenant_id})
                    conn.execute(text('ALTER TABLE audit_events ENABLE TRIGGER audit_no_update_delete'))
                    for table in ('pending_alert_evaluations', 'alerts', 'observation_hourly_aggregates',
                                  'observation_daily_aggregates', 'observations', 'devices', 'patients'):
                        conn.execute(text(f'DELETE FROM {table} WHERE tenant_id=:id'), {'id': tenant_id})
                    conn.execute(text('DELETE FROM tenants WHERE id=:id'), {'id': tenant_id})
        finally:
            owner.dispose()
