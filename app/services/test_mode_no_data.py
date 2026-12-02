"""Advance missing-data detection on an authorized alert read during HTTP test replay."""
from datetime import datetime
from uuid import UUID

from app.config import settings
from app.database import SessionLocal
from app.services.no_data_alerts import evaluate_no_data_alerts


def evaluate_replay_no_data(now: datetime, has_test_header: bool,
                            tenant_id: UUID, patient_id: UUID) -> None:
    """Use the evaluator's HTTP clock only for explicit TEST_MODE replay requests.

    The normal scheduler is independent and unchanged. This evaluation needs the
    owner database session because it must not reuse a clinician RLS-scoped session;
    it must not reuse a clinician's RLS-scoped session.
    """
    if not settings.test_mode or not has_test_header:
        return
    with SessionLocal() as db:
        evaluate_no_data_alerts(db, now, tenant_id=tenant_id, patient_id=patient_id)
        db.commit()


def process_replay_measurements(now: datetime, has_test_header: bool,
                                tenant_id: UUID, patient_id: UUID) -> None:
    """Discover only this authorized patient's jobs; execute as the processor role."""
    if not settings.test_mode or not has_test_header:
        return
    from sqlalchemy import select
    from app.database import open_alert_session
    from app.models.pending_alert_evaluation import PendingAlertEvaluation as Job
    from app.services.pending_alert_processor import process_job

    # The existing replay owner connection is used for scoped discovery only.
    # Each job is authorized again under the restricted processor role.
    with SessionLocal() as db:
        ids = list(db.scalars(select(Job.id).where(
            Job.tenant_id == tenant_id, Job.patient_id == patient_id,
            Job.evaluation_now <= now).order_by(Job.created_at, Job.id)))
    for job_id in ids:
        with open_alert_session() as db:
            process_job(db, job_id, tenant_id, patient_id, now)
            db.commit()
