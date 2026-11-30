"""Pure episode detection for the replacement processor. Inputs must include boundary context."""
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from app.services.alert_rules import Reading, rules_for, _compare


@dataclass(frozen=True)
class DetectedEpisode:
    rule: str
    severity: str
    start: datetime
    qualified_at: datetime
    end: datetime | None
    last_at: datetime


def rate_conditions(rows, rule):
    """Yield each reading and its rate condition using strictly earlier baselines."""
    window = timedelta(minutes=int(rule['window_minutes']))
    rising = rule['op'] == '>='
    delta = Decimal(str(rule['delta'])) * (1 if rising else -1)
    candidates = deque()
    i = 0
    for j, current in enumerate(rows):
        while i < j and rows[i].at < current.at:
            prior = rows[i]
            while candidates and (prior.value < candidates[-1].value if rising else prior.value > candidates[-1].value):
                candidates.pop()
            candidates.append(prior)
            i += 1
        while candidates and current.at - candidates[0].at > window:
            candidates.popleft()
        baseline = candidates[0] if candidates else None
        yield current, baseline is not None and _compare(current.value - baseline.value, rule['op'], delta)


def detect_measurement(readings: list[Reading], rule: dict, now: datetime, *, evaluation_start=None):
    """Stable input order breaks equal-time ties; callers order by effective_at, id."""
    rules_for([rule])
    rows = sorted((r for r in readings if r.kind == rule['metric'] and r.at <= now), key=lambda r: r.at)
    result = []
    start = qualified = last = None
    count = 0
    def close(end):
        nonlocal start, qualified, last, count
        if qualified is not None:
            result.append(DetectedEpisode(rule['id'], rule['severity'], start, qualified, end, last))
        start = qualified = last = None
        count = 0
    if rule['type'] == 'sustained_threshold':
        gap = timedelta(minutes=int(rule.get('max_gap_minutes', rule['min_duration_minutes'])))
        duration = timedelta(minutes=int(rule['min_duration_minutes']))
        threshold = Decimal(str(rule['value']))
        for r in rows:
            if last is not None and r.at - last > gap:
                close(last + gap)
            if not _compare(r.value, rule['op'], threshold):
                close(r.at)
                continue
            if start is None:
                start = r.at
            last = r.at
            count += 1
            if qualified is None and count >= int(rule['min_readings']) and last - start >= duration:
                qualified = last
        close(last + gap if last is not None and now - last > gap else None)
    elif rule['type'] == 'rate_of_change':
        window = timedelta(minutes=int(rule['window_minutes']))
        for current, qualifies in rate_conditions(rows, rule):
            if evaluation_start is not None and current.at < evaluation_start:
                continue
            if last is not None and current.at - last > window:
                close(last + window)
            if not qualifies:
                close(current.at)
                continue
            if start is None:
                # Trigger time identifies the episode; baseline is supporting evidence.
                start = qualified = current.at
            last = current.at
        close(last + window if last is not None and now - last > window else None)
    else:
        raise ValueError('not a measurement rule')
    return result


def detect_missing(times, rule, monitoring_start, now):
    """Include historical gaps as well as the current gap; exact threshold qualifies."""
    rules_for([rule])
    if rule['type'] != 'missing_data':
        raise ValueError('not a missing-data rule')
    window = timedelta(hours=int(rule['window_hours']))
    baseline = monitoring_start
    result = []
    for at in sorted(set(t for t in times if monitoring_start <= t <= now)):
        if at - baseline >= window:
            result.append(DetectedEpisode(rule['id'], rule['severity'], baseline, baseline + window, at, baseline))
        baseline = at
    if now - baseline >= window:
        result.append(DetectedEpisode(rule['id'], rule['severity'], baseline, baseline + window, None, baseline))
    return result
