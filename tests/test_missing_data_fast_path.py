from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from app.services.alert_rules import DEFAULT_RULES
from app.services.episode_evaluator import plan_rule
from tests.alert_helpers import T

RULE = next(r for r in DEFAULT_RULES if r['type'] == 'missing_data')
MODULE = 'app.services.episode_evaluator'


def at(hour):
    return T + timedelta(hours=hour)


@pytest.mark.parametrize('known,start,end,full,expected', [
    ([1, 2], 0, 3, [1, 2, 3], False),
    ([1, 25], 0, 26, [1, 12, 25, 26], True),
    ([24, 25], 0, 26, [24, 25, 26], True),
    ([1, 2], 0, 26, [1, 2], True),
])
def test_fast_path_matches_original(known, start, end, full, expected):
    db = Mock()
    db.scalars.return_value = []
    args = (db, uuid4(), uuid4(), RULE, at(min(known)), at(max(known)), at(end))
    with patch(MODULE + '.missing_boundaries', return_value=(at(start), at(end), None)), \
         patch(MODULE + '.missing_context', return_value=(at(start), [at(h) for h in full], at(end))) as query:
        fast = plan_rule(*args, monitoring_start=T, affected_times=[at(h) for h in known])
        assert query.called == expected
        original = plan_rule(*args, monitoring_start=T)
    assert fast == original


def test_existing_alert_requires_reconciliation():
    db = Mock()
    old = SimpleNamespace(id=uuid4(), episode_start=T, episode_end=at(30),
                          status='open', severity=RULE['severity'], resolved_at=None)
    db.scalars.return_value = [old]
    with patch(MODULE + '.missing_boundaries', return_value=(T, at(30), at(30))), \
         patch(MODULE + '.missing_context', return_value=(T, [at(15), at(30)], at(30))) as query:
        changes = plan_rule(db, uuid4(), uuid4(), RULE, at(15), at(15), at(31),
                            monitoring_start=T, affected_times=[at(15)])
    assert query.called
    assert [(c.action, c.alert_id) for c in changes] == [('retract', old.id)]
