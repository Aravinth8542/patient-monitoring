"""Consent revocation while an authenticated retry waits for its key lock."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.routers import ingestion
from tests.test_authenticated_runtime_http import runtime_case, NOW, headers, patient_path


def test_consent_revoked_while_retry_waits(runtime_case, monkeypatch):
    c, client = runtime_case
    key = uuid4().hex
    h = dict(headers(c, 'device'), **{'Idempotency-Key': key})
    path = f"/v1/devices/{c['device']}/observations:batch"
    body = {'batch_id': key, 'sent_at_device': NOW.isoformat(), 'observations': [
        {'client_obs_id': uuid4().hex, 'type': 'spo2', 'value': 98,
         'unit': '%', 'effective_at': NOW.isoformat()}]}
    assert client.post(path, headers=h, json=body).status_code == 200
    entered = Event()
    pids = []
    original = ingestion.lock_idempotency_key

    def observe_lock(db, device_id, idempotency_key):
        pids.append(db.execute(text('SELECT pg_backend_pid()')).scalar_one())
        entered.set()
        return original(db, device_id, idempotency_key)

    monkeypatch.setattr(ingestion, 'lock_idempotency_key', observe_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with Session(c['owner']) as holder:
            holder_pid = holder.execute(text('SELECT pg_backend_pid()')).scalar_one()
            original(holder, c['device'], key)
            future = pool.submit(client.post, path, headers=h, json=body)
            try:
                assert entered.wait(15), 'Retry did not reach idempotency lock'
                deadline = monotonic() + 15
                with c['owner'].connect() as observer:
                    while monotonic() < deadline:
                        blockers = observer.execute(text('SELECT pg_blocking_pids(:pid)'),
                            {'pid': pids[0]}).scalar_one()
                        if holder_pid in blockers:
                            break
                        sleep(.05)
                    else:
                        pytest.fail('Retry was not blocked by the expected PostgreSQL session')
                assert not future.done()
                response = client.post(patient_path(c) + '/consent/revoke',
                                       headers=headers(c, 'clinician'))
                assert response.status_code == 200, response.text
            finally:
                holder.rollback()
        response = future.result(timeout=30)
    assert response.status_code == 403, response.text
    assert response.json()['detail'] == 'consent_inactive'
