"""Real HTTP checks against the isolated local replay stack only."""
import argparse
import subprocess
from datetime import datetime, timezone
from uuid import uuid4

import httpx
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from app.config import settings
from app.models import Tenant, Patient, Device
from app.models.staff import StaffUser, CareTeamMembership
from app.services.device_auth import generate_device_token, hash_device_token
from app.services.staff_auth import new_staff_token, hash_staff_token


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--confirm-local-synthetic', action='store_true', required=True)
    parser.parse_args()
    url = make_url(settings.database_url)
    if url.host not in ('localhost', '127.0.0.1', '::1') or url.database != 'patient_monitoring':
        raise SystemExit('Requires local synthetic database configuration')
    engine = create_engine(url.set(host='127.0.0.1', port=5435), hide_parameters=True)
    tid, pid, did, cid, outsider = [uuid4() for _ in range(5)]
    device, clinician, other = generate_device_token(), new_staff_token(), new_staff_token()
    marker = 'SYNTHETIC_PRIVATE_' + uuid4().hex
    now = datetime.now(timezone.utc)
    with Session(engine) as db, db.begin():
        db.add(Tenant(id=tid, name=marker)); db.flush()
        db.add(Patient(id=pid, tenant_id=tid, external_id=marker, timezone='UTC', consent_active=True, monitoring_started_at=now)); db.flush()
        db.add(Device(id=did, tenant_id=tid, patient_id=pid, token_hash=hash_device_token(device)))
        db.add_all([StaffUser(id=cid, tenant_id=tid, role='clinician', token_hash=hash_staff_token(clinician)), StaffUser(id=outsider, tenant_id=tid, role='clinician', token_hash=hash_staff_token(other))]); db.flush()
        db.add(CareTeamMembership(tenant_id=tid, patient_id=pid, staff_id=cid))
    engine.dispose()
    def headers(token): return {'Authorization': 'Bearer '+token}
    secrets = [device, clinician, other, marker, '83.174629']
    def safe(response):
        assert not any(s in response.text for s in secrets), 'Sensitive marker in response'
    with httpx.Client(base_url='http://127.0.0.1:8020', timeout=10, trust_env=False) as client:
        key = uuid4().hex
        base = {'effective_at': now.isoformat()}
        body = {'batch_id': key, 'sent_at_device': now.isoformat(), 'observations': [
            {**base, 'client_obs_id': uuid4().hex, 'type':'heart_rate', 'value':83.174629, 'unit':'/min'},
            {**base, 'client_obs_id': uuid4().hex, 'type':'medication_taken', 'medication_ref':marker},
            {**base, 'client_obs_id': uuid4().hex, 'type':'heart_rate', 'value':marker, 'unit':'/min'}]}
        r = client.post(f'/v1/devices/{did}/observations:batch', headers={**headers(device),'Idempotency-Key':key}, json=body)
        assert r.status_code == 200, f'Ingestion HTTP {r.status_code}'
        assert [x['status'] for x in r.json()['results']] == ['accepted','accepted','rejected']
        safe(r); print('PASS authenticated partial acceptance and sanitized rejection')
        r = client.get(f'/v1/patients/{pid}', headers=headers(other))
        assert r.status_code == 404; safe(r); print('PASS unauthorized patient read')
        r = client.get('/fhir/Observation', headers=headers(clinician), params={'patient':str(pid)})
        assert r.status_code == 200 and marker in r.text
        print('PASS authorized medication export (legitimate disclosure)')
        r = client.get('/fhir/Observation', headers=headers(clinician), params={'patient':str(pid),'code':marker})
        assert r.status_code == 422; safe(r); print('PASS invalid FHIR query response')
    cmd = ['docker','compose','-p','pm_replay','-f','compose.yaml','-f','compose.fresh-test.yaml','-f','compose.replay.yaml','logs','--no-color','api']
    logs = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
    assert str(did) in logs, 'Request access log not found'
    labels = ['device token','clinician token','unassigned clinician token','private marker','measurement value']
    leaks = [label for label, value in zip(labels,secrets) if value in logs]
    for label in labels: print(('FAIL' if label in leaks else 'PASS')+' API logs: '+label)
    if leaks: raise SystemExit('RESULT: FAIL — sensitive markers present in API logs')
    print('RESULT: PASS')


if __name__ == '__main__':
    main()
