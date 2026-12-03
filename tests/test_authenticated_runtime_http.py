"""HTTP integration with real bearer authentication and independent runtime sessions."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.config import settings
from app.main import app
from app.models.patient import Patient
from app.models.staff import StaffUser, CareTeamMembership
from app.services.device_auth import hash_device_token
from app.services.staff_auth import hash_staff_token
from app.services.pending_alert_processor import process_due_jobs
from tests.alert_helpers import setup_patient

NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)

@pytest.fixture
def runtime_case(monkeypatch):
    for url in (settings.database_url, settings.test_database_url,
                settings.runtime_database_url, settings.alert_database_url):
        assert url and make_url(url).database == 'patient_monitoring_test'
    assert not app.dependency_overrides
    monkeypatch.setattr(settings, 'test_mode', True)
    owner = create_engine(settings.test_database_url, pool_pre_ping=True)
    tenants = []
    tokens = {k: uuid4().hex for k in ('device', 'other_device', 'clinician', 'auditor', 'unassigned')}
    try:
        with Session(owner) as db:
            t, p, d = setup_patient(db)
            other, op, od = setup_patient(db)
            d.token_hash = hash_device_token(tokens['device'])
            od.token_hash = hash_device_token(tokens['other_device'])
            p.monitoring_started_at = NOW - timedelta(hours=1)
            emergency = Patient(tenant_id=t.id, external_id=uuid4().hex, timezone='UTC')
            db.add(emergency)
            staff = {}
            for k in ('clinician', 'auditor', 'unassigned'):
                staff[k] = StaffUser(tenant_id=t.id, role='auditor' if k == 'auditor' else 'clinician', token_hash=hash_staff_token(tokens[k]))
                db.add(staff[k])
            db.flush()
            db.add(CareTeamMembership(tenant_id=t.id, staff_id=staff['clinician'].id, patient_id=p.id))
            case = dict(patient=p.id, emergency=emergency.id, other=op.id, device=d.id,
                        other_device=od.id, clinician=staff['clinician'].id, tenant=t.id,
                        tokens=tokens, owner=owner)
            tenants = [t.id, other.id]
            db.commit()
        with TestClient(app) as client:
            yield case, client
    finally:
        try:
            with owner.begin() as conn:
                for tenant in tenants:
                    params = {'id': tenant}
                    conn.execute(text('DELETE FROM ingestion_requests WHERE device_id IN (SELECT id FROM devices WHERE tenant_id=:id)'), params)
                    conn.execute(text('ALTER TABLE audit_events DISABLE TRIGGER audit_no_update_delete'))
                    conn.execute(text('DELETE FROM audit_events WHERE tenant_id=:id'), params)
                    conn.execute(text('ALTER TABLE audit_events ENABLE TRIGGER audit_no_update_delete'))
                    for table in ('break_glass_grants', 'care_team_memberships', 'pending_alert_evaluations', 'alerts', 'observation_hourly_aggregates', 'observation_daily_aggregates', 'observations', 'devices', 'staff_users', 'patients'):
                        conn.execute(text(f'DELETE FROM {table} WHERE tenant_id=:id'), params)
                    conn.execute(text('DELETE FROM tenants WHERE id=:id'), params)
        finally:
            owner.dispose()


def headers(c, role):
    h = {'X-Test-Now': NOW.isoformat()}
    if role is not None:
        h['Authorization'] = 'Bearer ' + c['tokens'].get(role, 'invalid-token')
    return h


def upload(c, client, role='device', device='device'):
    key = uuid4().hex
    h = headers(c, role)
    h['Idempotency-Key'] = key
    return client.post(f"/v1/devices/{c[device]}/observations:batch", headers=h, json={
        'batch_id': key, 'sent_at_device': NOW.isoformat(), 'observations': [
            {'client_obs_id': uuid4().hex, 'type': 'spo2', 'value': 90, 'unit': '%',
             'effective_at': (NOW-timedelta(minutes=m)).isoformat()} for m in (10,5,0)]})


def patient_path(c, key='patient'):
    return f"/v1/patients/{c[key]}"


def test_real_device_credentials(runtime_case):
    c, client = runtime_case
    for role in (None, 'invalid', 'clinician', 'other_device'):
        assert upload(c, client, role).status_code == 401
    assert upload(c, client, 'device', 'other_device').status_code == 401
    with c['owner'].connect() as conn:
        assert conn.execute(text('SELECT count(*) FROM observations WHERE tenant_id=:id'), {'id':c['tenant']}).scalar_one() == 0
    assert upload(c, client).status_code == 200


def test_real_staff_credentials_and_scope(runtime_case):
    c, client = runtime_case
    for role in (None, 'invalid', 'device'):
        assert client.get('/v1/staff/me', headers=headers(c, role)).status_code == 401
    h = headers(c, 'clinician')
    r = client.get('/v1/staff/me', headers=h)
    assert r.status_code == 200 and r.json()['id'] == str(c['clinician'])
    assert client.get(patient_path(c), headers=h).status_code == 200
    for key in ('emergency', 'other'):
        assert client.get(patient_path(c,key), headers=h).status_code == 404
    assert client.get(patient_path(c), headers=headers(c,'unassigned')).status_code == 404
    assert client.get(patient_path(c), headers=headers(c,'auditor')).status_code == 403


def test_real_rollups_and_fhir(runtime_case):
    c, client = runtime_case
    assert upload(c, client).status_code == 200
    h = headers(c,'clinician')
    for granularity in ('hour','day'):
        path = '/rollups?granularity='+granularity+'&metric=spo2'
        r = client.get(patient_path(c)+path, headers=h)
        assert r.status_code == 200 and r.json()['aggregates']
        assert client.get(patient_path(c,'other')+path, headers=h).status_code == 404
        assert client.get(patient_path(c)+path, headers=headers(c,'auditor')).status_code == 403
    for key, status in [('patient',200),('emergency',404),('other',404)]:
        r = client.get('/fhir/Observation', params={'patient':str(c[key])}, headers=h)
        assert r.status_code == status
        if status == 200:
            assert len(r.json()['entry']) == 3
    assert client.get('/fhir/Observation', params={'patient':str(c['patient'])}, headers=headers(c,'auditor')).status_code == 403

    with c['owner'].connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM audit_events WHERE patient_id=:id AND action='patient_fhir_export'"), {'id':c['patient']}).scalar_one() == 1


def test_real_alert_lifecycle(runtime_case):
    c, client = runtime_case
    assert upload(c, client).status_code == 200
    process_due_jobs(NOW)
    h = headers(c,'clinician')
    r = client.get(patient_path(c)+'/alerts', headers=h)
    assert r.status_code == 200
    alert, = [a for a in r.json()['alerts'] if a['rule']=='low_spo2']
    path = '/v1/alerts/'+alert['id']
    assert client.post(path+'/acknowledge', headers=headers(c,'unassigned')).status_code == 404
    assert client.post(path+'/acknowledge', headers=headers(c,'auditor')).status_code == 403
    for action, status in [('acknowledge','acknowledged'),('resolve','resolved')]:
        r = client.post(path+'/'+action, headers=h)
        assert r.status_code == 200 and r.json()['status'] == status
    with c['owner'].connect() as conn:
        row = conn.execute(text('SELECT acknowledged_by,resolved_by FROM alerts WHERE id=:id'), {'id':alert['id']}).one()
        assert row.acknowledged_by == row.resolved_by == c['clinician']


def test_real_break_glass_and_expiry(runtime_case):
    c, client = runtime_case
    h = headers(c,'clinician')
    path = patient_path(c,'emergency')
    assert client.get(path, headers=h).status_code == 404
    body = {'reason':'Emergency assessment required'}
    assert client.post(patient_path(c,'other')+'/break-glass', json=body, headers=h).status_code == 404
    assert client.post(path+'/break-glass', json=body, headers=h).status_code == 200
    assert client.get(path, headers=h).status_code == 200
    for minutes, status in ((14, 200), (15, 404), (16, 404), (-1, 404)):
        shifted = dict(h, **{'X-Test-Now': (NOW + timedelta(minutes=minutes)).isoformat()})
        assert client.get(path, headers=shifted).status_code == status
    with c['owner'].connect() as conn:
        actions = conn.execute(text('SELECT action FROM audit_events WHERE patient_id=:id'), {'id':c['emergency']}).scalars().all()
        assert 'break_glass_granted' in actions and 'patient_emergency_read' in actions


def test_real_consent_revocation(runtime_case):
    c, client = runtime_case
    h = headers(c,'clinician')
    assert upload(c, client).status_code == 200
    r = client.post(patient_path(c)+'/consent/revoke', headers=h)
    assert r.status_code == 200 and r.json()['consent_active'] is False
    assert upload(c, client).status_code == 403
    for suffix in ('','/alerts','/rollups?granularity=hour'):
        assert client.get(patient_path(c)+suffix, headers=h).status_code == 404
    assert client.get('/fhir/Observation', params={'patient':str(c['patient'])}, headers=h).status_code == 404
    with c['owner'].connect() as conn:
        assert conn.execute(text('SELECT count(*) FROM observations WHERE patient_id=:id'), {'id':c['patient']}).scalar_one() == 3


def test_real_auditor_access(runtime_case):
    c, client = runtime_case
    assert client.get(patient_path(c), headers=headers(c,'clinician')).status_code == 200
    h = headers(c,'auditor')
    r = client.get('/v1/audit/events', headers=h)
    assert r.status_code == 200
    assert any(e['action']=='patient_metadata_read' for e in r.json()['events'])
    r = client.get('/v1/audit/verify', headers=h)
    assert r.status_code == 200 and r.json()['valid'] is True
    for path in ('/v1/audit/events','/v1/audit/verify'):
        assert client.get(path, headers=headers(c,'clinician')).status_code == 403
    assert client.get(patient_path(c)+'/alerts', headers=h).status_code == 403


def test_validation_does_not_echo_input(runtime_case):
    c, client = runtime_case
    marker = 'private-invalid-patient-value'
    response = client.get('/fhir/Observation', params={'patient': marker}, headers=headers(c,'clinician'))
    assert response.status_code == 422
    assert marker not in response.text
    assert response.json() == {'detail': 'request_validation_failed'}


def test_device_ingestion_audit_replay_and_paging(runtime_case):
    c, client = runtime_case
    key = uuid4().hex
    h = dict(headers(c, 'device'), **{'Idempotency-Key': key})
    path = f"/v1/devices/{c['device']}/observations:batch"
    payload = {'batch_id': key, 'sent_at_device': NOW.isoformat(), 'observations': [
        {'client_obs_id': uuid4().hex, 'type': 'heart_rate', 'value': 75,
         'unit': '/min', 'effective_at': NOW.isoformat()}]}
    first = client.post(path, headers=h, json=payload)
    assert first.status_code == 200
    assert first.json()['results'][0]['status'] == 'accepted'
    assert client.post(path, headers=h, json=payload).json() == first.json()
    assert client.post(path, headers=dict(h, **{'Idempotency-Key': uuid4().hex}), json=payload).json()['results'][0]['status'] == 'duplicate'
    with c['owner'].connect() as conn:
        row = conn.execute(text("SELECT actor_id, patient_id, reason FROM audit_events WHERE tenant_id=:t AND action='device_ingestion'"), {'t':c['tenant']}).one()
        assert row.actor_id == c['device'] and row.patient_id == c['patient']
        assert 'accepted_count' in row.reason
    auditor = headers(c, 'auditor')
    assert client.get('/v1/audit/verify', headers=auditor).json()['valid'] is True
    page = client.get('/v1/audit/events', headers=auditor, params={'limit':1}).json()
    assert page['next_before'] is not None
    second = client.get('/v1/audit/events', headers=auditor, params={'limit':1,'before':page['next_before']}).json()
    event, = second['events']
    assert event['action'] == 'device_ingestion' and event['patient_id'] == str(c['patient'])
    assert event['id'] != page['events'][0]['id']


def test_ingestion_invalid_discriminator_not_echoed(runtime_case):
    c, client = runtime_case
    marker = 'private-invalid-patient-value'
    key = uuid4().hex
    response = client.post(f"/v1/devices/{c['device']}/observations:batch",
        headers=dict(headers(c,'device'), **{'Idempotency-Key':key}),
        json={'batch_id':key,'sent_at_device':NOW.isoformat(),'observations':[
            {'client_obs_id':marker,'type':marker,'effective_at':NOW.isoformat()}]})
    assert response.status_code == 200
    assert marker not in response.text
    assert response.json()['results'][0]['reason'] == 'validation_error'


def test_consent_revocation_blocks_idempotent_retry(runtime_case):
    c, client = runtime_case
    key = uuid4().hex
    h = dict(headers(c, 'device'), **{'Idempotency-Key': key})
    path = f"/v1/devices/{c['device']}/observations:batch"
    payload = {'batch_id': key, 'sent_at_device': NOW.isoformat(), 'observations': [
        {'client_obs_id': uuid4().hex, 'type': 'heart_rate', 'value': 75,
         'unit': '/min', 'effective_at': NOW.isoformat()}]}
    first = client.post(path, headers=h, json=payload)
    assert first.status_code == 200
    assert first.json()['results'][0]['status'] == 'accepted'
    assert client.post(path, headers=h, json=payload).json() == first.json()
    assert client.post(patient_path(c)+'/consent/revoke', headers=headers(c, 'clinician')).status_code == 200

    def snapshot():
        with c['owner'].connect() as conn:
            return [conn.execute(text(sql), {'id': ident}).scalar_one() for sql, ident in (
                ('SELECT count(*) FROM observations WHERE patient_id=:id', c['patient']),
                ('SELECT count(*) FROM pending_alert_evaluations WHERE patient_id=:id', c['patient']),
                ('SELECT count(*) FROM ingestion_requests WHERE device_id=:id', c['device']),
                ("SELECT count(*) FROM audit_events WHERE patient_id=:id AND action='device_ingestion'", c['patient']))]

    before = snapshot()
    assert before[0] == before[2] == before[3] == 1
    retry = client.post(path, headers=h, json=payload)
    assert retry.status_code == 403
    assert retry.json() == {'detail': 'consent_inactive'}
    assert snapshot() == before


def test_consent_revocation_blocks_fhir_cursor(runtime_case):
    c, client = runtime_case
    assert upload(c, client).status_code == 200
    h = headers(c, 'clinician')
    first = client.get('/fhir/Observation', params={'patient': str(c['patient']), '_count': 1}, headers=h)
    assert first.status_code == 200
    assert len(first.json()['entry']) == 1
    next_url = next(link['url'] for link in first.json()['link'] if link['relation'] == 'next')
    second = client.get(next_url, headers=h)
    assert second.status_code == 200 and len(second.json()['entry']) == 1
    assert client.post(patient_path(c)+'/consent/revoke', headers=h).status_code == 200
    denied = client.get(next_url, headers=h)
    assert denied.status_code == 404
    assert denied.json() == {'detail': 'patient_not_found'}


def test_consent_revocation_blocks_existing_break_glass(runtime_case):
    c, client = runtime_case
    emergency = headers(c, 'unassigned')
    path = patient_path(c)
    assert client.get(path, headers=emergency).status_code == 404
    grant = client.post(path+'/break-glass', headers=emergency, json={'reason': 'Emergency assessment required'})
    assert grant.status_code == 200
    assert datetime.fromisoformat(grant.json()['expires_at']) > NOW
    paths = (path, path+'/alerts', path+'/rollups?granularity=hour&metric=spo2',
             '/fhir/Observation?patient='+str(c['patient']))
    for url in paths:
        assert client.get(url, headers=emergency).status_code == 200
    assert client.post(path+'/consent/revoke', headers=headers(c, 'clinician')).status_code == 200
    for url in paths:
        assert client.get(url, headers=emergency).status_code == 404


def test_consent_revocation_blocks_alert_transitions(runtime_case):
    c, client = runtime_case
    assert upload(c, client).status_code == 200
    process_due_jobs(NOW)
    h = headers(c, 'clinician')
    response = client.get(patient_path(c)+'/alerts', headers=h)
    assert response.status_code == 200
    alert, = [a for a in response.json()['alerts'] if a['rule'] == 'low_spo2']
    path = '/v1/alerts/'+alert['id']
    assert alert['status'] == 'open'
    assert client.post(patient_path(c)+'/consent/revoke', headers=h).status_code == 200

    def snapshot():
        with c['owner'].connect() as conn:
            row = conn.execute(text('SELECT status, acknowledged_at, acknowledged_by, resolved_at, resolved_by FROM alerts WHERE id=:id'), {'id': alert['id']}).one()
            count = conn.execute(text("SELECT count(*) FROM audit_events WHERE patient_id=:id AND action IN ('alert_acknowledge','alert_resolve')"), {'id': c['patient']}).scalar_one()
            return row, count

    before = snapshot()
    for action in ('acknowledge', 'resolve'):
        denied = client.post(path+'/'+action, headers=h)
        assert denied.status_code == 404
        assert denied.json() == {'detail': 'alert_not_found'}
        assert snapshot() == before


def test_consent_revocation_preserves_historical_audit(runtime_case):
    c, client = runtime_case
    h = headers(c, 'clinician')
    assert upload(c, client).status_code == 200
    assert client.get(patient_path(c), headers=h).status_code == 200
    assert client.get('/fhir/Observation', params={'patient': str(c['patient'])}, headers=h).status_code == 200

    def rows():
        with c['owner'].connect() as conn:
            return conn.execute(text('SELECT * FROM audit_events WHERE tenant_id=:id ORDER BY chain_sequence'), {'id': c['tenant']}).mappings().all()

    before = rows()
    assert {'device_ingestion', 'patient_metadata_read', 'patient_fhir_export'} <= {r['action'] for r in before}
    assert client.post(patient_path(c)+'/consent/revoke', headers=h).status_code == 200
    after = rows()
    assert after[:len(before)] == before
    event, = after[len(before):]
    assert event['action'] == 'consent_revoked'
    assert event['patient_id'] == c['patient'] and event['actor_id'] == c['clinician']
    auditor = headers(c, 'auditor')
    response = client.get('/v1/audit/events', headers=auditor)
    assert response.status_code == 200
    assert {str(r['id']) for r in before} <= {e['id'] for e in response.json()['events']}
    verification = client.get('/v1/audit/verify', headers=auditor)
    assert verification.status_code == 200 and verification.json()['valid'] is True
