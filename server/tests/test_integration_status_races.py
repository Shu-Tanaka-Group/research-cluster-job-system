"""Integration tests for concurrent job status changes on real PostgreSQL.

The Watcher and the Submit API must not overwrite a status that another
connection committed after they read the job (watcher.md §3, api.md §5 and §11),
submissions must not slip into a reset (api.md §14), and the Dispatcher must skip
jobs deleted during its cycle (dispatcher.md §2.3). Row locks behave differently
on SQLite, so these tests need PostgreSQL.
"""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.orm import Session, sessionmaker

from cjob.api.app import create_app
from cjob.api.auth import get_namespace
from cjob.api.schemas import JobSubmitRequest, ResourceSpec, SweepSubmitRequest
from cjob.api.services import (
    cancel_single,
    delete_jobs,
    hold_bulk,
    hold_single,
    release_single,
    reset,
    set_bulk,
    set_single,
    submit_job,
    submit_sweep,
)
from cjob.dispatcher import main as dispatcher_main
from cjob.metrics import JOBS_COMPLETED_TOTAL, JOBS_UNSCHEDULABLE_REQUEUED_TOTAL
from cjob.models import Base, Job, JobEvent, NamespaceDailyUsage, NodeResource
from cjob.watcher.reconciler import (
    ImagePullFailure,
    JobPods,
    LightJobCondition,
    LightK8sJob,
    NamespacePodNodeResolver,
    reconcile_cycle,
)

pytestmark = pytest.mark.integration

NS = "alice"
LONG_AGO = datetime.now(timezone.utc) - timedelta(days=2)
COMPLETE = (LightJobCondition(type="Complete", status="True", reason=None),)


# ── fixtures and helpers ──


@pytest.fixture()
def engine(pg_engine):
    """The tests commit from several connections, so rows are deleted afterwards."""
    yield pg_engine
    with pg_engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())


@pytest.fixture()
def session(engine):
    with Session(engine) as s:
        yield s


@pytest.fixture(autouse=True)
def delete_k8s_job():
    with patch(
        "cjob.watcher.reconciler._delete_k8s_job", return_value=True
    ) as mock_delete:
        yield mock_delete


@pytest.fixture(autouse=True)
def pods():
    """Pod information returned for every K8s Job."""
    with patch.object(
        NamespacePodNodeResolver, "get", return_value=JobPods(node_names=["node-1"])
    ) as mock_get:
        yield mock_get


def _insert_job(engine, job_id=1, status="DISPATCHED", **kwargs):
    defaults = dict(
        namespace=NS,
        job_id=job_id,
        user="alice",
        image="test:1.0",
        command="python main.py",
        cwd="/home/jovyan",
        env_json={},
        cpu="1",
        memory="1Gi",
        gpu=0,
        time_limit_seconds=3600,
        status=status,
        k8s_job_name=f"cjob-{job_id}",
        dispatched_at=datetime.now(timezone.utc),
        cpu_millicores=1000,
        memory_mib=1024,
    )
    with Session(engine) as s:
        s.add(Job(**(defaults | kwargs)))
        s.commit()


def _k8s_job(job_id=1, **kwargs):
    defaults = dict(
        namespace=NS,
        job_id=job_id,
        name=f"cjob-{job_id}",
        uid=f"uid-{job_id}",
        conditions=(),
        active=None,
        ready=None,
        succeeded=None,
        failed=None,
        completed_indexes=None,
        failed_indexes=None,
    )
    return LightK8sJob(**(defaults | kwargs))


def _set_status(engine, status, job_id=1):
    """Change the status from another connection, failing if the row is locked."""
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL lock_timeout = '2s'"))
        conn.execute(
            text("UPDATE jobs SET status = :status WHERE job_id = :job_id"),
            {"status": status, "job_id": job_id},
        )


def _delete(engine, job_id=1):
    with engine.begin() as conn:
        conn.execute(
            text("DELETE FROM jobs WHERE job_id = :job_id"), {"job_id": job_id}
        )


@pytest.fixture()
def race(engine):
    """Schedule a concurrent change between reading a job and updating it.

    The change runs just before the first statement that starts with ``before``.
    """
    pending = []

    def schedule(change, before="UPDATE jobs"):
        pending.append((change, before))

    def hook(conn, cursor, statement, *_):
        if pending and statement.startswith(pending[-1][1]):
            pending.pop()[0]()

    event.listen(engine, "before_cursor_execute", hook)
    yield schedule
    event.remove(engine, "before_cursor_execute", hook)
    assert not pending, "the concurrent change did not run"


