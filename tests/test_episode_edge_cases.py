"""Targeted measurement reconciliation against PostgreSQL (owner test session)."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models.alert import Alert
from app.services.alert_rules import rules_for
from app.services.episode_evaluator import plan_rule
from app.services.episode_persistence import apply_changes
from app.services.patient_lock import lock_patient
from tests.alert_helpers import T, setup_patient, add_reading


@pytest.fixture
def episode_case(db_session):
    db = db_session
    tenant, patient, device = setup_patient(db)
    rule = next(r for r in rules_for(tenant.alert_rules) if r['id'] == 'low_spo2')
    events = []

    def add(*readings):
        for minute, value in readings:
            add_reading(db, tenant, patient, device, minute, 'spo2', value)
        db.flush()

    def evaluate(first, last, now):
        lock_patient(db, tenant.id, patient.id)
        at = T + timedelta(minutes=now)
        changes = plan_rule(db, tenant.id, patient.id, rule,
                            T + timedelta(minutes=first), T + timedelta(minutes=last), at)
        return apply_changes(db, tenant.id, patient.id, rule['id'], changes, at,
                             audit=lambda db, row, action, before, after, now: events.append((row.id, action)))

    def rows():
        return db.scalars(select(Alert).where(Alert.patient_id == patient.id)
                          .order_by(Alert.episode_start, Alert.id)).all()

    return db, add, evaluate, rows, events


def test_targeted_extension_and_repeat(episode_case):
    db, add, evaluate, rows, events = episode_case
    add((0, 90), (5, 90), (10, 90))
    assert evaluate(0, 10, 11) == 1
    original = rows()[0].id
    add((-5, 90))
    assert evaluate(-5, -5, 12) == 1
    assert rows()[0].id == original
    assert rows()[0].episode_start == T - timedelta(minutes=5)
    assert evaluate(-5, -5, 12) == 0
    assert events == [(original, 'create'), (original, 'update')]


def test_targeted_split(episode_case):
    db, add, evaluate, rows, events = episode_case
    add(*[(m, 90) for m in range(0, 31, 5)])
    assert evaluate(0, 30, 31) == 1
    original = rows()[0].id
    add((12, 96))
    assert evaluate(12, 12, 32) == 2
    first, second = rows()
    assert first.id == original and first.episode_end == T + timedelta(minutes=12)
    assert second.episode_start == T + timedelta(minutes=15)
    assert second.status == 'open'


def test_targeted_merge(episode_case):
    db, add, evaluate, rows, events = episode_case
    add(*[(m, 90) for m in (0, 5, 10, 30, 35, 40)])
    assert evaluate(0, 40, 41) == 2
    first, second = rows()
    add((20, 90))
    assert evaluate(20, 20, 42) == 2
    assert first.status == 'open'
    assert second.status == 'superseded' and second.superseded_by_id == first.id
    assert first.last_observation_at == T + timedelta(minutes=40)


def test_retracted_key_can_qualify_again(episode_case):
    db, add, evaluate, rows, events = episode_case
    add((0, 90), (5, 90), (10, 90))
    assert evaluate(0, 10, 11) == 1
    old = rows()[0]
    add((7, 96))
    assert evaluate(7, 7, 12) == 1
    assert old.status == 'retracted'
    # Earlier evidence restores a qualifying episode, but with a different start.
    # Exact key reuse is tested separately in test_alert_episode_uniqueness.
    add((-5, 90))
    assert evaluate(-5, -5, 12) == 1
    assert len(rows()) == 2 and old.status == 'retracted'
    assert any(r.status == 'open' for r in rows())


@pytest.mark.parametrize('status', ['acknowledged', 'resolved'])
def test_reviewed_episode_unchanged(episode_case, status):
    db, add, evaluate, rows, events = episode_case
    add((0, 90), (5, 90), (10, 90), (11, 96))
    assert evaluate(0, 11, 12) == 1
    row = rows()[0]
    row.status = status
    row.acknowledged_at = T + timedelta(minutes=12)
    if status == 'resolved':
        row.resolved_at = T + timedelta(minutes=12)
    db.flush()
    assert evaluate(5, 5, 13) == 0
    assert row.status == status and len(events) == 1


def test_unrelated_closed_episode_unchanged(episode_case):
    db, add, evaluate, rows, events = episode_case
    add((0, 90), (5, 90), (10, 90), (11, 96),
        (60, 90), (65, 90), (70, 90), (71, 96))
    assert evaluate(0, 71, 72) == 2
    first, second = rows()
    add((67, 96))
    assert evaluate(67, 67, 73) == 1
    assert first.status == 'open' and second.status == 'retracted'
    assert events[-1] == (second.id, 'retract')
