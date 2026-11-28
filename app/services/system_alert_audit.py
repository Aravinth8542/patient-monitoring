"""Audit callback for apply_changes; uses the caller's transaction."""
import json
from sqlalchemy import text


def record_system_alert_audit(db, row, action, before, after, now):
    db.execute(text('SELECT public.app_record_system_alert_audit(:alert, :action, :now, CAST(:changes AS jsonb))'),
               {'alert': row.id, 'action': action, 'now': now,
                'changes': json.dumps({'before': before, 'after': after}, default=str)})
