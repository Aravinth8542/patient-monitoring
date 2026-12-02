"""Seed normal synthetic history, one atomic patient transaction at a time."""
import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID
from sqlalchemy import text
from app.database import SessionLocal
from app.services.patient_lock import lock_patient
from scripts.seed_steady_staff import require_local, cohort

PREFIX = 'clinician-history-v1:'
N = 100800


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--patients', type=int, required=True, help='Cumulative target, not additional patients')
    p.add_argument('--staff', default='steady-staff.json')
    p.add_argument('--devices', default='steady-devices.json')
    p.add_argument('--confirm-local-synthetic', action='store_true', required=True)
    a = p.parse_args(); require_local()
    if not 1 <= a.patients <= 200:
        p.error('patients must be 1..200')
    m = json.loads(Path(a.staff).read_text(encoding='utf-8'))
    start, end = (datetime.fromisoformat(m[k]) for k in ('history_start','history_end'))
    if start.utcoffset() != timedelta(0) or end.utcoffset() != timedelta(0) or end-start != timedelta(days=7) or end > datetime.now(timezone.utc):
        raise ValueError('Invalid fixed history interval')
    with SessionLocal.begin() as db:
        groups = cohort(db, a.devices)
    by_tenant = [[c for c in m['clinicians'] if UUID(c['tenant_id']) == tid] for tid in sorted(groups)]
    if any(len(g) != 100 for g in by_tenant):
        raise ValueError('Invalid clinician cohort')
    targets = [c for pair in zip(*by_tenant) for c in pair]
    if len({c['patient_id'] for c in targets}) != 200:
        raise ValueError('Duplicate historical patients')
    for i,c in enumerate(targets[:a.patients],1):
        tid,pid,did = (UUID(c[k]) for k in ('tenant_id','patient_id','device_id'))
        if (pid,did) not in groups[tid]:
            raise ValueError('Not a synthetic cohort patient')
        params = dict(tid=tid,pid=pid,did=did,start=start,end=end,prefix=PREFIX)
        with SessionLocal.begin() as db:
            lock_patient(db,tid,pid)
            if not db.scalar(text('SELECT consent_active FROM patients WHERE id=:pid AND tenant_id=:tid'),params):
                raise ValueError('Consent not active')
            count = db.scalar(text("SELECT count(*) FROM observations WHERE tenant_id=:tid AND patient_id=:pid AND device_id=:did AND client_obs_id LIKE :prefix || '%'"),params)
            if count not in (0,N):
                raise ValueError('Unexpected partial seed; inspect before continuing')
            if count == 0:
                db.execute(text('''INSERT INTO observations (id,tenant_id,patient_id,device_id,client_obs_id,type,value,unit,original_value,original_unit,original_effective_at,effective_at,received_at,clock_skew_flagged,clock_skew_seconds,original_payload)
                    SELECT gen_random_uuid(),:tid,:pid,:did,client_id,kind,val,unit,val,unit,at,at,at,false,0,
                    jsonb_build_object('client_obs_id',client_id,'type',kind,'value',val,'unit',unit,'effective_at',at)
                    FROM (SELECT :prefix || n::text AS client_id,
                      CASE WHEN n%2=0 THEN 'heart_rate' ELSE 'spo2' END AS kind,
                      CASE WHEN n%2=0 THEN 75+n%5 ELSE 97 END AS val,
                      CASE WHEN n%2=0 THEN '/min' ELSE '%' END AS unit,
                      CAST(:start AS timestamptz) + (n/50)*interval '5 minutes' + (n%50)*interval '6 seconds' AS at
                      FROM generate_series(0,100799) AS g(n)) s'''),params)
                db.execute(text('UPDATE patients SET monitoring_started_at=least(monitoring_started_at,:start) WHERE id=:pid AND tenant_id=:tid'),params)
            for grain,trunc in [('hourly','hour'),('daily','day')]:
                # Recompute complete affected UTC buckets including pre-existing live readings.
                table = f'observation_{grain}_aggregates'
                fields = ['count'] + [f'{v}_{op}' for v in ('value','systolic','diastolic') for op in ('sum','min','max','avg')]
                cols = ','.join(fields)
                expr = ','.join(['count(*)']+[f'{op}({v})' for v in ('value','systolic','diastolic') for op in ('sum','min','max','avg')])
                update = ','.join(f'{f}=excluded.{f}' for f in fields)
                db.execute(text(f'''INSERT INTO {table} (id,tenant_id,patient_id,type,bucket_start,{cols})
                    SELECT gen_random_uuid(),tenant_id,patient_id,type,date_trunc('{trunc}',effective_at,'UTC'),{expr}
                    FROM observations WHERE tenant_id=:tid AND patient_id=:pid AND type IN ('heart_rate','spo2')
                    AND effective_at>=date_trunc('{trunc}',CAST(:start AS timestamptz),'UTC')
                    AND effective_at<date_trunc('{trunc}',CAST(:end AS timestamptz)-interval '1 microsecond','UTC')+interval '1 {trunc}'
                    GROUP BY tenant_id,patient_id,type,5 ON CONFLICT (tenant_id,patient_id,type,bucket_start) DO UPDATE SET {update}'''),params)
            verified = db.execute(text("SELECT count(*),min(effective_at),max(effective_at),count(DISTINCT client_obs_id) FROM observations WHERE tenant_id=:tid AND patient_id=:pid AND device_id=:did AND client_obs_id LIKE :prefix || '%'"),params).one()
            if tuple(verified) != (N,start,end-timedelta(seconds=6),N):
                raise ValueError('History verification failed')
        print(f'{i}/{a.patients}: {N} observations verified ({"existing" if count else "inserted"})',flush=True)
    print(f'History verified: {a.patients*N} observations; fixed UTC range {start.isoformat()} to {end.isoformat()}')


if __name__ == '__main__':
    main()
