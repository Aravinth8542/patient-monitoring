"""Process one queued job; caller owns commit/rollback. Called by the scheduler."""
from datetime import timedelta
from sqlalchemy import select, text
from app.models.pending_alert_evaluation import PendingAlertEvaluation
from app.models.observation import Observation
from app.models.patient import Patient
from app.models.tenant import Tenant
from app.services.patient_lock import lock_patient
from app.services.alert_rules import rules_for
from app.services.episode_evaluator import plan_rule
from app.services.episode_persistence import apply_changes
from app.services.system_alert_audit import record_system_alert_audit


def process_job(db, job_id, tenant_id, patient_id, now):
    lock_patient(db, tenant_id, patient_id)
    if not db.execute(text('SELECT public.app_authorize_alert_job(:job)'), {'job': job_id}).scalar_one():
        return False
    job = db.scalars(select(PendingAlertEvaluation).where(
        PendingAlertEvaluation.id == job_id,
        PendingAlertEvaluation.tenant_id == tenant_id,
        PendingAlertEvaluation.patient_id == patient_id).with_for_update()).one_or_none()
    if job is None:
        return False
    rows = db.execute(select(Observation.id, Observation.type, Observation.effective_at, Observation.received_at).where(
        Observation.tenant_id == tenant_id, Observation.patient_id == patient_id,
        Observation.id.in_(job.observation_ids))).all()
    if {r.id for r in rows} != set(job.observation_ids):
        raise ValueError('queued observations missing')
    due = [r for r in rows if r.effective_at <= now and r.received_at <= now]
    if not due:
        return False
    patient = db.get(Patient, patient_id)
    config = db.execute(select(Tenant.alert_rules).where(Tenant.id == tenant_id)).scalar_one()
    for rule in rules_for(config):
        affected = [r for r in due if rule['type'] == 'missing_data' or r.type == rule['metric']]
        times = [r.effective_at for r in affected]
        if times:
            changes = plan_rule(db, tenant_id, patient_id, rule, min(times), max(times), now,
                                monitoring_start=patient.monitoring_started_at, affected_times=times)
            # Missing-data episodes qualify through silence, not delayed measurements.
            evidence = [(r.effective_at, r.received_at) for r in affected] if rule['type'] != 'missing_data' else []
            baseline_window = timedelta(minutes=int(rule['window_minutes'])) if rule['type'] == 'rate_of_change' else timedelta(0)
            apply_changes(db, tenant_id, patient_id, rule['id'], changes, now,
                          audit=record_system_alert_audit, affected_readings=evidence,
                          baseline_window=baseline_window)
    remaining = [r.id for r in rows if r.effective_at > now or r.received_at > now]
    if remaining:
        job.observation_ids = remaining
    else:
        db.delete(job)
    db.flush()
    return True


def process_due_jobs(now, limit=100, workers=1):
    """Each job has its own transaction; a failed job cannot block this batch."""
    import logging
    from collections import defaultdict
    from concurrent.futures import ThreadPoolExecutor
    if not 1 <= workers <= 8:
        raise ValueError("workers must be between 1 and 8")
    from app.database import open_alert_session
    logger = logging.getLogger(__name__)
    with open_alert_session() as db:
        jobs = db.execute(text('SELECT * FROM public.app_due_alert_jobs(:now, :limit)'),
                          {'now': now, 'limit': limit}).all()
    def process_group(group):
        completed = 0
        for job in group:
            try:
                with open_alert_session() as db:
                    processed = process_job(db, job.id, job.tenant_id, job.patient_id, now)
                    db.commit()
                    completed += int(processed)
            except Exception as exc:
                logger.error('Pending alert evaluation failed: job=%s error_type=%s', job.id, type(exc).__name__)
        return completed

    if workers == 1 or not jobs:
        return process_group(jobs)

    groups = defaultdict(list)
    for job in jobs:
        groups[(job.tenant_id, job.patient_id)].append(job)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return sum(pool.map(process_group, groups.values()))