def _wait_for_blocked_connection(engine):
    """Wait until a connection waits for a lock. Return False on timeout."""
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        for _ in range(200):
            if conn.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock'"
                )
            ):
                return True
            time.sleep(0.05)
    return False


def _job(engine, job_id=1):
    with Session(engine) as s:
        return s.get(Job, (NS, job_id))


def _count(engine, model):
    with Session(engine) as s:
        return s.query(model).count()


def _counters():
    return (
        JOBS_UNSCHEDULABLE_REQUEUED_TOTAL._value.get(),
        *(
            JOBS_COMPLETED_TOTAL.labels(status=status)._value.get()
            for status in ("succeeded", "failed", "cancelled")
        ),
    )


# ── Watcher ──


# One task has run, but the K8s Job does not count it yet.
IMAGE_PULL_FAILURE = JobPods(
    node_names=["node-1"],
    has_possibly_run_pod=True,
    image_pull_failures=[
        ImagePullFailure(reason="InvalidImageName", image="bad:", scheduled_at=None)
    ],
)

# name -> (job columns, K8s Jobs, Pods). Without a concurrent change, each case
# updates the job in the step it is named after.
WATCHER_CASES = {
    "step4_running": (
        {}, [_k8s_job(active=1, ready=1)], None,
    ),
    # Also stalled: Step 10 must not pick the job up in the same cycle.
    "step4_running_sweep_finished_task": (
        dict(dispatched_at=LONG_AGO, completions=2, parallelism=1),
        [_k8s_job(active=1, succeeded=1, completed_indexes="0")], None,
    ),
    "step4_succeeded": (
        {}, [_k8s_job(conditions=COMPLETE)], None,
    ),
    "step4_sweep_progress": (
        dict(status="RUNNING", started_at=datetime.now(timezone.utc),
             completions=4, parallelism=1, succeeded_count=0, failed_count=0),
        [_k8s_job(active=1, ready=1, succeeded=1, completed_indexes="0")], None,
    ),
    "step4_missing_node_name": (
        dict(status="SUCCEEDED"), [_k8s_job(conditions=COMPLETE)], None,
    ),
    "step8_disappeared": (
        dict(status="RUNNING", started_at=datetime.now(timezone.utc)), [], None,
    ),
    "step9_time_limit": (
        dict(status="RUNNING", started_at=LONG_AGO, node_name="node-1"),
        [_k8s_job(active=1, ready=1)], None,
    ),
    "step10_stalled": (
        dict(dispatched_at=LONG_AGO), [_k8s_job()], None,
    ),
    # Also stalled: Step 10 must not pick the job up after Step 11 gave up on it.
    "step11_image_pull": (
        dict(dispatched_at=LONG_AGO, completions=2, parallelism=2,
             succeeded_count=0, failed_count=0, completed_indexes="",
             failed_indexes=""),
        [_k8s_job(active=1)], IMAGE_PULL_FAILURE,
    ),
}


@pytest.fixture(params=WATCHER_CASES)
def watcher_case(request, engine, pods):
    columns, k8s_jobs, job_pods = WATCHER_CASES[request.param]
    _insert_job(engine, **columns)
    if job_pods is not None:
        pods.return_value = job_pods
    return k8s_jobs


def _columns(job):
    return {c.key: getattr(job, c.key) for c in Job.__table__.columns}


