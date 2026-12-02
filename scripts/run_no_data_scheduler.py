
"""Run the no-data alert evaluator periodically in Docker."""
import logging
import os
import time

from scripts.run_container_api import docker_database_url


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)


def main():
    os.environ["DATABASE_URL"] = docker_database_url("DATABASE_URL")
    if os.environ.get("ALERT_DATABASE_URL"):
        os.environ["ALERT_DATABASE_URL"] = docker_database_url("ALERT_DATABASE_URL")

    interval = int(os.getenv("NO_DATA_INTERVAL_SECONDS", "300"))
    if interval < 60:
        raise ValueError("NO_DATA_INTERVAL_SECONDS must be at least 60")

    workers = int(os.getenv("ALERT_WORKERS", "1"))
    if not 1 <= workers <= 8:
        raise ValueError("ALERT_WORKERS must be between 1 and 8")
    # Set before importing app.config/database; scheduler needs its own pool.
    os.environ["ALERT_POOL_SIZE"] = str(workers)

    from app.jobs.no_data import main as evaluate
    from app.clock import utc_now
    from app.services.pending_alert_processor import process_due_jobs

    logger.info("Alert processor workers: %s", workers)

    next_no_data = 0.0
    while True:
        completed = 0
        try:
            completed = process_due_jobs(utc_now(), workers=workers)
        except Exception as exc:
            logger.error("Pending alert evaluation scan failed: error_type=%s", type(exc).__name__)

        if time.monotonic() >= next_no_data:
            try:
                evaluate()
            except Exception as exc:
                logger.error("No-data alert evaluation failed: error_type=%s", type(exc).__name__)
            next_no_data = time.monotonic() + interval

        if completed == 0:
            time.sleep(1)


if __name__ == "__main__":
    main()
