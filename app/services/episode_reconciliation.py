"""Pure reconciliation plan. Persistence and audit are intentionally separate."""
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID
from app.services.episode_detection import DetectedEpisode


@dataclass(frozen=True)
class ExistingEpisode:
    id: UUID
    start: datetime
    end: datetime | None
    status: str
    severity: str
    resolved_at: datetime | None = None


@dataclass(frozen=True)
class Change:
    action: str
    alert_id: UUID | None
    episode: DetectedEpisode | None = None
    status: str | None = None
    superseded_by: UUID | None = None


def reconcile(existing, detected, now):
    """One rule and complete affected interval only. Earliest matching ID survives.

    A split retains the first matching ID; additional episodes open for review.
    Closed intervals touching only at an endpoint do not overlap.
    """
    old = sorted(existing, key=lambda a: (a.start, str(a.id)))
    new = sorted(detected, key=lambda a: a.start)
    used = set()
    changes = []
    priority = {'open': 0, 'acknowledged': 1, 'resolved': 2}
    severity = {'low': 0, 'medium': 1, 'high': 2}
    for ep in new:
        matches = [a for a in old if a.id not in used and a.status in priority
                   and (a.start == ep.start or (a.start < (ep.end or now) and ep.start < (a.end or now)))]
        if not matches:
            changes.append(Change('create', None, ep, 'open'))
            continue
        canonical = matches[0]
        status = min((a.status for a in matches), key=priority.__getitem__)
        if status == 'resolved':
            # Conservative: reopen if new evidence extends beyond reviewed bounds
            # or severity increases. Unknown review time also requires review.
            reviewed = max((a.resolved_at for a in matches if a.resolved_at is not None), default=None)
            old_end = max((a.end or a.resolved_at or a.start for a in matches))
            if (reviewed is None or ep.start < min(a.start for a in matches)
                or ep.last_at > min(reviewed, old_end)
                or (ep.end is not None and ep.end > old_end)
                or severity[ep.severity] > max(severity[a.severity] for a in matches)):
                status = 'open'
        changes.append(Change('update', canonical.id, ep, status))
        for a in matches:
            used.add(a.id)
            if a.id != canonical.id:
                changes.append(Change('supersede', a.id, superseded_by=canonical.id))
    for a in old:
        if a.id not in used and a.status in priority:
            changes.append(Change('retract', a.id))
    return changes
