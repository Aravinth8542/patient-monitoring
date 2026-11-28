"""Historical invalid alerts do not block valid replacement episodes."""
from datetime import datetime, timezone
from uuid import uuid4
import pytest
from sqlalchemy.exc import IntegrityError
from app.models.alert import Alert
from app.models.patient import Patient
from app.models.tenant import Tenant


@pytest.mark.parametrize('historical_status', ['retracted', 'superseded'])
def test_historical_episode_key_reuse(db_session, historical_status):
    now = datetime.now(timezone.utc)
    tenant = Tenant(id=uuid4(), name='unique-' + uuid4().hex)
    db_session.add(tenant)
    db_session.flush()
    patient = Patient(id=uuid4(), tenant_id=tenant.id, external_id=uuid4().hex,
                      timezone='UTC', consent_active=True)
    db_session.add(patient)
    db_session.flush()

    def alert(status):
        return Alert(id=uuid4(), tenant_id=tenant.id, patient_id=patient.id,
                     rule='low_spo2', severity='high', status=status,
                     episode_start=now, created_at=now)

    historical = alert(historical_status)
    db_session.add(historical)
    db_session.flush()
    replacement = alert('open')
    db_session.add(replacement)
    db_session.flush()
    assert historical.id != replacement.id
    for status in ('open', 'acknowledged', 'resolved'):
        replacement.status = status
        db_session.flush()
        with pytest.raises(IntegrityError):
            with db_session.begin_nested():
                db_session.add(alert('open'))
                db_session.flush()
