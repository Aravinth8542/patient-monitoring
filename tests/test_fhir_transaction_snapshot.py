"""Delayed commits must not change an in-progress FHIR search."""
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text

from tests.test_authenticated_runtime_http import runtime_case, headers, upload, NOW


@pytest.mark.parametrize('sort', ['date', '-date'])
def test_delayed_commit_excluded(runtime_case, sort):
    c, client = runtime_case
    assert upload(c, client).status_code == 200
    h = headers(c, 'clinician')
    params = {'patient': str(c['patient']), '_count': 1, '_sort': sort,
              'date': 'ge' + (NOW - timedelta(hours=1)).isoformat()}
    with c['owner'].connect() as conn:
        tx = conn.begin()
        late_id = uuid4()
        conn.execute(text('''INSERT INTO observations
            (id,tenant_id,patient_id,device_id,client_obs_id,type,value,unit,
             original_effective_at,effective_at,received_at,clock_skew_flagged,original_payload)
            VALUES (:id,:tenant,:patient,:device,:client_id,'spo2',97,'%',
                    :effective,:effective,:received,false,'{}'::jsonb)'''),
            dict(id=late_id, tenant=c['tenant'], patient=c['patient'], device=c['device'],
                 client_id=str(late_id), effective=NOW-timedelta(minutes=7), received=NOW))
        first = client.get('/fhir/Observation', params=params, headers=h)
        assert first.status_code == 200, first.text
        tx.commit()
    seen = []
    page = first
    while True:
        seen.extend(e['resource']['id'] for e in page.json()['entry'])
        next_url = next((l['url'] for l in page.json()['link'] if l['relation']=='next'), None)
        if not next_url:
            break
        assert len(seen) <= 3
        page = client.get(next_url, headers=h)
        assert page.status_code == 200, page.text
    assert len(seen) == len(set(seen)) == 3
    assert str(late_id) not in seen
    fresh = client.get('/fhir/Observation', params={'patient': str(c['patient'])}, headers=h)
    assert fresh.status_code == 200, fresh.text
    assert str(late_id) in [e['resource']['id'] for e in fresh.json()['entry']]