class TestWatcherDoesNotOverwrite:
    def test_updates_without_concurrent_change(self, engine, session, watcher_case):
        before = _columns(_job(engine))
        reconcile_cycle(session, watcher_case)
        # No commit here: every update must already be committed.
        assert _columns(_job(engine)) != before

    @pytest.mark.parametrize("status", ["CANCELLED", "DELETING"])
    def test_keeps_concurrent_status(self, engine, session, race, watcher_case, status):
        before = _columns(_job(engine))
        counters = _counters()
        race(lambda: _set_status(engine, status))

        reconcile_cycle(session, watcher_case)
        session.commit()

        assert _columns(_job(engine)) == before | {"status": status}
        assert _count(engine, JobEvent) == 0
        assert _count(engine, NamespaceDailyUsage) == 0
        assert _counters() == counters

    def test_survives_concurrent_row_deletion(
        self, engine, session, race, watcher_case
    ):
        _insert_job(engine, 2)
        race(lambda: _delete(engine))

        # The second job shows that the cycle goes on.
        reconcile_cycle(session, [*watcher_case, _k8s_job(2, active=1, ready=1)])

        assert _job(engine, 1) is None
        assert _job(engine, 2).status == "RUNNING"

    def test_cancelled_job_is_deleted_in_next_cycle(
        self, engine, session, race, delete_k8s_job
    ):
        _insert_job(engine)
        k8s_jobs = [_k8s_job(active=1, ready=1)]
        race(lambda: _set_status(engine, "CANCELLED"))

        reconcile_cycle(session, k8s_jobs)
        delete_k8s_job.assert_not_called()

        with Session(engine) as next_session:
            reconcile_cycle(next_session, k8s_jobs)
        delete_k8s_job.assert_called_once_with(NS, "cjob-1")
        assert _job(engine).status == "CANCELLED"

    def test_job_reset_while_its_usage_is_recorded(
        self, engine, session, race, delete_k8s_job
    ):
        """The K8s Job is kept so that the next cycle can still charge the job."""
        _insert_job(engine, status="CANCELLED")
        k8s_jobs = [_k8s_job(active=1, ready=1)]
        race(lambda: _set_status(engine, "DELETING"))

        reconcile_cycle(session, k8s_jobs)
        delete_k8s_job.assert_not_called()
        assert _count(engine, NamespaceDailyUsage) == 0

        with Session(engine) as next_session:
            reconcile_cycle(next_session, k8s_jobs)
        delete_k8s_job.assert_called_once_with(NS, "cjob-1")
        assert _count(engine, NamespaceDailyUsage) == 1

    def test_usage_of_cancelled_job_is_committed_before_deletion(
        self, engine, session, delete_k8s_job
    ):
        _insert_job(engine, status="CANCELLED")

        def check_usage(*_):
            assert _count(engine, NamespaceDailyUsage) == 1
            _set_status(engine, "DELETING")  # fails if the row is locked
            return True

        delete_k8s_job.side_effect = check_usage
        reconcile_cycle(session, [_k8s_job(active=1, ready=1)])

        delete_k8s_job.assert_called_once()


class TestWatcherRowLocks:
    """Jobs must stay cancellable while the Watcher waits for the K8s API."""

    def test_updated_job_is_not_locked_during_later_api_calls(
        self, engine, session, delete_k8s_job
    ):
        _insert_job(engine, 1)
        _insert_job(engine, 2, status="CANCELLED")

        def cancel_job_1(*_):
            assert _job(engine, 1).status == "RUNNING"
            _set_status(engine, "CANCELLED", 1)
            return True

        delete_k8s_job.side_effect = cancel_job_1
        reconcile_cycle(session, [_k8s_job(1, active=1, ready=1), _k8s_job(2)])

        delete_k8s_job.assert_called_once()
        assert _job(engine, 1).status == "CANCELLED"

    def test_job_is_not_locked_after_losing_to_an_uncommitted_change(
        self, engine, session, delete_k8s_job
    ):
        """An UPDATE that waited and then no longer matched still locks the row."""
        _insert_job(engine, 1)
        _insert_job(engine, 2, status="CANCELLED")

        other = engine.connect()
        other.execute(text("UPDATE jobs SET status = 'CANCELLED' WHERE job_id = 1"))
        waited = []

        def commit_once_watcher_waits():
            waited.append(_wait_for_blocked_connection(engine))
            other.commit()
            other.close()

        # The later API call: job 1 must be writable by then.
        delete_k8s_job.side_effect = lambda *_: _set_status(engine, "DELETING", 1)

        thread = threading.Thread(target=commit_once_watcher_waits)
        thread.start()
        reconcile_cycle(session, [_k8s_job(1, active=1, ready=1), _k8s_job(2)])
        thread.join()

        assert waited == [True]
        delete_k8s_job.assert_called_once()
        assert _job(engine, 1).status == "DELETING"


# ── Dispatcher ──


