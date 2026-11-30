"""Bounded rate context must agree with full-history detection."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4
import random

import pytest

from app.services.alert_rules import DEFAULT_RULES, Reading
from app.services.episode_detection import detect_measurement
from app.services.episode_queries import rate_context

T = datetime(2026, 11, 20, 10, tzinfo=timezone.utc)
RULE = DEFAULT_RULES[1]


def at(minute):
    return T + timedelta(minutes=minute)


class History:
    """In-memory query double; records the actual SQL range predicates."""
    def __init__(self, points):
        self.rows = sorted([SimpleNamespace(effective_at=at(m), id=i, value=Decimal(v))
                            for i, (m, v) in enumerate(points)], key=lambda r: (r.effective_at, r.id))
        self.returned = 0

    def execute(self, query):
        now, left, right = [c.right.value for c in query._where_criteria[-3:]]
        rows = [r for r in self.rows if left <= r.effective_at <= min(now, right)]
        self.returned += len(rows)
        return rows

    def readings(self):
        return [Reading(r.effective_at, 'heart_rate', r.value) for r in self.rows]


def local(history, first, last, now, rule=RULE):
    readings, left, right = rate_context(history, uuid4(), uuid4(), rule, at(first),
        min(at(now), at(last) + timedelta(minutes=rule['window_minutes'])), at(now))
    return detect_measurement(readings, rule, at(now), evaluation_start=left), left, right


def test_long_uninterrupted_normal_history_is_bounded():
    history = History([(m, 80) for m in range(0, 30 * 1440, 5)])
    episodes, _, _ = local(history, 20000, 20000, 43199)
    assert not episodes
    assert history.returned < 50


@pytest.mark.parametrize('op', ['>=', '<='])
def test_local_matches_full_history_with_ties_and_gaps(op):
    rng = random.Random(42)
    rule = dict(RULE, op=op)
    for _ in range(100):
        points = [(rng.randrange(300), rng.choice([60, 80, 100, 120])) for _ in range(100)]
        history = History(points)
        first = rng.randrange(300)
        episodes, left, right = local(history, first, first, 320, rule)
        full = detect_measurement(history.readings(), rule, at(320))
        assert episodes == [e for e in full if left <= e.start <= right]
        assert not any(e.start < left and (e.end or at(320)) > left for e in full)


def test_baseline_only_episode_not_reconciled():
    history = History([(0, 60), (5, 100), (10, 60), (15, 60), (20, 100), (25, 60)])
    episodes, _, _ = local(history, 20, 20, 40)
    assert [e.start for e in episodes] == [at(20)]


def test_rate_merge_and_split_persisted(db_session):
    from sqlalchemy import select
    from app.models.alert import Alert
    from app.services.episode_evaluator import plan_rule
    from app.services.episode_persistence import apply_changes
    from app.services.patient_lock import lock_patient
    from tests.alert_helpers import setup_patient, add_reading

    db = db_session
    tenant, patient, device = setup_patient(db)
    lock_patient(db, tenant.id, patient.id)

    def add(*points):
        for minute, value in points:
            add_reading(db, tenant, patient, device, minute, 'heart_rate', value)
        db.flush()

    def evaluate(first, last):
        changes = plan_rule(db, tenant.id, patient.id, RULE, at(first), at(last), at(40))
        apply_changes(db, tenant.id, patient.id, RULE['id'], changes, at(40), audit=lambda *args: None)
        return db.scalars(select(Alert).where(Alert.patient_id == patient.id,
            Alert.status == 'open').order_by(Alert.episode_start)).all()

    add((0, 60), (5, 100), (10, 80), (15, 100), (20, 60))
    first, second = evaluate(0, 20)
    canonical = first.id
    add((-1, 40))
    merged, = evaluate(-1, -1)
    assert merged.id == canonical and second.status == 'superseded'
    add((7, 60))
    first, new = evaluate(7, 7)
    assert first.id == canonical and new.id != second.id
    assert first.episode_end == at(7) and new.episode_start == at(10)
