"""Restricted runtime sessions cannot forge device audit attribution."""
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from app.config import settings
from app.services.device_auth import hash_device_token
from tests.test_authenticated_runtime_http import runtime_case, NOW


@pytest.mark.parametrize('mode', ['wrong_patient', 'wrong_device', 'unauthenticated_writer'])
def test_device_audit_forgery_rejected(runtime_case, mode):
    c, client = runtime_case
    runtime = create_engine(settings.runtime_database_url)
    try:
        with pytest.raises(DBAPIError) as exc:
            with runtime.begin() as conn:
                assert conn.execute(text('SELECT current_user')).scalar_one() == 'patient_monitoring_runtime'
                if mode == 'unauthenticated_writer':
                    conn.execute(text('SELECT public.app_record_device_ingestion(1,:now)'), {'now':NOW})
                else:
                    conn.execute(text('SELECT public.app_authorize_device(:id,:digest)'),
                                 {'id':c['device'], 'digest':hash_device_token(c['tokens']['device'])})
                    assert conn.execute(text('SELECT public.app_current_device()')).scalar_one() == c['device']
                    conn.execute(text("""INSERT INTO public.audit_events(tenant_id,actor_id,patient_id,action,occurred_at,reason)
                        VALUES (:tenant,:actor,:patient,'device_ingestion',:now,'forged')"""),
                        {'tenant':c['tenant'], 'actor':c['other_device'] if mode=='wrong_device' else c['device'],
                         'patient':c['emergency'] if mode=='wrong_patient' else c['patient'], 'now':NOW})
        assert exc.value.orig.sqlstate == '42501'
        with c['owner'].connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='device_ingestion'"), {'t':c['tenant']}).scalar_one() == 0
    finally:
        runtime.dispose()
