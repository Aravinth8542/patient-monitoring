"""Chronological authenticated replay with explicit expected results."""
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4
from sqlalchemy import text
from tests.test_authenticated_runtime_http import runtime_case, NOW, headers, patient_path


def test_combined_chronological_replay(runtime_case):
    c, client = runtime_case
    path = patient_path(c)
    def h(role, at):
        return dict(headers(c, role), **{'X-Test-Now': at.isoformat()})
    def batch(at, readings):
        key = uuid4().hex
        return dict(h('device', at), **{'Idempotency-Key': key}), {
            'batch_id': key, 'sent_at_device': at.isoformat(), 'observations': [
                {'client_obs_id': uuid4().hex, 'type': 'spo2', 'value': value,
                 'unit': '%', 'effective_at': when.isoformat()} for when, value in readings]}
    def send(request):
        r = client.post(f'/v1/devices/{c["device"]}/observations:batch', headers=request[0], json=request[1])
        assert r.status_code == 200, r.text
        assert all(x['status'] == 'accepted' for x in r.json()['results'])
        return r.json()
    def alerts(at, rule):
        r = client.get(path+'/alerts', headers=h('clinician', at))
        assert r.status_code == 200, r.text
        return [a for a in r.json()['alerts'] if a['rule'] == rule]
    def rollups(at, count, total):
        for granularity in ('hour','day'):
            r = client.get(path+'/rollups', headers=h('clinician', at), params={'metric':'spo2','granularity':granularity})
            assert r.status_code == 200, r.text
            rows = r.json()['aggregates']
            assert sum(x['count'] for x in rows) == count
            assert sum(Decimal(str(x['value_sum'])) for x in rows) == total
    m = timedelta(minutes=1)
    send(batch(NOW, [(NOW,98)]))
    assert alerts(NOW,'low_spo2') == []
    rollups(NOW,1,98)
    print('PASS normal reading: count=1 sum=98 no low SpO2 alert')
    at = NOW+15*m
    request = batch(at, [(NOW+i*m,90) for i in (5,10,15)])
    first = send(request)
    a, = alerts(at,'low_spo2')
    assert a['status']=='open' and a['is_retrospective'] is False
    assert datetime.fromisoformat(a['qualified_at']) == at
    assert send(request) == first
    assert alerts(at,'low_spo2')[0]['id']==a['id']
    rollups(at,4,368)
    print('PASS sustained episode and retry: one alert, count=4 sum=368')
    at += m
    r = client.post('/v1/alerts/'+a['id']+'/acknowledge', headers=h('clinician',at))
    assert r.status_code==200 and r.json()['status']=='acknowledged'
    a, = alerts(at,'low_spo2')
    assert a['acknowledged_by']==str(c['clinician'])
    assert datetime.fromisoformat(a['acknowledged_at'])==at
    at = NOW+20*m
    send(batch(at,[(at,98)]))
    a, = alerts(at,'low_spo2')
    assert a['status']=='acknowledged'
    assert datetime.fromisoformat(a['episode_end'])==at
    at += m
    r = client.post('/v1/alerts/'+a['id']+'/resolve', headers=h('clinician',at))
    assert r.status_code==200 and r.json()['status']=='resolved', r.text
    a, = alerts(at,'low_spo2')
    assert a['status']=='resolved'
    assert a['resolved_by']==str(c['clinician'])
    assert datetime.fromisoformat(a['resolved_at'])==at
    print('PASS normal reading closes episode; clinician resolves alert with actor and timestamp')
    at = NOW+380*m
    send(batch(at,[(NOW+i*m,89) for i in (30,35,40)]))
    late, = [x for x in alerts(at,'low_spo2') if x['id']!=a['id']]
    assert late['is_retrospective'] is True
    assert datetime.fromisoformat(late['episode_start'])==NOW+30*m
    assert datetime.fromisoformat(late['created_at'])==at
    rollups(at,8,733)
    print('PASS retrospective episode: event and detection time separated; count=8 sum=733')
    at += m
    send(batch(at,[(NOW+37*m,98)]))
    old, = [x for x in alerts(at,'low_spo2') if x['id']==late['id']]
    assert old['status']=='retracted'
    rollups(at,9,831)
    print('PASS late normal evidence retracts historical episode; count=9 sum=831')
    at = NOW+40*m+timedelta(hours=24)
    missing, = [x for x in alerts(at,'no_data') if x['status']=='open']
    assert datetime.fromisoformat(missing['episode_start'])==NOW+40*m
    assert datetime.fromisoformat(missing['qualified_at'])==at
    r=client.get('/fhir/Observation',headers=h('clinician',at),params={'patient':str(c['patient'])})
    assert r.status_code==200
    entries=r.json()['entry']
    assert len(entries)==9 and len({x['resource']['id'] for x in entries})==9
    print('PASS 24-hour missing-data alert and nine unique FHIR observations')
    r=client.post(path+'/consent/revoke',headers=h('clinician',at))
    assert r.status_code==200 and r.json()['consent_active'] is False
    for suffix in ('','/alerts','/rollups?granularity=hour','/rollups?granularity=day'):
        assert client.get(path+suffix,headers=h('clinician',at)).status_code==404
    assert client.get('/fhir/Observation',headers=h('clinician',at),params={'patient':str(c['patient'])}).status_code==404
    request=batch(at,[(at,98)])
    assert client.post(f'/v1/devices/{c["device"]}/observations:batch',headers=request[0],json=request[1]).status_code==403
    assert client.get('/v1/audit/verify',headers=h('auditor',at)).json()['valid'] is True
    print('PASS consent restrictions and audit-chain verification')
