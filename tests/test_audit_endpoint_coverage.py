"""Explicit audit evidence for authenticated patient operations."""
import json
from uuid import uuid4
from sqlalchemy import text
from tests.test_authenticated_runtime_http import runtime_case, headers, patient_path, NOW


def test_audit_endpoint_coverage(runtime_case):
    c, client = runtime_case
    h = headers(c, 'clinician')
    def rows():
        with c['owner'].connect() as conn:
            return conn.execute(text('SELECT actor_id,patient_id,action,occurred_at,reason FROM audit_events WHERE tenant_id=:t ORDER BY chain_sequence'), {'t': c['tenant']}).mappings().all()

    def check(call, action, reason, patient=None, actor=None):
        patient = patient or c['patient']
        actor = actor or c['clinician']
        before = sum(r['action'] == action for r in rows())
        response = call()
        assert response.status_code == 200, response.text
        events = [r for r in rows() if r['action'] == action]
        assert len(events) == before + 1
        event = events[-1]
        assert event['actor_id'] == actor and event['patient_id'] == patient
        assert event['occurred_at'] == NOW
        if isinstance(reason, dict):
            assert json.loads(event['reason']) == reason
        else:
            assert event['reason'] == reason
        print(f'PASS {action}: actor, patient, time and reason verified')
        return response

    key = uuid4().hex
    dh = dict(headers(c, 'device'), **{'Idempotency-Key': key})
    from datetime import timedelta
    payload = {'batch_id': key, 'sent_at_device': NOW.isoformat(), 'observations': [
        {'client_obs_id': uuid4().hex, 'type': 'spo2', 'value': 90, 'unit': '%',
         'effective_at': (NOW-timedelta(minutes=m)).isoformat()} for m in (10,5,0)]}
    def ingest():
        return client.post(f"/v1/devices/{c['device']}/observations:batch", headers=dh, json=payload)
    first = check(ingest, 'device_ingestion', {'accepted_count': 3}, actor=c['device'])
    before = rows()
    assert ingest().json() == first.json()
    assert rows() == before
    print('PASS duplicate retry: no additional audit')
    p = patient_path(c)
    check(lambda: client.get(p, headers=h), 'patient_metadata_read', 'care_team_patient_review')
    for granularity in ('hour', 'day'):
        check(lambda: client.get(p+'/rollups', params={'granularity':granularity,'metric':'spo2'}, headers=h), 'patient_aggregates_read', 'clinical_measurement_review')
    response = check(lambda: client.get(p+'/alerts', headers=h), 'patient_alerts_read', 'clinical_alert_review')
    alert, = [a for a in response.json()['alerts'] if a['rule']=='low_spo2']
    for action, reason in [('acknowledge','clinician_acknowledgement'),('resolve','clinician_resolution')]:
        check(lambda: client.post('/v1/alerts/'+alert['id']+'/'+action, headers=h), 'alert_'+action, reason)
    check(lambda: client.get('/fhir/Observation', params={'patient':str(c['patient'])}, headers=h), 'patient_fhir_export', 'clinical_data_export')
    emergency = patient_path(c,'emergency')
    reason = 'Emergency assessment required'
    check(lambda: client.post(emergency+'/break-glass', json={'reason':reason}, headers=h), 'break_glass_granted', reason, c['emergency'])
    for path in (emergency, emergency+'/rollups?granularity=hour&metric=spo2', emergency+'/alerts', '/fhir/Observation?patient='+str(c['emergency'])):
        check(lambda: client.get(path, headers=h), 'patient_emergency_read', reason, c['emergency'])
    before = rows()
    assert client.get(patient_path(c,'other'), headers=h).status_code == 404
    assert client.get(p, headers=headers(c,'unassigned')).status_code == 404
    assert rows() == before
    print('PASS denied reads: no successful access audit')
    check(lambda: client.post(p+'/consent/revoke', headers=h), 'consent_revoked', 'consent_revocation_requested')
    assert client.get('/v1/audit/verify', headers=headers(c,'auditor')).json()['valid'] is True
    print('PASS authenticated audit chain verification')
