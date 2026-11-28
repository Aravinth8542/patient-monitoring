"""Apply one rule's reconciliation plan in the caller's transaction.

The caller must hold the patient processing lock, serialize clinician transitions,
check consent and supply a trusted audit writer. No commit or privilege escalation.
"""
from uuid import uuid4
from sqlalchemy import select
from app.models.alert import Alert


def apply_changes(db, tenant_id, patient_id, rule_id, changes, now, *, audit):
    """Return number of actual writes; audit each write in the same transaction.

    Valid episode keys remain unique; retracted and superseded keys may be reused.
    """
    written = 0
    with db.begin_nested():
        for change in changes:
            if change.action == 'retain':
                continue
            if change.action not in ('create', 'update', 'retract', 'supersede'):
                raise ValueError('unknown reconciliation action')
            ep = change.episode
            if change.action in ('create', 'update'):
                if ep is None or ep.rule != rule_id or change.status not in ('open', 'acknowledged', 'resolved'):
                    raise ValueError('invalid episode change')
            if change.action == 'create':
                if change.alert_id is not None or change.status != 'open':
                    raise ValueError('invalid create')
                row = Alert(id=uuid4(), tenant_id=tenant_id, patient_id=patient_id,
                            rule=rule_id, created_at=now)
                db.add(row)
                values = {}
            else:
                row = db.scalars(select(Alert).where(
                    Alert.id == change.alert_id, Alert.tenant_id == tenant_id,
                    Alert.patient_id == patient_id, Alert.rule == rule_id
                ).with_for_update()).one()
                values = {}
                if row.status not in ('open', 'acknowledged', 'resolved'):
                    raise ValueError('stale reconciliation plan')
            if change.action in ('create', 'update'):
                values.update(episode_start=ep.start, episode_end=ep.end,
                              qualified_at=ep.qualified_at, last_observation_at=ep.last_at,
                              severity=ep.severity, status=change.status)
                if change.action == 'create':
                    values['is_retrospective'] = ep.end is not None
                if change.status == 'open':
                    values.update(acknowledged_at=None, acknowledged_by=None,
                                  resolved_at=None, resolved_by=None)
                elif change.status == 'acknowledged':
                    values.update(resolved_at=None, resolved_by=None)
            elif change.action == 'retract':
                values.update(status='retracted', retracted_at=now,
                              retraction_reason='late_observation_correction')
            else:
                target = db.scalars(select(Alert).where(
                    Alert.id == change.superseded_by, Alert.tenant_id == tenant_id,
                    Alert.patient_id == patient_id, Alert.rule == rule_id,
                    Alert.status.in_(['open', 'acknowledged', 'resolved'])
                )).one()
                if target.id == row.id:
                    raise ValueError('self supersession')
                values.update(status='superseded', superseded_by_id=target.id)
            before = {k: getattr(row, k) for k in values}
            if change.action != 'create' and before == values:
                continue
            for key, value in values.items():
                setattr(row, key, value)
            db.flush()
            audit(db, row, change.action, before, values, now)
            written += 1
    return written
