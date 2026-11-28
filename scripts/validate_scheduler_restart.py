"""Manual Compose restart validation; never connects to development DB."""
import os
import sys
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from sqlalchemy.engine import make_url
from scripts.prepare_test_database import test_owner_url, TEST_DB
from scripts.run_container_api import docker_database_url


def configure():
    os.environ['DATABASE_URL'] = test_owner_url().render_as_string(hide_password=False)
    os.environ['TEST_DATABASE_URL'] = os.environ['DATABASE_URL']
    for key in ('RUNTIME_DATABASE_URL', 'ALERT_DATABASE_URL'):
        os.environ[key] = make_url(docker_database_url(key)).set(database=TEST_DB).render_as_string(hide_password=False)
    os.environ['TEST_MODE'] = '1'
    for key in ('DATABASE_URL', 'TEST_DATABASE_URL', 'RUNTIME_DATABASE_URL', 'ALERT_DATABASE_URL'):
        url = make_url(os.environ[key])
        if url.database != TEST_DB or url.host != 'db':
            raise RuntimeError('Unsafe database target')


def main():
    configure()
    mode = sys.argv[1]
    if mode == 'scheduler':
        sys.argv = [sys.argv[0]]
        from scripts.run_no_data_scheduler import main as run
        run()
        return
    from sqlalchemy import create_engine, text, select
    from sqlalchemy.orm import Session
    from app.models.tenant import Tenant
    from app.models.patient import Patient
    from app.models.device import Device
    from app.models.alert import Alert
    from app.models.pending_alert_evaluation import PendingAlertEvaluation
    from app.services.device_auth import hash_device_token
    from app.main import app
    from fastapi.testclient import TestClient
    engine = create_engine(os.environ['DATABASE_URL'])
    name = 'manual-scheduler-restart-validation'
    with Session(engine) as db:
        tenant = db.scalars(select(Tenant).where(Tenant.name == name)).one_or_none()
        if mode == 'seed':
            assert tenant is None, 'Existing fixture: run cleanup first'
            now = datetime.now(timezone.utc)
            start = now - timedelta(minutes=11)
            token = uuid4().hex
            tenant = Tenant(id=uuid4(), name=name)
            db.add(tenant); db.flush()
            patient = Patient(id=uuid4(), tenant_id=tenant.id, external_id=uuid4().hex, timezone='UTC', consent_active=True, monitoring_started_at=start-timedelta(hours=1))
            db.add(patient); db.flush()
            device = Device(id=uuid4(), tenant_id=tenant.id, patient_id=patient.id, token_hash=hash_device_token(token))
            db.add(device); db.flush()
            device_id = device.id
            db.commit()
            key = uuid4().hex
            with TestClient(app) as client:
                response = client.post(f'/v1/devices/{device_id}/observations:batch', json={'batch_id':key,'sent_at_device':now.isoformat(),'observations':[{'client_obs_id':uuid4().hex,'type':'spo2','effective_at':(start+timedelta(minutes=m)).isoformat(),'value':90,'unit':'%'} for m in (0,5,10)]}, headers={'Authorization':f'Bearer {token}','Idempotency-Key':key,'X-Test-Now':now.isoformat()})
            assert response.status_code == 200, response.text
            assert [r['status'] for r in response.json()['results']] == ['accepted']*3
            mode = 'pending'
        assert tenant is not None, 'Fixture not found'
        tid = tenant.id
        if mode == 'cleanup':
            db.execute(text('ALTER TABLE audit_events DISABLE TRIGGER audit_no_update_delete'))
            db.execute(text('DELETE FROM ingestion_requests WHERE device_id IN (SELECT id FROM devices WHERE tenant_id=:id)'), {'id':tid})
            for table in ('audit_events','pending_alert_evaluations','alerts','observation_hourly_aggregates','observation_daily_aggregates','observations','devices','patients','tenants'):
                column = 'id' if table == 'tenants' else 'tenant_id'
                db.execute(text(f'DELETE FROM {table} WHERE {column}=:id'), {'id':tid})
            db.execute(text('ALTER TABLE audit_events ENABLE TRIGGER audit_no_update_delete'))
            db.commit()
            print('Fixture removed')
            return
        jobs = db.scalars(select(PendingAlertEvaluation).where(PendingAlertEvaluation.tenant_id == tid)).all()
        alerts = db.scalars(select(Alert).where(Alert.tenant_id == tid)).all()
        audits = db.execute(text('SELECT action FROM audit_events WHERE tenant_id=:id'), {'id':tid}).scalars().all()
        print(f'Pending: {len(jobs)}, alerts: {len(alerts)}, audits: {len(audits)}')
        if mode == 'pending':
            assert len(jobs)==1 and not alerts and not audits
        elif mode == 'processed':
            assert not jobs and len(alerts)==1 and alerts[0].rule=='low_spo2'
            assert audits == ['alert_system_create'], audits
            print('Alert ID:', alerts[0].id)
        else:
            raise ValueError(mode)
        print('PASS:', mode)


if __name__ == '__main__':
    main()
