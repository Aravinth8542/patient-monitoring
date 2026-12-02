"""Local synthetic benchmark staff; credential manifest is private and reusable."""
import argparse
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4
from sqlalchemy import select, insert, text
from sqlalchemy.engine import make_url
from app.config import settings
from app.database import SessionLocal
from app.models import Tenant, Patient, Device, StaffUser, CareTeamMembership
from app.services.device_auth import hash_device_token
from app.services.staff_auth import new_staff_token, hash_staff_token


def require_local():
    url = make_url(settings.database_url)
    if url.database != 'patient_monitoring' or url.host not in ('localhost', '127.0.0.1', '::1'):
        raise SystemExit('Requires local patient_monitoring database')


def cohort(db, path):
    entries = json.loads(Path(path).read_text(encoding='utf-8'))
    tokens = {UUID(x['device_id']): hash_device_token(x['token']) for x in entries}
    if len(entries) != 20000 or len(tokens) != 20000:
        raise ValueError('Expected 20000 unique benchmark devices')
    rows = db.execute(select(Device.id, Device.tenant_id, Device.patient_id, Device.token_hash,
        Tenant.name, Patient.external_id, Patient.consent_active).join(Tenant, Tenant.id == Device.tenant_id)
        .join(Patient, Patient.id == Device.patient_id).where(Device.id.in_(tokens))).all()
    groups = defaultdict(list)
    for r in rows:
        if r.token_hash != tokens[r.id] or r.name != f'Steady synthetic {r.tenant_id}' or r.external_id != f'STEADY-{r.patient_id}' or not r.consent_active:
            raise ValueError('Device cohort validation failed')
        groups[r.tenant_id].append((r.patient_id, r.id))
    if len(groups) != 2 or any(len(v) != 10000 or len({p for p,d in v}) != 10000 for v in groups.values()):
        raise ValueError('Expected two synthetic tenants of 10000 distinct patients')
    return groups


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--devices', default='steady-devices.json')
    p.add_argument('--output', default='steady-staff.json')
    p.add_argument('--confirm-local-synthetic', action='store_true', required=True)
    a = p.parse_args(); require_local()
    out = Path(a.output)
    with SessionLocal.begin() as db:
        db.execute(text('SELECT pg_advisory_xact_lock(739102601)'))
        groups = cohort(db, a.devices)
        if out.exists():
            manifest = json.loads(out.read_text(encoding='utf-8'))
        else:
            if db.scalar(select(StaffUser.id).where(StaffUser.tenant_id.in_(groups)).limit(1)):
                raise ValueError('Staff already exist; recover original manifest instead of recreating credentials')
            end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
            manifest = dict(history_start=(end-timedelta(days=7)).isoformat(), history_end=end.isoformat(), clinicians=[], auditors=[])
            for tid, pairs in sorted(groups.items()):
                pairs.sort()
                for i in range(100):
                    assigned = pairs[i::100]
                    manifest['clinicians'].append(dict(staff_id=str(uuid4()), tenant_id=str(tid), token=new_staff_token(), patient_id=str(assigned[0][0]), device_id=str(assigned[0][1])))
                manifest['auditors'].append(dict(staff_id=str(uuid4()), tenant_id=str(tid), token=new_staff_token()))
            # Persist credentials before DB commit; rerun can recover a rolled-back transaction.
            with out.open('x', encoding='utf-8') as f:
                json.dump(manifest, f, indent=2)
        staff_rows = []; memberships = []
        for tid, pairs in sorted(groups.items()):
            pairs.sort()
            clinicians = [x for x in manifest['clinicians'] if UUID(x['tenant_id']) == tid]
            auditors = [x for x in manifest['auditors'] if UUID(x['tenant_id']) == tid]
            if len(clinicians) != 100 or len(auditors) != 1:
                raise ValueError('Invalid staff manifest')
            for i, c in enumerate(clinicians):
                assigned = pairs[i::100]
                if (UUID(c['patient_id']), UUID(c['device_id'])) != assigned[0]:
                    raise ValueError('Manifest does not match cohort')
                memberships.extend(dict(tenant_id=tid, staff_id=UUID(c['staff_id']), patient_id=pid) for pid,did in assigned)
            for role, people in [('clinician', clinicians), ('auditor', auditors)]:
                staff_rows.extend(dict(id=UUID(x['staff_id']), tenant_id=tid, role=role, token_hash=hash_staff_token(x['token'])) for x in people)
        existing = db.execute(select(StaffUser.id, StaffUser.tenant_id, StaffUser.role, StaffUser.token_hash).where(StaffUser.tenant_id.in_(groups))).all()
        expected = {(x['id'],x['tenant_id'],x['role'],x['token_hash']) for x in staff_rows}
        if existing:
            if set(map(tuple, existing)) != expected:
                raise ValueError('Existing staff differ from manifest')
        else:
            db.execute(insert(StaffUser), staff_rows)
        actual = set(map(tuple, db.execute(select(CareTeamMembership.tenant_id, CareTeamMembership.staff_id, CareTeamMembership.patient_id).where(CareTeamMembership.tenant_id.in_(groups))).all()))
        wanted = {(x['tenant_id'],x['staff_id'],x['patient_id']) for x in memberships}
        if actual and actual != wanted:
            raise ValueError('Existing memberships differ from manifest')
        if not actual:
            db.execute(insert(CareTeamMembership), memberships)
    print('Verified 200 clinicians, 2 auditors, 20000 memberships. Keep steady-staff.json private; do not commit.')


if __name__ == '__main__':
    main()
