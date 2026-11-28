from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4
from app.services.pending_alert_processor import process_due_jobs


def test_dispatch_commits_success_and_retries_failure():
    jobs = [SimpleNamespace(id=uuid4(), tenant_id=uuid4(), patient_id=uuid4()) for _ in range(2)]
    scan, failed, successful = [MagicMock() for _ in range(3)]
    for session in (scan, failed, successful):
        session.__enter__.return_value = session
    scan.execute.return_value.all.return_value = jobs
    with patch('app.database.open_alert_session', side_effect=[scan, failed, successful]), \
         patch('app.services.pending_alert_processor.process_job', side_effect=[ValueError('retry'), True]):
        assert process_due_jobs(datetime.now(timezone.utc)) == 1
    failed.commit.assert_not_called()
    failed.__exit__.assert_called_once()
    successful.commit.assert_called_once()