class TestDispatcherSkipsDeletedJob:
    """Job 2 is deleted while the Dispatcher works through jobs 1 to 3."""

    @pytest.fixture(autouse=True)
    def queued_jobs(self, engine):
        for job_id in (1, 2, 3):
            _insert_job(
                engine, job_id, status="QUEUED", k8s_job_name=None, dispatched_at=None
            )

    def _run_cycle_and_check(self, engine, settings, caplog, during_job_1):
        """Run one main loop cycle and check that only job 2 is skipped.

        ``during_job_1`` is called while the K8s Job of job 1 is created.
        """
        created = []

        def create_k8s_job(manifest):
            created.append(manifest.metadata.labels["cjob.io/job-id"])
            if created == ["1"]:
                during_job_1()
            return manifest.metadata.name

        def stop(_seconds):
            dispatcher_main._shutdown = True

        with (
            patch.multiple(
                dispatcher_main,
                _shutdown=False,
                LIVENESS_PATH=MagicMock(),
                get_settings=lambda: settings,
                k8s_config=MagicMock(),
                start_http_server=MagicMock(),
                signal=MagicMock(),
                create_session=lambda: Session(engine),
                create_k8s_job=create_k8s_job,
            ),
            patch.object(dispatcher_main.time, "sleep", stop),
        ):
            dispatcher_main.run()

        assert created == ["1", "3"]
        assert _job(engine, 1).status == "DISPATCHED"
        assert _job(engine, 2) is None
        assert _job(engine, 3).status == "DISPATCHED"
        # Deleting a job is a normal operation, so it must not look like an error.
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    def test_deleted_before_cas(self, engine, pg_settings, caplog):
        self._run_cycle_and_check(
            engine, pg_settings, caplog, lambda: _delete(engine, 2)
        )

    def test_deleted_after_cas(self, engine, race, pg_settings, caplog):
        status_at_deletion = []

        def delete():
            status_at_deletion.append(_job(engine, 2).status)
            _delete(engine, 2)

        # The next time the Dispatcher loads a job is after the CAS of job 2.
        self._run_cycle_and_check(
            engine, pg_settings, caplog, lambda: race(delete, before="SELECT jobs.")
        )
        assert status_at_deletion == ["DISPATCHING"]


# ── Submit API ──


class TestApiDoesNotOverwrite:
    @pytest.mark.parametrize(
        "operation, initial, concurrent",
        [
            (cancel_single, "RUNNING", "SUCCEEDED"),
            (cancel_single, "RUNNING", "FAILED"),
            (hold_single, "QUEUED", "DISPATCHING"),
            (release_single, "HELD", "CANCELLED"),
        ],
    )
    def test_keeps_concurrent_status(
        self, engine, session, race, operation, initial, concurrent
    ):
        _insert_job(engine, status=initial)
        counters = _counters()
        race(lambda: _set_status(engine, concurrent))

        result = operation(session, NS, 1)
        session.commit()

        assert result == {"job_id": 1, "status": concurrent, "skipped": True}
        assert _job(engine).status == concurrent
        assert _count(engine, JobEvent) == 0
        assert _counters() == counters

    def test_cancel_still_applies_when_job_moves_on(self, engine, session, race):
        _insert_job(engine, status="QUEUED")
        race(lambda: _set_status(engine, "DISPATCHING"))

        assert cancel_single(session, NS, 1) == {"job_id": 1, "status": "CANCELLED"}
        session.commit()
        assert _job(engine).status == "CANCELLED"

    def test_hold_all_leaves_out_jobs_that_moved_on(self, engine, session, race):
        _insert_job(engine, 1, status="QUEUED")
        _insert_job(engine, 2, status="QUEUED")
        race(lambda: _set_status(engine, "DISPATCHING", 1))

        result = hold_bulk(session, NS, None)
        session.commit()

        assert result.held == [2]
        assert _job(engine, 1).status == "DISPATCHING"


def _overlap(engine, first, second):
    """Start ``second`` before ``first`` commits, and return both results."""

    def run_second():
        with Session(engine) as s:
            result = second(s)
            s.commit()
            return result

    with ThreadPoolExecutor(1) as pool, Session(engine) as s:
        first_result = first(s)
        future = pool.submit(run_second)
        waited = _wait_for_blocked_connection(engine)
        s.commit()
        second_result = future.result(timeout=30)
    assert waited, "the second operation did not wait for the first one"
    return first_result, second_result


def _set(**changes):
    """Return an operation that sets the given fields of job 1."""
    params = dict.fromkeys(
        ("cpu", "memory", "gpu", "flavor", "image", "time_limit_seconds")
    )
    return lambda s: set_single(s, NS, 1, **(params | changes))


