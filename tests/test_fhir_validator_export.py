"""Validate persisted, authenticated FHIR responses and optionally export them."""
import json
import os
from pathlib import Path
from uuid import uuid4

from tests.test_authenticated_runtime_http import runtime_case, headers, NOW


def test_authenticated_fhir_validator_export(runtime_case):
    c, client = runtime_case
    kinds = {
        'heart_rate': {'value': 72, 'unit': '/min'},
        'spo2': {'value': 0.97, 'unit': '1'},
        'blood_pressure': {'systolic': 120, 'diastolic': 80, 'unit': 'mm[Hg]'},
        'body_temp': {'value': 98.6, 'unit': '[degF]'},
        'symptom_score': {'value': 4},
        'medication_taken': {'medication_ref': 'synthetic-med'},
    }
    key = uuid4().hex
    h = headers(c, 'device')
    h['Idempotency-Key'] = key
    response = client.post(f"/v1/devices/{c['device']}/observations:batch", headers=h, json={
        'batch_id': key, 'sent_at_device': NOW.isoformat(),
        'observations': [dict(type=k, client_obs_id=uuid4().hex,
                              effective_at=NOW.isoformat(), **v) for k, v in kinds.items()]})
    assert response.status_code == 200, response.text
    assert [r['status'] for r in response.json()['results']] == ['accepted'] * 6
    response = client.get('/fhir/Observation', headers=headers(c, 'clinician'),
                          params={'patient': str(c['patient']), '_count': 10})
    assert response.status_code == 200, response.text
    bundle = response.json()
    assert bundle['resourceType'] == 'Bundle' and bundle['type'] == 'searchset'
    resources = [e['resource'] for e in bundle['entry']]
    assert len(resources) == len({r['id'] for r in resources}) == 6
    codes = {'8867-4': 'heart_rate', '2708-6': 'spo2', '85354-9': 'blood_pressure', '8310-5': 'body_temp'}
    by_kind = {}
    for r in resources:
        assert r['subject']['reference'] == f"Patient/{c['patient']}"
        from datetime import datetime
        assert datetime.fromisoformat(r['effectiveDateTime']) == NOW
        coding = r['code'].get('coding')
        kind = codes[coding[0]['code']] if coding else ('medication_taken' if 'valueBoolean' in r else 'symptom_score')
        assert kind not in by_kind
        by_kind[kind] = r
    assert set(by_kind) == set(kinds)
    for kind, value, unit in [('heart_rate',72,'/min'), ('spo2',97,'%'), ('body_temp',37,'Cel'), ('symptom_score',4,'1')]:
        q = by_kind[kind]['valueQuantity']
        assert abs(q['value'] - value) < 0.000001 and q['code'] == unit
        assert q['system'] == 'http://unitsofmeasure.org'
    bp = {x['code']['coding'][0]['code']: x['valueQuantity'] for x in by_kind['blood_pressure']['component']}
    assert set(bp) == {'8480-6', '8462-4'}
    for code, value in [('8480-6',120), ('8462-4',80)]:
        assert bp[code]['value'] == value and bp[code]['code'] == 'mm[Hg]'
    assert by_kind['medication_taken']['valueBoolean'] is True
    assert 'synthetic-med' in by_kind['medication_taken']['note'][0]['text']
    print('PASS six accepted observations; six unique authenticated FHIR resources; normalized values verified')
    if os.getenv('FHIR_HTTP_EXPORT_DIR'):
        out = Path(os.environ['FHIR_HTTP_EXPORT_DIR'])
        out.mkdir(parents=True, exist_ok=True)
        for kind, resource in by_kind.items():
            (out / f'{kind}.json').write_text(json.dumps(resource, indent=2), encoding='utf-8')
        (out / 'searchset.json').write_text(response.text, encoding='utf-8')
        print('Exported six resources and original HTTP Bundle to', out)
