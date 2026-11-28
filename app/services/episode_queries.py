"""Bounded, bidirectional observation retrieval for one affected rule interval.

Call within a consistent transaction snapshot. Returned context is not itself
permission to retract alerts outside the evaluated interval.
"""
from datetime import timedelta
from decimal import Decimal
from sqlalchemy import select, tuple_
from app.models.observation import Observation as O
from app.services.alert_rules import Reading, _compare, rules_for


def measurement_context(db, tenant_id, patient_id, rule, first, last, now, *, chunk_size=256):
    """Return complete connected context around affected timestamps.

    Sustained runs stop at normal readings or excessive gaps. Rate rules use
    conservative gap boundaries and include baseline context. Equal timestamps
    are traversed together via the (effective_at, id) cursor.
    """
    rules_for([rule])
    if rule['type'] not in ('sustained_threshold', 'rate_of_change'):
        raise ValueError('measurement rule required')
    if first > last or last > now or chunk_size < 1:
        raise ValueError('invalid affected interval')
    sustained = rule['type'] == 'sustained_threshold'
    gap = timedelta(minutes=int(rule.get('max_gap_minutes', rule['min_duration_minutes']) if sustained else rule['window_minutes']))
    base = select(O.effective_at, O.id, O.value).where(
        O.tenant_id == tenant_id, O.patient_id == patient_id,
        O.type == rule['metric'], O.value.is_not(None), O.effective_at <= now)
    def normal(row):
        return sustained and not _compare(row.value, rule['op'], Decimal(str(rule['value'])))
    middle = list(db.execute(base.where(O.effective_at >= first, O.effective_at <= last)
                             .order_by(O.effective_at, O.id)))
    def walk(backward):
        edge = first if backward else last
        cursor = None
        result = []
        while True:
            query = base.where(O.effective_at < first if backward else O.effective_at > last)
            if cursor is not None:
                key = tuple_(O.effective_at, O.id)
                query = query.where(key < cursor if backward else key > cursor)
            order = (O.effective_at.desc(), O.id.desc()) if backward else (O.effective_at, O.id)
            rows = list(db.execute(query.order_by(*order).limit(chunk_size)))
            for row in rows:
                if abs(row.effective_at - edge) > gap:
                    return result
                result.append(row)
                if normal(row):
                    # Include all readings at the boundary timestamp for stable ties.
                    result.extend(db.execute(base.where(O.effective_at == row.effective_at)))
                    return result
                edge = row.effective_at
            if len(rows) < chunk_size:
                return result
            cursor = (rows[-1].effective_at, rows[-1].id)
    rows = {r.id: r for r in (*walk(True), *middle, *walk(False))}
    return [Reading(r.effective_at, rule['metric'], r.value)
            for r in sorted(rows.values(), key=lambda r: (r.effective_at, r.id))]


def missing_boundaries(db, tenant_id, patient_id, first, last, monitoring_start, now):
    """Return local gap timestamps and the preceding baseline, not all history."""
    if not monitoring_start <= first <= last <= now:
        raise ValueError('invalid affected interval')
    base = select(O.effective_at).where(O.tenant_id == tenant_id,
        O.patient_id == patient_id, O.effective_at >= monitoring_start,
        O.effective_at <= now)
    previous = db.execute(base.where(O.effective_at < first).order_by(O.effective_at.desc()).limit(1)).scalar_one_or_none()
    following = db.execute(base.where(O.effective_at > last).order_by(O.effective_at).limit(1)).scalar_one_or_none()
    return previous or monitoring_start, following or now, following


def missing_context(db, tenant_id, patient_id, first, last, monitoring_start, now):
    start, end, following = missing_boundaries(db, tenant_id, patient_id, first, last, monitoring_start, now)
    base = select(O.effective_at).where(O.tenant_id == tenant_id, O.patient_id == patient_id)
    times = list(db.execute(base.where(O.effective_at >= first, O.effective_at <= last).distinct().order_by(O.effective_at)).scalars())
    if following is not None:
        times.append(following)
    return start, times, end
