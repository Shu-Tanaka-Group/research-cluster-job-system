from unittest.mock import MagicMock, patch

import pytest

from cjob.config import Settings
from cjob.dispatcher import main
from cjob.dispatcher.k8s_job import QuotaExceededError, TemporaryK8sError
from cjob.models import Job

NS = "alice"
JOB_ID = 1


@pytest.fixture()
def helpers():
    """Replace the DB/K8s helpers that dispatch_one calls."""
    names = (
        "build_k8s_job",
        "create_k8s_job",
        "cas_update_to_dispatching",
        "defer_to_queue",
        "increment_retry",
        "mark_dispatched",
        "mark_failed",
    )
    with patch.multiple(main, **{name: MagicMock() for name in names}):
        yield main


class TestDispatchOneRetryInterval:
    SETTINGS = Settings(
        RESOURCE_QUOTA_SYNC_INTERVAL_SEC=15,
        DISPATCH_RETRY_INTERVAL_SEC=40,
        DISPATCH_MAX_RETRIES=5,
    )

    def _dispatch(self, error):
        main.create_k8s_job.side_effect = error
        job = Job(namespace=NS, job_id=JOB_ID, status="DISPATCHING", retry_count=0)
        session = MagicMock()
        session.get.return_value = job
        main.dispatch_one(session, NS, JOB_ID, self.SETTINGS)
        return session

    def test_quota_race_defers_for_twice_the_sync_interval(self, helpers):
        session = self._dispatch(QuotaExceededError("exceeded quota"))

        helpers.defer_to_queue.assert_called_once_with(session, NS, JOB_ID, 30)
        helpers.increment_retry.assert_not_called()
        helpers.mark_failed.assert_not_called()

    def test_temporary_error_uses_the_retry_interval_as_is(self, helpers):
        session = self._dispatch(TemporaryK8sError("503"))

        helpers.increment_retry.assert_called_once_with(session, NS, JOB_ID, 40)
        helpers.defer_to_queue.assert_not_called()


class TestLivenessTouch:
    def _run_one_cycle(self, jobs, dispatch_error=None):
        """Run one main loop cycle and return the order of dispatches and touches."""
        events = []

        def dispatch(session, namespace, job_id, settings):
            events.append(f"dispatch {job_id}")
            if dispatch_error is not None:
                raise dispatch_error

        def stop(_seconds):
            events.append("sleep")
            main._shutdown = True

        def passthrough(session, candidates, *args):
            return candidates

        liveness = MagicMock()
        liveness.touch.side_effect = lambda: events.append("touch")
        with (
            patch.multiple(
                main,
                _shutdown=False,
                LIVENESS_PATH=liveness,
                get_settings=MagicMock(return_value=Settings()),
                k8s_config=MagicMock(),
                start_http_server=MagicMock(),
                signal=MagicMock(),
                create_session=MagicMock(),
                reset_stale_dispatching=MagicMock(),
                fetch_dispatchable_jobs=MagicMock(return_value=jobs),
                apply_gap_filling=passthrough,
                filter_by_resource_quota=passthrough,
                filter_by_node_capacity=passthrough,
                dispatch_one=dispatch,
            ),
            patch.object(main.time, "sleep", stop),
        ):
            main.run()
        return events

    def test_touches_after_each_job_and_at_cycle_end(self):
        jobs = [Job(namespace=NS, job_id=i) for i in (1, 2)]
        assert self._run_one_cycle(jobs) == [
            "dispatch 1", "touch", "dispatch 2", "touch", "touch", "sleep",
        ]

    def test_touches_at_cycle_end_without_jobs(self):
        assert self._run_one_cycle([]) == ["touch", "sleep"]

    def test_touches_at_cycle_end_when_dispatch_raises(self):
        jobs = [Job(namespace=NS, job_id=i) for i in (1, 2)]
        events = self._run_one_cycle(jobs, RuntimeError("db down"))
        assert events == ["dispatch 1", "touch", "sleep"]
