"""Authenticated replay must advance queued alerts without a scheduler call."""
from datetime import timedelta
from uuid import uuid4
from sqlalchemy import text
from tests.test_authenticated_runtime_http import runtime_case, NOW, headers, patient_path


def test_replay_processes_only_authorized_due_readings(runtime_case):
    c, client = runtime_case
    def upload_at(at, device='device', role='device'):
        key = uuid4().hex
        h = headers(c, role)
        h.update({'X-Test-Now': at.isoformat(), 'Idempotency-Key': key})
        response = client.post(f'/v1/devices/{c[device]}/observations:batch', headers=h, json={
            'batch_id': key, 'sent_at_device': at.isoformat(), 'observations': [
                {'client_obs_id': uuid4().hex, 'type': 'spo2', 'value': 90, 'unit': '%',
                 'effective_at': (at + timedelta(minutes=m)).isoformat()} for m in (-8, -3, 2)]})
        assert response.status_code == 200, response.text
        assert all(r['status'] == 'accepted' for r in response.json()['results'])
    upload_at(NOW)
    upload_at(NOW, 'other_device', 'other_device')
    path = patient_path(c) + '/alerts'
    def read(at):
        h = headers(c, 'clinician')
        h['X-Test-Now'] = at.isoformat()
        response = client.get(path, headers=h)
        assert response.status_code == 200, response.text
        return [a for a in response.json()['alerts'] if a['rule'] == 'low_spo2']
    assert read(NOW) == []
    at = NOW + timedelta(minutes=2)
    alert, = read(at)
    from datetime import datetime
    assert datetime.fromisoformat(alert['created_at']) == at
    assert read(at)[0]['id'] == alert['id']
    with c['owner'].connect() as db:
        assert db.execute(text('SELECT count(*) FROM pending_alert_evaluations WHERE patient_id=:p'), {'p':c['other']}).scalar_one() == 1
        assert db.execute(text('SELECT count(*) FROM pending_alert_evaluations WHERE patient_id=:p'), {'p':c['patient']}).scalar_one() == 0
