from uuid import uuid4
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from app.database import open_alert_session


def test_processor_without_job_cannot_read_or_forge_scope():
    with open_alert_session() as db:
        assert db.execute(text('SELECT current_database()')).scalar_one() == 'patient_monitoring_test'
        for table in ('patients','observations','tenants','alerts'):
            assert db.execute(text(f'SELECT count(*) FROM public.{table}')).scalar_one() == 0
        assert not db.execute(text('SELECT public.app_authorize_alert_job(:job)'), {'job':uuid4()}).scalar_one()
        db.execute(text("SELECT set_config('app.processor_signature','forged',true)"))
        assert not db.execute(text('SELECT public.app_processor_scope(:tenant,:patient)'), {'tenant':uuid4(),'patient':uuid4()}).scalar_one()
        with pytest.raises(DBAPIError):
            db.execute(text("SELECT public.app_record_system_alert_audit(:alert,'create',now(),'{}'::jsonb)"), {'alert':uuid4()})
