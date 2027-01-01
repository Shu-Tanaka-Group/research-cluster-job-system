from unittest.mock import MagicMock, call, patch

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


def _run_main(cycles=1, sleep=lambda: None, **overrides):
    """Run the main loop for the given number of cycles with its dependencies mocked."""
    def stop(_seconds):
        nonlocal cycles
        sleep()
        cycles -= 1
        main._shutdown = cycles == 0

    def passthrough(session, candidates, *args):
        return candidates

    mocks = {
        "_shutdown": False,
        "LIVENESS_PATH": MagicMock(),
        "get_settings": MagicMock(return_value=Settings()),
        "k8s_config": MagicMock(),
        "start_http_server": MagicMock(),
        "signal": MagicMock(),
        "create_session": MagicMock(),
        "reset_stale_dispatching": MagicMock(),
        "fetch_dispatchable_jobs": MagicMock(return_value=[]),
        "apply_gap_filling": passthrough,
        "filter_by_resource_quota": passthrough,
        "filter_by_node_capacity": passthrough,
        "dispatch_one": MagicMock(),
    }
    with (
        patch.multiple(main, **(mocks | overrides)),
        patch.object(main.time, "sleep", stop),
    ):
        main.run()


class TestLivenessTouch:
    def _run_one_cycle(self, jobs, dispatch_error=None):
        """Run one main loop cycle and return the order of dispatches and touches."""
        events = []

        def dispatch(session, namespace, job_id, settings):
            events.append(f"dispatch {job_id}")
            if dispatch_error is not None:
                raise dispatch_error

        liveness = MagicMock()
        liveness.touch.side_effect = lambda: events.append("touch")
        _run_main(
            sleep=lambda: events.append("sleep"),
            LIVENESS_PATH=liveness,
            fetch_dispatchable_jobs=MagicMock(return_value=jobs),
            dispatch_one=dispatch,
        )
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


class TestNodeWaits:
    def test_tracker_is_kept_and_pruned_in_every_cycle(self):
        """A new tracker per cycle would never reach the threshold (dispatcher.md §2.6.7)."""
        waits = MagicMock()
        tracker_class = MagicMock(return_value=waits)
        settings = Settings()
        startup, first, second = (MagicMock() for _ in range(3))
        node_filter = MagicMock(return_value=[])

        _run_main(
            cycles=2,
            NodeWaitTracker=tracker_class,
            get_settings=MagicMock(return_value=settings),
            create_session=MagicMock(side_effect=[startup, first, second]),
            filter_by_node_capacity=node_filter,
        )

        tracker_class.assert_called_once_with()
        assert waits.prune.call_args_list == [call(first), call(second)]
        assert node_filter.call_args_list == [
            call(first, [], settings, waits), call(second, [], settings, waits),
        ]
