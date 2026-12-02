from datetime import datetime, timedelta, timezone
from sqlalchemy import create_engine, text
from app.config import settings
from tests.test_authenticated_runtime_http import runtime_case, headers, patient_path, NOW


def test_production_authorization_clock_ignores_override(runtime_case, monkeypatch):
    c, client = runtime_case
    monkeypatch.setattr(settings, 'test_mode', False)
    with c['owner'].begin() as conn:
        conn.execute(text('UPDATE app_private.authorization_clock_config SET enabled=false WHERE id=1'))
    runtime = create_engine(settings.runtime_database_url)
    try:
        h = headers(c, 'clinician')
        path = patient_path(c, 'emergency')
        response = client.post(path+'/break-glass', headers=h, json={'reason':'Emergency assessment required'})
        assert response.status_code == 200
        with c['owner'].begin() as conn:
            row = conn.execute(text('SELECT granted_at, expires_at FROM break_glass_grants WHERE patient_id=:id'), {'id':c['emergency']}).one()
            assert abs((row.granted_at-datetime.now(timezone.utc)).total_seconds()) < 60
            assert row.expires_at-row.granted_at == timedelta(minutes=15)
            conn.execute(text("UPDATE break_glass_grants SET expires_at=clock_timestamp()-interval '1 second' WHERE patient_id=:id"), {'id':c['emergency']})
        import hashlib
        with runtime.begin() as conn:
            conn.execute(text('SELECT * FROM public.app_authorize_staff(:digest)'), {'digest':hashlib.sha256(c['tokens']['clinician'].encode()).hexdigest()})
            conn.execute(text("SELECT set_config('app.test_authorization_now', :at, true)"), {'at':row.granted_at.isoformat()})
            assert not conn.execute(text('SELECT public.app_staff_can_read(:id)'), {'id':c['emergency']}).scalar_one()
    finally:
        runtime.dispose()
        with c['owner'].begin() as conn:
            conn.execute(text('UPDATE app_private.authorization_clock_config SET enabled=true WHERE id=1'))
