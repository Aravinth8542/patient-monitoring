"""Small real-HTTP scheduler validation against local synthetic development DB."""
import argparse
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
from sqlalchemy.engine import make_url
from app.config import settings
from app.database import SessionLocal
from app.models import Tenant, Patient, Device
from app.models.staff import StaffUser, CareTeamMembership
from app.services.device_auth import generate_device_token, hash_device_token
from app.services.staff_auth import new_staff_token, hash_staff_token


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--confirm-local-synthetic', action='store_true', required=True)
    parser.parse_args()
    url = make_url(settings.database_url)
    if url.database != 'patient_monitoring' or url.host not in ('localhost', '127.0.0.1', '::1') or url.port != 5433:
        raise SystemExit('Requires local development database on port 5433')
    tid, pid, did, cid, aid = [uuid4() for _ in range(5)]
    device, clinician, auditor = generate_device_token(), new_staff_token(), new_staff_token()
    now = datetime.now(timezone.utc)
    with SessionLocal.begin() as db:
        db.add(Tenant(id=tid, name=f'Visibility synthetic {tid}')); db.flush()
        db.add(Patient(id=pid, tenant_id=tid, external_id=str(pid), timezone='UTC', consent_active=True, monitoring_started_at=now-timedelta(hours=1))); db.flush()
        db.add(Device(id=did, tenant_id=tid, patient_id=pid, token_hash=hash_device_token(device)))
        db.add_all([StaffUser(id=cid, tenant_id=tid, role='clinician', token_hash=hash_staff_token(clinician)), StaffUser(id=aid, tenant_id=tid, role='auditor', token_hash=hash_staff_token(auditor))]); db.flush()
        db.add(CareTeamMembership(tenant_id=tid, patient_id=pid, staff_id=cid))
    print('Synthetic tenant:', tid)
    def headers(token): return {'Authorization': 'Bearer '+token}
    with httpx.Client(base_url='http://127.0.0.1:8000', timeout=5, trust_env=False) as client:
        path = f'/v1/patients/{pid}/alerts'
        r = client.get(path, headers=headers(clinician)); r.raise_for_status()
        assert not r.json()['alerts']
        now = datetime.now(timezone.utc)
        key = uuid4().hex
        ids = [uuid4().hex for _ in range(3)]
        started = time.monotonic()
        r = client.post(f'/v1/devices/{did}/observations:batch', headers={**headers(device), 'Idempotency-Key':key}, json={'batch_id':key,'sent_at_device':now.isoformat(),'observations':[{'client_obs_id':i,'type':'spo2','value':90,'unit':'%','effective_at':(now-timedelta(minutes=m)).isoformat()} for i,m in zip(ids,(10,5,0))]})
        r.raise_for_status()
        accepted = time.monotonic()
        assert len(r.json()['results']) == 3 and all(x['status']=='accepted' for x in r.json()['results'])
        print('Accepted observations: 3')
        while time.monotonic()-accepted < 60:
            r = client.get(path, headers=headers(clinician))
            if r.status_code == 503:
                time.sleep(1); continue
            r.raise_for_status()
            alerts = [a for a in r.json()['alerts'] if a['rule']=='low_spo2' and a['status']=='open']
            if alerts:
                assert len(alerts)==1
                elapsed = time.monotonic()-accepted
                print(f'Authenticated alert visibility after acceptance: {elapsed:.3f}s; from request start: {time.monotonic()-started:.3f}s')
                assert elapsed <= 60
                break
            time.sleep(.5)
        else:
            raise AssertionError('Alert not visible within 60 seconds')
        r = client.get('/v1/audit/events', headers=headers(auditor), params={'limit':100}); r.raise_for_status()
        actions = [e['action'] for e in r.json()['events']]
        assert actions.count('alert_system_create')==1 and 'patient_alerts_read' in actions
        r = client.get('/v1/audit/verify', headers=headers(auditor)); r.raise_for_status()
        assert r.json()['valid'] is True
        print('Authenticated audit events and chain: PASS')
        assert client.get(path, headers=headers(auditor)).status_code==403
        assert client.get('/v1/audit/verify', headers=headers(clinician)).status_code==403
        print('Role separation: PASS')
    print('RESULT: PASS')


if __name__ == '__main__':
    main()