def _execute(statement):
    return lambda s: s.execute(text(statement))


class TestSetWithConcurrentChange:
    """The set starts before the other change is committed, and waits for it."""

    @pytest.fixture()
    def gpu_node(self, engine):
        with Session(engine) as s:
            s.add(NodeResource(
                node_name="gpu-node", cpu_millicores=32000, memory_mib=131072,
                gpu=4, flavor="gpu",
            ))
            s.commit()

    def test_keeps_concurrent_set_of_other_field(self, engine):
        _insert_job(engine, status="QUEUED", cpu="1", memory="1Gi")

        _overlap(engine, _set(cpu="4"), _set(memory="8Gi"))

        job = _job(engine)
        assert (job.cpu, job.memory) == ("4", "8Gi")
        assert (job.cpu_millicores, job.memory_mib) == (4000, 8192)

    def test_event_records_value_of_concurrent_set(self, engine, session):
        _insert_job(engine, status="QUEUED", cpu="1")

        _overlap(engine, _set(cpu="4"), _set(cpu="8"))

        events = session.query(JobEvent).order_by(JobEvent.id)
        assert [e.payload_json for e in events] == [
            {"cpu": {"old": "1", "new": "4"}},
            {"cpu": {"old": "4", "new": "8"}},
        ]

    def test_validates_combination_with_concurrent_set(self, engine, gpu_node):
        _insert_job(engine, status="QUEUED", flavor="gpu", gpu=0)

        with pytest.raises(HTTPException, match="does not support GPU"):
            _overlap(engine, _set(flavor="cpu"), _set(gpu=2))

        job = _job(engine)
        assert (job.flavor, job.gpu) == ("cpu", 0)

    def test_keeps_concurrent_status(self, engine):
        _insert_job(engine, status="QUEUED", cpu="1")

        _, result = _overlap(
            engine, _execute("UPDATE jobs SET status = 'DISPATCHING'"), _set(cpu="4")
        )

        assert result == {"job_id": 1, "status": "DISPATCHING", "skipped": True}
        assert _job(engine).cpu == "1"
        assert _count(engine, JobEvent) == 0

    def test_deleted_job_does_not_undo_changes_to_other_jobs(self, engine):
        for job_id in (1, 2, 3):
            _insert_job(engine, job_id, status="QUEUED")

        _, result = _overlap(
            engine,
            _execute("DELETE FROM jobs WHERE job_id = 2"),
            lambda s: set_bulk(s, NS, [1, 2, 3], "4", None, None, None, None, None),
        )

        assert (result.modified, result.skipped, result.not_found) == ([1, 3], [], [2])
        assert _job(engine, 1).cpu == _job(engine, 3).cpu == "4"

    def test_skipped_job_is_not_locked(self, engine, session):
        _insert_job(engine, status="RUNNING")

        assert _set(cpu="4")(session)["skipped"]
        _set_status(engine, "SUCCEEDED")  # fails if the row is locked

    def test_invalid_job_undoes_bulk_set(self, engine, gpu_node):
        """Only job 2 becomes invalid, because its flavor has no GPU."""
        _insert_job(engine, 1, status="QUEUED", flavor="gpu", gpu=0)
        _insert_job(engine, 2, status="QUEUED", flavor="cpu", gpu=0)
        _insert_job(engine, 3, status="QUEUED", flavor="gpu", gpu=0)
        app = create_app()
        app.dependency_overrides[get_namespace] = lambda: NS

        with patch("cjob.db._SessionLocal", sessionmaker(engine)):
            response = TestClient(app).post(
                "/v1/jobs/set", json={"job_ids": [1, 2, 3], "gpu": 2}
            )

        assert response.status_code == 400
        assert "Job 2: " in response.json()["detail"]
        assert _job(engine, 1).gpu == _job(engine, 3).gpu == 0
        assert _count(engine, JobEvent) == 0


def _submit(submit, request_type, session, **extra):
    """Submit a job or a sweep and return the HTTP status code."""
    req = request_type(
        command="true", image="test:1.0", cwd="/home/jovyan", env={},
        resources=ResourceSpec(cpu="1", memory="1Gi", gpu=0), **extra,
    )
    try:
        submit(session, NS, "alice", req)
    except HTTPException as e:
        return e.status_code
    return 201


def _submit_job(session):
    return _submit(submit_job, JobSubmitRequest, session)


