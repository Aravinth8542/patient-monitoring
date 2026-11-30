"""Build reconciliation plans without changing alerts or committing transactions.

The caller must hold the patient processing lock and use a consistent snapshot.
Only persisted, due observations should be supplied as affected timestamps.
"""
from datetime import timedelta
from sqlalchemy import select
from app.models.alert import Alert
from app.services.episode_queries import measurement_context, missing_context, missing_boundaries, rate_context
from app.services.episode_detection import detect_measurement, detect_missing
from app.services.episode_reconciliation import ExistingEpisode, reconcile


def plan_rule(db, tenant_id, patient_id, rule, first, last, now, *, monitoring_start=None, affected_times=None):
    """Expand affected context to include complete overlapping existing episodes."""
    if first > last or last > now:
        raise ValueError('invalid affected interval')
    missing = rule['type'] == 'missing_data'
    rate = rule['type'] == 'rate_of_change'
    if rate:
        last = min(now, last + timedelta(minutes=int(rule['window_minutes'])))
    if missing:
        if monitoring_start is None:
            raise ValueError('monitoring start required')
        if last < monitoring_start:
            return []
        first = max(first, monitoring_start)
    base = select(Alert).where(
        Alert.tenant_id == tenant_id, Alert.patient_id == patient_id,
        Alert.rule == rule['id'], Alert.status.in_(['open', 'acknowledged', 'resolved']))
    def overlapping(left, right):
        return list(db.scalars(base.where(
            Alert.episode_start <= right,
            (Alert.episode_end.is_(None) | (Alert.episode_end >= left))).order_by(Alert.id).with_for_update().execution_options(populate_existing=True)))

    def expand(rows, first, last):
        left = min([first] + [a.episode_start for a in rows])
        right = max([last] + [min(a.episode_end or now, now) for a in rows])
        return (max(left, monitoring_start) if missing else left), right

    # Persisted affected readings are a subset of the full context. If even
    # this subset has no qualifying gap, extra readings cannot create one.
    # Existing episodes still require the original reconciliation path.
    if missing and affected_times is not None:
        known = sorted(set(t for t in affected_times if first <= t <= last))
        if known:
            start, end, _ = missing_boundaries(db, tenant_id, patient_id, first, last, monitoring_start, now)
            points = [start, *known, end]
            window = timedelta(hours=int(rule['window_hours']))
            if all(b - a < window for a, b in zip(points, points[1:])) and not overlapping(start, end):
                return []

    # Resolve known anchors before reading observations. Repeat because an
    # expanded interval may intersect another stored episode.
    while True:
        bounds = expand(overlapping(first, last), first, last)
        if bounds == (first, last):
            break
        first, last = bounds

    while True:
        if missing:
            start, times, end = missing_context(db, tenant_id, patient_id, first, last, monitoring_start, now)
            detected = detect_missing(times, rule, start, end)
            left, right = start, end
        elif rate:
            readings, left, right = rate_context(db, tenant_id, patient_id, rule, first, last, now)
            detected = detect_measurement(readings, rule, now, evaluation_start=left)
            right = max([right] + [e.end or now for e in detected])
        else:
            readings = measurement_context(db, tenant_id, patient_id, rule, first, last, now)
            detected = detect_measurement(readings, rule, now)
            left = min([first] + [r.at for r in readings])
            right = max([last] + [r.at for r in readings] + [e.end or now for e in detected])
        # Include endpoint matches conservatively; expand before reconciling so
        # a previously stored episode cannot be retracted on partial evidence.
        rows = overlapping(left, right)
        new_first, new_last = expand(rows, first, last)
        if (new_first, new_last) == (first, last):
            break
        first, last = new_first, new_last
    existing = [ExistingEpisode(a.id, a.episode_start, a.episode_end,
                                a.status, a.severity, a.resolved_at) for a in rows]
    return reconcile(existing, detected, now)
