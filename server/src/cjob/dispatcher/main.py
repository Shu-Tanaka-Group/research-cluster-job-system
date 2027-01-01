import logging
import pathlib
import signal
import time

from kubernetes import config as k8s_config
from prometheus_client import start_http_server

from cjob.config import (
    DISPATCHER_CONFIG_KEYS,
    get_settings,
    warn_missing_config_keys,
)
from cjob.db import create_session
from cjob.models import Job

from .k8s_job import (
    PermanentK8sError,
    QuotaExceededError,
    TemporaryK8sError,
    build_k8s_job,
    create_k8s_job,
)
from .scheduler import (
    NodeWaitTracker,
    apply_gap_filling,
    cas_update_to_dispatching,
    defer_to_queue,
    fetch_dispatchable_jobs,
    filter_by_node_capacity,
    filter_by_resource_quota,
    increment_retry,
    mark_dispatched,
    mark_failed,
    reset_stale_dispatching,
)

logger = logging.getLogger(__name__)

LIVENESS_PATH = pathlib.Path("/tmp/liveness")
_shutdown = False


def _handle_signal(signum, frame):
    global _shutdown
    logger.info("Received signal %d, shutting down", signum)
    _shutdown = True


def dispatch_one(session, ns, jid, settings):
    """Dispatch a single job: CAS -> create K8s Job -> update DB."""
    if not cas_update_to_dispatching(session, ns, jid):
        logger.debug("CAS failed for %s/%d (likely cancelled or deleted)", ns, jid)
        session.commit()
        return
    # Commit CAS so that DISPATCHING survives rollback in error handlers.
    # Without this, rollback reverts CAS and mark_failed/increment_retry
    # (which require status='DISPATCHING') silently update 0 rows,
    # leaving the job stuck in QUEUED on every dispatch cycle.
    session.commit()

    try:
        job = session.get(Job, (ns, jid))
        if job is None:
            logger.debug("%s/%d was cancelled and deleted after CAS", ns, jid)
            return
        k8s_job_name = create_k8s_job(build_k8s_job(job, settings))
        mark_dispatched(session, ns, jid, k8s_job_name)
        session.commit()
    except QuotaExceededError as e:
        session.rollback()
        # Twice the sync interval: the race can occur at any point after the
        # last sync, so a single interval may end before the next one completes
        # (dispatcher.md §2.5).
        defer_to_queue(
            session, ns, jid, settings.RESOURCE_QUOTA_SYNC_INTERVAL_SEC * 2
        )
        session.commit()
        logger.info(
            "ResourceQuota race for %s/%d, deferring to QUEUED: %s",
            ns, jid, e,
        )
    except TemporaryK8sError as e:
        session.rollback()
        # Re-fetch in a clean state to get current retry_count
        current_job = session.get(Job, (ns, jid))
        if current_job is None or current_job.status != "DISPATCHING":
            return

        if current_job.retry_count + 1 >= settings.DISPATCH_MAX_RETRIES:
            mark_failed(session, ns, jid, f"max retries exceeded: {e}")
        else:
            increment_retry(session, ns, jid, settings.DISPATCH_RETRY_INTERVAL_SEC)
        session.commit()
        logger.warning("Temporary K8s error for %s/%d: %s", ns, jid, e)
    except PermanentK8sError as e:
        session.rollback()
        mark_failed(session, ns, jid, str(e))
        session.commit()
        logger.error("Permanent K8s error for %s/%d: %s", ns, jid, e)
    except Exception as e:
        session.rollback()
        mark_failed(session, ns, jid, f"unexpected dispatch error: {e}")
        session.commit()
        logger.exception("Unexpected error dispatching %s/%d", ns, jid)


def run():
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    logger.info("Dispatcher starting")
    warn_missing_config_keys(settings, DISPATCHER_CONFIG_KEYS)
    k8s_config.load_incluster_config()

    start_http_server(settings.DISPATCHER_METRICS_PORT)
    logger.info("Prometheus metrics server started on port %d", settings.DISPATCHER_METRICS_PORT)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    # Startup: reset stale DISPATCHING jobs
    session = create_session()
    try:
        reset_stale_dispatching(session)
    finally:
        session.close()

    logger.info(
        "Dispatcher main loop started (interval=%ds, batch_size=%d)",
        settings.DISPATCH_BUDGET_CHECK_INTERVAL_SEC,
        settings.DISPATCH_BATCH_SIZE,
    )

    node_waits = NodeWaitTracker()
    while not _shutdown:
        session = create_session()
        try:
            node_waits.prune(session)
            candidates = fetch_dispatchable_jobs(session, settings)
            candidates = apply_gap_filling(session, candidates, settings)
            candidates = filter_by_resource_quota(session, candidates)
            candidates = filter_by_node_capacity(
                session, candidates, settings, node_waits
            )
            # Cap to DISPATCH_BATCH_SIZE after filtering. SQL over-fetched
            # DISPATCH_BATCH_SIZE * DISPATCH_FETCH_MULTIPLIER candidates so
            # that later-namespace jobs can still dispatch when DRF-prioritised
            # namespaces have their candidates wiped out by the filters.
            candidates = candidates[:settings.DISPATCH_BATCH_SIZE]
            if candidates:
                logger.info("Found %d dispatchable jobs", len(candidates))
            # Do not touch the ORM objects in the loop: each commit expires them,
            # and reloading one whose row was deleted aborts the whole cycle
            # (dispatcher.md §2.3).
            keys = [(job.namespace, job.job_id) for job in candidates]
            for namespace, job_id in keys:
                if _shutdown:
                    break
                dispatch_one(session, namespace, job_id, settings)
                # Touch per job so that the probe threshold does not depend on
                # DISPATCH_BATCH_SIZE (dispatcher.md §2.1).
                LIVENESS_PATH.touch()
        except Exception:
            logger.exception("Error in dispatch cycle")
            session.rollback()
        finally:
            session.close()

        LIVENESS_PATH.touch()
        time.sleep(settings.DISPATCH_BUDGET_CHECK_INTERVAL_SEC)

    logger.info("Dispatcher stopped")


if __name__ == "__main__":
    run()
