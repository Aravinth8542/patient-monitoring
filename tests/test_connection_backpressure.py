"""Exercise actual QueuePool exhaustion on the authenticated HTTP path."""
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, text

from app.config import Settings, settings
from app import database
from tests.test_authenticated_runtime_http import runtime_case, headers, NOW


@pytest.mark.parametrize('field,value', [
    ('owner_pool_size', 0), ('runtime_pool_size', 0),
    ('runtime_max_overflow', -1), ('alert_pool_size', 0),
    ('db_pool_timeout', 0), ('db_pool_timeout', float('inf')),
])
def test_invalid_pool_settings(field, value):
    with pytest.raises(ValidationError):
        Settings(database_url=settings.database_url, **{field: value})


def test_pool_exhaustion_and_idempotent_retry(runtime_case, monkeypatch):
    case, client = runtime_case
    limited = create_engine(settings.runtime_database_url, pool_size=1,
                            max_overflow=0, pool_timeout=0.05,
                            hide_parameters=True, pool_pre_ping=True)
    monkeypatch.setattr(database, 'make_runtime_engine', lambda: limited)
    key = str(uuid4())
    h = headers(case, 'device')
    h['Idempotency-Key'] = key
    body = {'batch_id': key, 'sent_at_device': NOW.isoformat(), 'observations': [
        {'client_obs_id': str(uuid4()), 'type': 'heart_rate', 'value': 75,
         'unit': '/min', 'effective_at': NOW.isoformat()}]}
    path = f"/v1/devices/{case['device']}/observations:batch"
    def observation_count():
        with case['owner'].connect() as conn:
            return conn.execute(text('SELECT count(*) FROM observations WHERE tenant_id=:id'),
                                {'id': case['tenant']}).scalar_one()
    try:
        with limited.connect():
            rejected = client.post(path, headers=h, json=body)
            assert rejected.status_code == 503
            assert rejected.headers['Retry-After'] == '1'
            assert rejected.json() == {'detail': 'database_busy'}
            assert observation_count() == 0
        first = client.post(path, headers=h, json=body)
        assert first.status_code == 200, first.text
        assert observation_count() == 1
        with limited.connect():
            assert client.post(path, headers=h, json=body).status_code == 503
        replay = client.post(path, headers=h, json=body)
        assert replay.status_code == 200
        assert replay.json() == first.json()
        assert observation_count() == 1
        assert limited.pool.checkedout() == 0
    finally:
        limited.dispose()
