from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4
from app.services.alert_rules import DEFAULT_RULES
from app.services.episode_evaluator import plan_rule

T = datetime(2026, 11, 28, tzinfo=timezone.utc)

def test_future_interval_rejected():
    import pytest
    with pytest.raises(ValueError):
        plan_rule(Mock(), uuid4(), uuid4(), DEFAULT_RULES[0], T, T + timedelta(minutes=1), T)


def test_existing_episode_expands_query_before_retraction():
    db = Mock()
    old = SimpleNamespace(id=uuid4(), episode_start=T, episode_end=T+timedelta(minutes=20),
                          status='open', severity='high', resolved_at=None)
    db.scalars.return_value = [old]
    affected = T + timedelta(minutes=10)
    now = T + timedelta(minutes=30)
    with patch('app.services.episode_evaluator.measurement_context', return_value=[]) as query:
        changes = plan_rule(db, uuid4(), uuid4(), DEFAULT_RULES[0], affected, affected, now)
    assert query.call_count == 1
    assert query.call_args.args[4:6] == (T, old.episode_end)
    assert [(c.action, c.alert_id) for c in changes] == [('retract', old.id)]


def test_newly_discovered_anchor_expands_context():
    db = Mock()
    old = SimpleNamespace(id=uuid4(), episode_start=T,
                          episode_end=T + timedelta(minutes=20),
                          status='open', severity='high', resolved_at=None)
    affected = T + timedelta(minutes=25)
    now = T + timedelta(minutes=30)
    from app.services.alert_rules import Reading
    from decimal import Decimal
    db.scalars.side_effect = [[], [old], [old]]
    readings = [Reading(old.episode_end, DEFAULT_RULES[0]['metric'], Decimal('0'))]
    with patch('app.services.episode_evaluator.measurement_context', return_value=readings) as query:
        plan_rule(db, uuid4(), uuid4(), DEFAULT_RULES[0], affected, affected, now)
    assert query.call_count == 2
    assert query.call_args.args[4:6] == (T, affected)
