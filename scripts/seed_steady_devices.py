"""Create synthetic patients/devices using the local development owner connection."""
import argparse
import json
import uuid
from pathlib import Path
from sqlalchemy import insert
from sqlalchemy.engine import make_url
from app.config import settings
from app.database import SessionLocal
from app.models import Tenant, Patient, Device
from app.services.device_auth import generate_device_token, hash_device_token


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--devices', type=int, default=20000)
    p.add_argument('--output', default='steady-devices.json')
    p.add_argument('--confirm-local-synthetic', action='store_true', required=True)
    a = p.parse_args()
    url = make_url(settings.database_url)
    if url.database != 'patient_monitoring' or url.host not in ('localhost', '127.0.0.1', '::1'):
        p.error('Requires local patient_monitoring database')
    if a.devices < 1:
        p.error('Positive device count required')
    output = Path(a.output)
    if output.exists():
        p.error('Credential file already exists; reuse it rather than reseeding')
    tenants = [uuid.uuid4(), uuid.uuid4()]
    credentials = []
    # Exclusive creation prevents overwriting existing credentials.
    with output.open('x', encoding='utf-8') as f:
        try:
            with SessionLocal.begin() as db:
                db.execute(insert(Tenant), [{'id': t, 'name': f'Steady synthetic {t}'} for t in tenants])
                for start in range(0, a.devices, 1000):
                    patients, devices = [], []
                    for i in range(start, min(start + 1000, a.devices)):
                        t, patient, device = tenants[i % 2], uuid.uuid4(), uuid.uuid4()
                        token = generate_device_token()
                        patients.append(dict(id=patient, tenant_id=t, external_id=f'STEADY-{patient}', timezone='UTC', consent_active=True))
                        devices.append(dict(id=device, tenant_id=t, patient_id=patient, token_hash=hash_device_token(token)))
                        credentials.append(dict(device_id=str(device), token=token))
                    db.execute(insert(Patient), patients)
                    db.execute(insert(Device), devices)
                json.dump(credentials, f)
                f.flush()
        except BaseException:
            print('Provisioning failed; check database transaction and credential file before retrying.')
            raise
    print(f'Provisioned {len(credentials)} devices in two synthetic tenants. Do not commit {output}.')


if __name__ == '__main__':
    main()
