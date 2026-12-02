"""Authenticated FHIR replay must respect the requested receipt cutoff."""
from datetime import timedelta
from uuid import uuid4
from tests.test_authenticated_runtime_http import runtime_case, NOW, headers


def test_fhir_replay_receipt_cutoff(runtime_case):
    c, client = runtime_case
    for at in (NOW, NOW + timedelta(minutes=10)):
        key = uuid4().hex
        h = headers(c, 'device')
        h.update({'X-Test-Now': at.isoformat(), 'Idempotency-Key': key})
        response = client.post(f'/v1/devices/{c["device"]}/observations:batch', headers=h, json={
            'batch_id': key, 'sent_at_device': at.isoformat(), 'observations': [
                {'client_obs_id': uuid4().hex, 'type': 'spo2', 'value': 98, 'unit': '%',
                 'effective_at': (at-timedelta(minutes=1)).isoformat()}]})
        assert response.status_code == 200, response.text
        assert response.json()['results'][0]['status'] == 'accepted'
    def read(at):
        h = headers(c, 'clinician')
        h['X-Test-Now'] = at.isoformat()
        response = client.get('/fhir/Observation', headers=h, params={'patient': str(c['patient'])})
        assert response.status_code == 200, response.text
        return {e['resource']['id'] for e in response.json()['entry']}
    early = read(NOW)
    later = read(NOW + timedelta(minutes=10))
    assert len(early) == 1
    assert len(later) == 2
    assert early < later
