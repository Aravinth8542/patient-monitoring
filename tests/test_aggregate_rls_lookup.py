"""Direct runtime queries deliberately omit tenant and patient predicates."""
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from app.config import settings
from app.services.staff_auth import hash_staff_token
from app.services.device_auth import hash_device_token
from tests.test_authenticated_runtime_http import runtime_case, headers, upload, patient_path, NOW

TABLES = ('observation_hourly_aggregates', 'observation_daily_aggregates')


def visible(conn, expected):
    for table in TABLES:
        rows = conn.execute(text(f'SELECT DISTINCT patient_id FROM public.{table}')).scalars().all()
        assert set(rows) == set(expected)


def authorize(conn, c, role):
    conn.execute(text('SELECT * FROM public.app_authorize_staff(:digest)'),
                 {'digest': hash_staff_token(c['tokens'][role])})
    assert conn.execute(text('SELECT public.app_current_staff()')).scalar_one() is not None


def test_aggregate_rls_direct_runtime(runtime_case):
    c, client = runtime_case
    assert upload(c, client).status_code == 200
    assert upload(c, client, 'other_device', 'other_device').status_code == 200
    # Give the unassigned emergency patient real aggregate rows to protect.
    with c['owner'].begin() as conn:
        for table in TABLES:
            conn.execute(text(f'''INSERT INTO public.{table}
                (id,tenant_id,patient_id,type,bucket_start,count,value_sum,value_min,value_max,value_avg)
                VALUES (gen_random_uuid(),:tenant,:patient,'spo2',:at,1,97,97,97,97)'''),
                {'tenant': c['tenant'], 'patient': c['emergency'], 'at': NOW})
    runtime = create_engine(settings.runtime_database_url)
    try:
        with runtime.begin() as conn:
            assert conn.execute(text('SELECT current_user')).scalar_one() == 'patient_monitoring_runtime'
            visible(conn, [])
            conn.execute(text("SELECT set_config('app.tenant_id', :t, true), set_config('app.staff_id', :s, true), set_config('app.tenant_signature','forged',true), set_config('app.staff_signature','forged',true)"),
                         {'t': str(c['tenant']), 's': str(c['clinician'])})
            visible(conn, [])
        for role, expected in [('clinician', [c['patient']]), ('auditor', []), ('unassigned', [])]:
            with runtime.begin() as conn:
                authorize(conn, c, role)
                visible(conn, expected)
        with runtime.begin() as conn:
            conn.execute(text('SELECT public.app_authorize_device(:id,:digest)'),
                         {'id': c['device'], 'digest': hash_device_token(c['tokens']['device'])})
            # Device context is limited to its own patient.
            visible(conn, [c['patient']])
        for table in TABLES:
            with pytest.raises(DBAPIError) as exc:
                with runtime.begin() as conn:
                    authorize(conn, c, 'clinician')
                    conn.execute(text(f'UPDATE public.{table} SET count=0'))
            assert exc.value.orig.sqlstate == '42501'
        h = headers(c, 'clinician')
        assert client.post(patient_path(c,'emergency')+'/break-glass', headers=h,
                           json={'reason':'Emergency assessment required'}).status_code == 200
        with runtime.begin() as conn:
            authorize(conn, c, 'clinician')
            for minutes, allowed in [(-1,False),(0,True),(14,True),(15,False),(16,False)]:
                conn.execute(text("SELECT set_config('app.test_authorization_now', :at, true)"),
                             {'at': (NOW+timedelta(minutes=minutes)).isoformat()})
                visible(conn, [c['patient'], c['emergency']] if allowed else [c['patient']])
            conn.execute(text("SELECT set_config('app.test_authorization_now', :at, true)"), {'at': NOW.isoformat()})
            with c['owner'].begin() as owner:
                owner.execute(text('UPDATE public.patients SET consent_active=false WHERE id IN (:p,:e)'),
                              {'p':c['patient'], 'e':c['emergency']})
            # New statement in same transaction must see revoked consent.
            visible(conn, [])
        with runtime.begin() as conn:
            visible(conn, [])
    finally:
        runtime.dispose()


def test_staff_context_cannot_become_device(runtime_case):
    c, client = runtime_case
    assert upload(c, client).status_code == 200
    runtime = create_engine(settings.runtime_database_url)
    try:
        with runtime.begin() as conn:
            authorize(conn, c, 'auditor')
            conn.execute(text("SELECT set_config('app.staff_signature','',true), set_config('app.device_id',:d,true), set_config('app.device_signature','forged',true)"), {'d':str(c['device'])})
            assert conn.execute(text('SELECT public.app_current_device()')).scalar_one() is None
            for table in ('patients','observations','devices','staff_users','care_team_memberships','ingestion_requests'):
                assert conn.execute(text(f'SELECT count(*) FROM public.{table}')).scalar_one() == 0
            visible(conn, [])
        with runtime.begin() as conn:
            conn.execute(text('SELECT public.app_authorize_device(:id,:digest)'), {'id':c['device'],'digest':hash_device_token(c['tokens']['device'])})
            assert conn.execute(text('SELECT public.app_current_device()')).scalar_one() == c['device']
            assert conn.execute(text('SELECT id FROM public.patients')).scalars().all() == [c['patient']]
            assert conn.execute(text('SELECT id FROM public.devices')).scalars().all() == [c['device']]
            assert conn.execute(text('SELECT count(*) FROM public.staff_users')).scalar_one() == 0
            conn.execute(text('SELECT public.app_authorize_device(:id,:digest)'), {'id':c['device'],'digest':'wrong'})
            assert conn.execute(text('SELECT public.app_current_device()')).scalar_one() is None
            visible(conn, [])
    finally:
        runtime.dispose()