def _submit_sweep(session):
    return _submit(
        submit_sweep, SweepSubmitRequest, session, completions=2, parallelism=1
    )


def _reset(session):
    """Reset the namespace and return the HTTP status code."""
    return reset(session, NS)[0]


@pytest.mark.parametrize("submit", [_submit_job, _submit_sweep])
class TestResetAndSubmit:
    @pytest.fixture()
    def finished_job(self, engine):
        with Session(engine) as s:
            _submit_job(s)
            s.commit()
        _set_status(engine, "SUCCEEDED")

    def test_submit_first(self, engine, session, finished_job, submit):
        assert _overlap(engine, submit, _reset) == (201, 409)

        reconcile_cycle(session, [])
        assert _job(engine, 1).status == "SUCCEEDED"
        assert _job(engine, 2).status == "QUEUED"

    def test_reset_first(self, engine, session, finished_job, submit):
        assert _overlap(engine, _reset, submit) == (202, 409)
        assert _job(engine, 1).status == "DELETING"
        assert _job(engine, 2) is None

        reconcile_cycle(session, [])
        assert submit(session) == 201
        session.commit()
        assert _job(engine, 1).status == "QUEUED"

    def test_submit_after_cleanup_by_another_watcher(
        self, engine, session, race, finished_job, submit
    ):
        """Two Watchers overlap while a new version is rolled out."""
        _set_status(engine, "DELETING")

        def clean_up_and_submit():
            with Session(engine) as s:
                reconcile_cycle(s, [])
                assert submit(s) == 201
                s.commit()

        # The outdated Watcher has read job 1 as DELETING by then.
        race(clean_up_and_submit, before="INSERT INTO user_job_counters")
        reconcile_cycle(session, [])

        assert _job(engine, 1).status == "QUEUED"
        with Session(engine) as s:
            assert submit(s) == 201
            s.commit()
        assert _job(engine, 2).status == "QUEUED"

    def test_submit_waits_for_cleanup(self, engine, finished_job, submit):
        _set_status(engine, "DELETING")

        def clean_up(session):
            with patch.object(session, "commit"):
                reconcile_cycle(session, [])

        assert _overlap(engine, clean_up, submit) == (None, 201)
        assert _job(engine, 1).status == "QUEUED"
        assert _job(engine, 2) is None

    def test_namespace_without_counter(self, engine, submit):
        """The lock must work before the counter row of the namespace exists."""
        assert _overlap(engine, submit, _reset) == (201, 409)
        assert _job(engine, 1).status == "QUEUED"

    def test_other_namespace_is_not_blocked(self, engine, session, submit):
        assert submit(session) == 201
        with Session(engine) as other:
            other.execute(text("SET LOCAL lock_timeout = '2s'"))
            assert reset(other, "bob")[0] == 202


class TestDeleteDoesNotOverwrite:
    @pytest.mark.parametrize(
        "job_ids, skipped", [([1], [(1, "deleting")]), (None, [])]
    )
    def test_keeps_job_marked_by_concurrent_reset(self, engine, job_ids, skipped):
        _insert_job(engine, status="SUCCEEDED")

        _, response = _overlap(
            engine, _reset, lambda s: delete_jobs(s, NS, job_ids)
        )

        assert response.deleted == response.log_dirs == []
        assert [(i.job_id, i.reason) for i in response.skipped] == skipped
        assert _job(engine).status == "DELETING"

    def test_delete_all_with_more_jobs_than_statement_parameters(self, session):
        """PostgreSQL accepts at most 65535 parameters per statement."""
        session.execute(
            text(
                'INSERT INTO jobs (namespace, job_id, "user", image, command, cwd, '
                "cpu, memory, time_limit_seconds, status) "
                "SELECT :ns, i, 'alice', 'test:1.0', 'true', '/', '1', '1Gi', 60, "
                "'SUCCEEDED' FROM generate_series(1, 65536) i"
            ),
            {"ns": NS},
        )

        assert len(delete_jobs(session, NS, None).deleted) == 65536

    def test_job_finished_after_the_delete(self, engine, session, race):
        _insert_job(engine, status="RUNNING")
        race(
            lambda: _set_status(engine, "SUCCEEDED"),
            before="SELECT jobs.status",
        )

        response = delete_jobs(session, NS, [1])
        session.commit()

        assert [(i.job_id, i.reason) for i in response.skipped] == [(1, "running")]
        assert _job(engine).status == "SUCCEEDED"
