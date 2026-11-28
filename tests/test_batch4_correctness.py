from datetime import timedelta
from decimal import Decimal
from uuid import uuid4
import pytest
from sqlalchemy import select
from app.models.alert import Alert
from app.services.alert_rules import DEFAULT_RULES
from app.services.clock_skew import resolve_effective_at
from app.services.observation_service import observation_adapter, build_observation
from tests.alert_helpers import T, setup_patient, add_reading, evaluate_patient_alerts


def test_configured_rules_same_metric_and_retrospective(db_session):
    db = db_session
    tenant, patient, device = setup_patient(db)
    tenant.alert_rules = [dict(DEFAULT_RULES[0], id='custom_92'),
                          dict(DEFAULT_RULES[0], id='custom_95', value=95)]
    for minute, value in [(0, 90), (5, 90), (10, 90), (15, 98)]:
        add_reading(db, tenant, patient, device, minute, 'spo2', value)
    db.flush()
    now = T + timedelta(minutes=20)
    assert evaluate_patient_alerts(db, tenant.id, patient.id, now) == 2
    rows = db.scalars(select(Alert).where(Alert.patient_id == patient.id)).all()
    assert {r.rule for r in rows} == {'custom_92', 'custom_95'}
    assert all(r.is_retrospective and r.qualified_at == T + timedelta(minutes=10)
               and r.episode_end == T + timedelta(minutes=15) and r.created_at == now for r in rows)
    assert evaluate_patient_alerts(db, tenant.id, patient.id, now) == 0


def test_exact_age_and_skew_boundaries():
    assert resolve_effective_at(T-timedelta(days=30), T, timedelta(0)) == (T-timedelta(days=30), True)
    with pytest.raises(ValueError, match='30_days'):
        resolve_effective_at(T-timedelta(days=30, microseconds=1), T, timedelta(0))
    assert resolve_effective_at(T-timedelta(minutes=5), T, timedelta(minutes=5)) == (T, False)
    assert resolve_effective_at(T+timedelta(minutes=6), T, -timedelta(minutes=6)) == (T, True)


@pytest.mark.parametrize('payload', [
    {'type':'heart_rate','value':301,'unit':'/min'},
    {'type':'blood_pressure','systolic':80,'diastolic':80,'unit':'mm[Hg]'},
    {'type':'blood_pressure','systolic':300,'diastolic':251,'unit':'mm[Hg]'},
    {'type':'spo2','value':Decimal('1.01'),'unit':'1'},
    {'type':'body_temp','value':Decimal('24.99'),'unit':'Cel'},
    {'type':'symptom_score','value':11},
    {'type':'medication_taken','medication_ref':''},
])
def test_invalid_metric_bounds(payload):
    with pytest.raises(ValueError):
        obs = observation_adapter.validate_python(dict(payload, client_obs_id='bounds', effective_at=T))
        build_observation(obs, uuid4(), uuid4(), uuid4(), received_at=T)
