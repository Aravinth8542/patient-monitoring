from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4
from app.services.alert_rules import Reading, DEFAULT_RULES
from app.services.episode_detection import detect_measurement, detect_missing
from app.services.episode_reconciliation import ExistingEpisode, reconcile

T = datetime(2026, 11, 28, tzinfo=timezone.utc)
def at(m): return T + timedelta(minutes=m)
def low(m, value=90): return Reading(at(m), 'spo2', Decimal(value))

def test_sustained_boundaries_and_gap():
    ep, = detect_measurement([low(0), low(5), low(10), low(15,98)], DEFAULT_RULES[0], at(20))
    assert (ep.start, ep.qualified_at, ep.end) == (at(0), at(10), at(15))
    ep, = detect_measurement([low(0), low(5), low(10)], DEFAULT_RULES[0], at(21))
    assert ep.end == at(20)

def test_rate_equal_time_not_baseline():
    rows = [Reading(at(0),'heart_rate',Decimal(60)), Reading(at(0),'heart_rate',Decimal(100))]
    assert not detect_measurement(rows, DEFAULT_RULES[1], at(1))
    rows.append(Reading(at(5),'heart_rate',Decimal(100)))
    ep, = detect_measurement(rows, DEFAULT_RULES[1], at(5))
    assert ep.qualified_at == at(5)

def test_missing_historical_and_current():
    episodes = detect_missing([at(1500)], DEFAULT_RULES[2], T, at(3000))
    assert len(episodes) == 2 and episodes[0].end == at(1500) and episodes[1].end is None

def test_merge_preserves_open():
    a,b = uuid4(),uuid4()
    old = [ExistingEpisode(a,at(0),at(20),'resolved','high',at(20)), ExistingEpisode(b,at(30),at(50),'open','high')]
    ep, = detect_measurement([low(m) for m in range(0,51,5)], DEFAULT_RULES[0], at(50))
    changes = reconcile(old,[ep],at(50))
    assert changes[0].alert_id == a and changes[0].status == 'open'
    assert changes[1].superseded_by == a

def test_split_creates_new_alert():
    a = uuid4()
    old = [ExistingEpisode(a,at(0),at(40),'resolved','high',at(40))]
    episodes = detect_measurement([low(m) for m in (0,5,10,20,25,30)] + [low(15,98)], DEFAULT_RULES[0], at(40))
    changes = reconcile(old,episodes,at(40))
    assert [c.action for c in changes] == ['update','create']
    assert changes[1].status == 'open'
