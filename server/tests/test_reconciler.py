import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from kubernetes.client import (
    ApiClient,
    CoreV1Api,
    V1ContainerState,
    V1ContainerStateWaiting,
    V1ContainerStatus,
    V1Job,
    V1JobCondition,
    V1JobStatus,
    V1ListMeta,
    V1ObjectMeta,
    V1OwnerReference,
    V1Pod,
    V1PodCondition,
    V1PodSpec,
    V1PodStatus,
)
from kubernetes.client.rest import ApiException
from urllib3.exceptions import MaxRetryError

from cjob.metrics import JOBS_COMPLETED_TOTAL, JOBS_UNSCHEDULABLE_REQUEUED_TOTAL
from cjob.models import Job, JobEvent, NamespaceDailyUsage, UserJobCounter
from cjob.resource_utils import parse_cpu_millicores, parse_memory_mib
from cjob.watcher.reconciler import (
    API_REQUEST_TIMEOUT,
    LightJobCondition,
    LightK8sJob,
    NamespacePodNodeResolver,
    _as_utc,
    _delete_k8s_job,
    _merge_node_names,
    list_cjob_k8s_jobs,
    reconcile_cycle,
)


NS = "alice"
CONNECTION_ERROR = MaxRetryError(pool=None, url="/", reason=None)
# Errors that a Pod fetch tolerates.
POD_FETCH_ERRORS = [ApiException(status=503, reason="boom"), CONNECTION_ERROR]


@pytest.fixture(autouse=True)
def core_v1_api():
    """Keep Pod lookups off the network; no Pods exist by default."""
    with patch("cjob.watcher.reconciler.k8s_client.CoreV1Api") as mock_cls:
        mock_cls.return_value.list_namespaced_pod.return_value = MagicMock(items=[])
        yield mock_cls.return_value


def _light_condition(cond: V1JobCondition) -> LightJobCondition:
    return LightJobCondition(
        type=cond.type or "",
        status=cond.status or "",
        reason=cond.reason,
    )


_UNSET = object()


def _uid(k8s_job_name):
    """UID of the current K8s Job with this name in the tests."""
    return f"uid-{k8s_job_name}"


# An earlier K8s Job with the same name, whose Pods are still terminating.
EARLIER = dict(uid="uid-earlier", terminating=True)


def _pod_metadata(k8s_job_name, *, uid=None, terminating=False):
    """Build the metadata of a Pod owned by the K8s Job (see EARLIER)."""
    return V1ObjectMeta(
        labels={"job-name": k8s_job_name},
        owner_references=[V1OwnerReference(
            api_version="batch/v1", kind="Job", name=k8s_job_name,
            uid=uid or _uid(k8s_job_name), controller=True,
        )],
        deletion_timestamp=datetime.now(timezone.utc) if terminating else None,
    )


def _make_k8s_job(namespace, job_id, name, conditions=None, active=None, ready=_UNSET):
    """Build a LightK8sJob with the fields reconcile_cycle uses.

    When ``ready`` is not specified, it defaults to ``active`` so existing
    call sites that mean "Pod is up and Running" with ``active=1`` continue
    to work without rewriting every test (watcher.md §3 requires
    active>0 AND ready>0 for the RUNNING transition). Pass ``ready=None``
    explicitly to simulate a Job whose ready field is absent.
    """
    if ready is _UNSET:
        ready = active
    return LightK8sJob(
        namespace=namespace,
        job_id=job_id,
        name=name,
        uid=_uid(name),
        conditions=tuple(_light_condition(c) for c in (conditions or [])),
        active=active,
        ready=ready,
        succeeded=None,
        failed=None,
        completed_indexes=None,
        failed_indexes=None,
    )


def _insert_job(session, job_id, status="DISPATCHED", namespace=NS, user="alice", **kwargs):
    defaults = dict(
        namespace=namespace,
        job_id=job_id,
        user=user,
        image="test:1.0",
        command="python main.py",
        cwd="/home/jovyan",
        env_json={},
        cpu="1",
        memory="1Gi",
        gpu=0,
        time_limit_seconds=86400,
        status=status,
        log_dir=f"/home/jovyan/.cjob/logs/{job_id}",
        cpu_millicores=1000,
        memory_mib=1024,
    )
    defaults.update(kwargs)
    job = Job(**defaults)
    session.add(job)
    session.flush()
    return job


def _insert_counter(session, namespace=NS, next_id=2):
    counter = UserJobCounter(namespace=namespace, next_id=next_id)
    session.add(counter)
    session.flush()


@patch.object(NamespacePodNodeResolver, "resolve", return_value=[])
@patch("cjob.watcher.reconciler._delete_k8s_job")
class TestReconcileStatusSync:
    """Test normal status synchronization from K8s to DB."""

    def test_dispatched_to_running(self, mock_delete, mock_fetch_nodes, db_session):
        _insert_job(db_session, 1, status="DISPATCHED")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "RUNNING"
        assert job.started_at is not None

    def test_dispatched_to_running_records_node_name(self, mock_delete, mock_fetch_nodes, db_session):
        mock_fetch_nodes.return_value = ["node-compute-01"]
        _insert_job(db_session, 1, status="DISPATCHED")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.node_name == "node-compute-01"
        mock_fetch_nodes.assert_called_once_with(NS, _uid("cjob-alice-1"))

    def test_dispatched_to_running_node_name_none_when_unavailable(self, mock_delete, mock_fetch_nodes, db_session):
        _insert_job(db_session, 1, status="DISPATCHED")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.node_name is None

    def test_pending_pod_does_not_transition_to_running(self, mock_delete, mock_fetch_nodes, db_session):
        """Pod が Pending のまま留まる Job は RUNNING に遷移しない (#202)."""
        _insert_job(db_session, 1, status="DISPATCHED")
        # active=1 だが ready=0 → スケジューリング不可で Pod は Pending
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=0)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "DISPATCHED"
        assert job.started_at is None

    def test_node_name_recorded_on_succeeded_if_missed_running(self, mock_delete, mock_fetch_nodes, db_session):
        """If RUNNING was skipped, node_name should be recorded on SUCCEEDED."""
        mock_fetch_nodes.return_value = ["node-compute-02"]
        _insert_job(db_session, 1, status="DISPATCHED")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1",
                                   conditions=[V1JobCondition(type="Complete", status="True")])]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "SUCCEEDED"
        assert job.node_name == "node-compute-02"

    def test_node_name_recorded_on_failed_if_missed_running(self, mock_delete, mock_fetch_nodes, db_session):
        """If RUNNING was skipped, node_name should be recorded on FAILED."""
        mock_fetch_nodes.return_value = ["node-gpu-01"]
        _insert_job(db_session, 1, status="DISPATCHED")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1",
                                   conditions=[V1JobCondition(type="Failed", status="True")])]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"
        assert job.node_name == "node-gpu-01"

    def test_node_name_not_overwritten_on_succeeded(self, mock_delete, mock_fetch_nodes, db_session):
        """If node_name is already set, it should not be overwritten on completion."""
        _insert_job(db_session, 1, status="RUNNING", node_name="node-compute-01")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1",
                                   conditions=[V1JobCondition(type="Complete", status="True")])]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.node_name == "node-compute-01"
        mock_fetch_nodes.assert_not_called()

    def test_running_to_succeeded(self, mock_delete, mock_fetch_nodes, db_session):
        _insert_job(db_session, 1, status="RUNNING")
        k8s_jobs = [
            _make_k8s_job(NS, 1, "cjob-alice-1",
                          conditions=[V1JobCondition(type="Complete", status="True")])
        ]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "SUCCEEDED"
        assert job.finished_at is not None

    def test_running_to_failed(self, mock_delete, mock_fetch_nodes, db_session):
        _insert_job(db_session, 1, status="RUNNING")
        k8s_jobs = [
            _make_k8s_job(NS, 1, "cjob-alice-1",
                          conditions=[V1JobCondition(type="Failed", status="True")])
        ]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"
        assert job.finished_at is not None

    def test_deadline_exceeded_sets_last_error(self, mock_delete, mock_fetch_nodes, db_session):
        _insert_job(db_session, 1, status="RUNNING")
        k8s_jobs = [
            _make_k8s_job(NS, 1, "cjob-alice-1",
                          conditions=[V1JobCondition(
                              type="Failed", status="True", reason="DeadlineExceeded"
                          )])
        ]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"
        assert job.last_error == "time limit exceeded"

    def test_failed_other_reason_no_last_error(self, mock_delete, mock_fetch_nodes, db_session):
        _insert_job(db_session, 1, status="RUNNING")
        k8s_jobs = [
            _make_k8s_job(NS, 1, "cjob-alice-1",
                          conditions=[V1JobCondition(
                              type="Failed", status="True", reason="BackoffLimitExceeded"
                          )])
        ]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"
        assert job.last_error is None

    def test_started_at_not_overwritten_on_second_running(self, mock_delete, mock_fetch_nodes, db_session):
        """started_at should only be set on the first RUNNING transition."""
        from datetime import datetime, timezone
        started = datetime(2026, 1, 1, tzinfo=timezone.utc)
        _insert_job(db_session, 1, status="RUNNING", started_at=started)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        # Status unchanged (RUNNING -> RUNNING), so started_at stays the same
        # SQLite drops timezone info, so compare naive datetimes
        assert job.started_at.replace(tzinfo=None) == started.replace(tzinfo=None)

    def test_no_status_change_when_same(self, mock_delete, mock_fetch_nodes, db_session):
        _insert_job(db_session, 1, status="RUNNING")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "RUNNING"
        # finished_at should still be None
        assert job.finished_at is None


@patch("cjob.watcher.reconciler._delete_k8s_job")
class TestReconcileCancelled:
    """Test that CANCELLED jobs trigger K8s Job deletion without DB status change."""

    def test_cancelled_deletes_k8s_job(self, mock_delete, db_session):
        _insert_job(db_session, 1, status="CANCELLED")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        mock_delete.assert_called_once_with(NS, "cjob-alice-1")
        job = db_session.get(Job, (NS, 1))
        assert job.status == "CANCELLED"


@patch("cjob.watcher.reconciler._delete_k8s_job")
class TestReconcileOrphan:
    """Test orphan K8s Job detection and deletion."""

    def test_orphan_deleted(self, mock_delete, db_session):
        # K8s Job exists but no DB record
        k8s_jobs = [_make_k8s_job(NS, 999, "cjob-alice-999", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        mock_delete.assert_called_once_with(NS, "cjob-alice-999")


@patch("cjob.watcher.reconciler._delete_k8s_job")
class TestReconcileDeleting:
    """Test DELETING phase 1 (K8s Job deletion) and phase 2 (DB cleanup)."""

    def test_deleting_phase1_deletes_k8s_job(self, mock_delete, db_session):
        _insert_job(db_session, 1, status="DELETING")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1")]

        reconcile_cycle(db_session, k8s_jobs)

        mock_delete.assert_called_once_with(NS, "cjob-alice-1")

    def test_deleting_phase2_cleans_up_db(self, mock_delete, db_session):
        """When all K8s Jobs are gone, DB records should be deleted and counter reset."""
        _insert_job(db_session, 1, status="DELETING")
        _insert_job(db_session, 2, status="DELETING")
        _insert_counter(db_session, next_id=3)

        # No K8s Jobs → all gone
        reconcile_cycle(db_session, [])

        # DB records should be deleted
        jobs = db_session.query(Job).filter(Job.namespace == NS).all()
        assert len(jobs) == 0
        # Counter should be reset
        counter = db_session.get(UserJobCounter, NS)
        assert counter.next_id == 1

    def test_deleting_phase2_not_triggered_when_k8s_jobs_remain(self, mock_delete, db_session):
        """Phase 2 should not trigger if K8s Jobs still exist."""
        _insert_job(db_session, 1, status="DELETING")
        _insert_job(db_session, 2, status="DELETING")
        _insert_counter(db_session, next_id=3)

        # Job 1 still exists in K8s
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1")]

        reconcile_cycle(db_session, k8s_jobs)

        # DB records should still exist
        jobs = db_session.query(Job).filter(Job.namespace == NS).all()
        assert len(jobs) == 2

    def test_deleting_phase2_namespace_isolation(self, mock_delete, db_session):
        """Phase 2 cleanup for one namespace should not affect another."""
        _insert_job(db_session, 1, status="DELETING", namespace="user-alice")
        _insert_job(db_session, 1, status="DELETING", namespace="user-bob")
        _insert_counter(db_session, namespace="user-alice", next_id=2)
        _insert_counter(db_session, namespace="user-bob", next_id=2)

        # user-bob's K8s Job still exists
        k8s_jobs = [_make_k8s_job("user-bob", 1, "cjob-bob-1")]

        reconcile_cycle(db_session, k8s_jobs)

        # Alice's records should be cleaned up
        alice_jobs = db_session.query(Job).filter(Job.namespace == "user-alice").all()
        assert len(alice_jobs) == 0
        alice_counter = db_session.get(UserJobCounter, "user-alice")
        assert alice_counter.next_id == 1

        # Bob's records should remain
        bob_jobs = db_session.query(Job).filter(Job.namespace == "user-bob").all()
        assert len(bob_jobs) == 1


# ── parse_cpu_millicores / parse_memory_mib ──


class TestParseCpuMillicores:
    def test_integer_cores(self):
        assert parse_cpu_millicores("2") == 2000

    def test_fractional_cores(self):
        assert parse_cpu_millicores("0.5") == 500

    def test_millicores_suffix(self):
        assert parse_cpu_millicores("500m") == 500

    def test_one_core(self):
        assert parse_cpu_millicores("1") == 1000


class TestParseMemoryMib:
    def test_gi_suffix(self):
        assert parse_memory_mib("4Gi") == 4096

    def test_mi_suffix(self):
        assert parse_memory_mib("500Mi") == 500

    def test_ki_suffix(self):
        assert parse_memory_mib("1024Ki") == 1

    def test_plain_bytes(self):
        assert parse_memory_mib("1048576") == 1  # 1 MiB


# ── Resource usage recording ──


@patch.object(NamespacePodNodeResolver, "resolve", return_value=[])
@patch("cjob.watcher.reconciler._delete_k8s_job")
class TestReconcileResourceUsage:
    """Test that RUNNING transition records resource usage."""

    def _get_usage(self, db_session, namespace=NS):
        """Get the total daily usage across all flavors for today."""
        rows = (
            db_session.query(NamespaceDailyUsage)
            .filter(NamespaceDailyUsage.namespace == namespace)
            .all()
        )
        if not rows:
            return None
        # Sum all rows across flavors
        total = NamespaceDailyUsage(
            namespace=namespace,
            usage_date=rows[0].usage_date,
            flavor=rows[0].flavor,
            cpu_millicores_seconds=sum(r.cpu_millicores_seconds for r in rows),
            memory_mib_seconds=sum(r.memory_mib_seconds for r in rows),
            gpu_seconds=sum(r.gpu_seconds for r in rows),
        )
        return total

    def _get_usage_by_flavor(self, db_session, namespace=NS):
        """Get daily usage rows keyed by flavor."""
        rows = (
            db_session.query(NamespaceDailyUsage)
            .filter(NamespaceDailyUsage.namespace == namespace)
            .all()
        )
        return {r.flavor: r for r in rows}

    def test_running_transition_records_usage(self, mock_delete, mock_fetch_nodes, db_session):
        _insert_job(db_session, 1, status="DISPATCHED", cpu="2", memory="4Gi",
                     gpu=0, time_limit_seconds=3600,
                     cpu_millicores=2000, memory_mib=4096)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        usage = self._get_usage(db_session)
        assert usage is not None
        assert usage.cpu_millicores_seconds == 3600 * 2000  # 7_200_000
        assert usage.memory_mib_seconds == 3600 * 4096      # 14_745_600
        assert usage.gpu_seconds == 0

    def test_second_running_accumulates_usage(self, mock_delete, mock_fetch_nodes, db_session):
        _insert_job(db_session, 1, status="DISPATCHED", cpu="1", memory="1Gi",
                     time_limit_seconds=100,
                     cpu_millicores=1000, memory_mib=1024)
        _insert_job(db_session, 2, status="DISPATCHED", cpu="2", memory="2Gi",
                     time_limit_seconds=200,
                     cpu_millicores=2000, memory_mib=2048)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        # Second job transitions to RUNNING in next cycle
        db_session.get(Job, (NS, 2)).status = "DISPATCHED"
        db_session.flush()
        k8s_jobs2 = [
            _make_k8s_job(NS, 1, "cjob-alice-1", active=1),
            _make_k8s_job(NS, 2, "cjob-alice-2", active=1),
        ]

        reconcile_cycle(db_session, k8s_jobs2)

        usage = self._get_usage(db_session)
        assert usage.cpu_millicores_seconds == 100 * 1000 + 200 * 2000  # 500_000
        assert usage.memory_mib_seconds == 100 * 1024 + 200 * 2048     # 512_000

    def test_already_running_no_duplicate_usage(self, mock_delete, mock_fetch_nodes, db_session):
        """No usage recorded when job is already RUNNING (started_at set)."""
        from datetime import datetime, timezone
        _insert_job(db_session, 1, status="RUNNING", cpu="2", memory="4Gi",
                     time_limit_seconds=3600,
                     started_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        usage = self._get_usage(db_session)
        assert usage is None  # No usage recorded

    def test_usage_recorded_with_flavor(self, mock_delete, mock_fetch_nodes, db_session):
        """Usage should be recorded per flavor."""
        _insert_job(db_session, 1, status="DISPATCHED", cpu="2", memory="4Gi",
                     gpu=0, time_limit_seconds=3600, flavor="gpu-a100",
                     cpu_millicores=2000, memory_mib=4096)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        by_flavor = self._get_usage_by_flavor(db_session)
        assert "gpu-a100" in by_flavor
        assert by_flavor["gpu-a100"].cpu_millicores_seconds == 3600 * 2000

    def test_different_flavors_separate_rows(self, mock_delete, mock_fetch_nodes, db_session):
        """Jobs with different flavors should create separate usage rows."""
        _insert_job(db_session, 1, status="DISPATCHED", cpu="1", memory="1Gi",
                     time_limit_seconds=100, flavor="cpu",
                     cpu_millicores=1000, memory_mib=1024)
        _insert_job(db_session, 2, status="DISPATCHED", cpu="2", memory="2Gi",
                     time_limit_seconds=200, flavor="gpu-a100",
                     cpu_millicores=2000, memory_mib=2048)
        k8s_jobs = [
            _make_k8s_job(NS, 1, "cjob-alice-1", active=1),
            _make_k8s_job(NS, 2, "cjob-alice-2", active=1),
        ]

        reconcile_cycle(db_session, k8s_jobs)

        by_flavor = self._get_usage_by_flavor(db_session)
        assert len(by_flavor) == 2
        assert by_flavor["cpu"].cpu_millicores_seconds == 100 * 1000
        assert by_flavor["gpu-a100"].cpu_millicores_seconds == 200 * 2000

    def test_sweep_resource_usage_multiplied_by_parallelism(self, mock_delete, mock_fetch_nodes, db_session):
        """Sweep resource usage should be multiplied by parallelism."""
        _insert_job(db_session, 1, status="DISPATCHED", cpu="2", memory="4Gi",
                     gpu=0, time_limit_seconds=3600,
                     completions=100, parallelism=10,
                     succeeded_count=0, failed_count=0,
                     cpu_millicores=2000, memory_mib=4096)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=10)]

        reconcile_cycle(db_session, k8s_jobs)

        usage = self._get_usage(db_session)
        assert usage is not None
        # 3600 * 2000m * 10 = 72_000_000
        assert usage.cpu_millicores_seconds == 3600 * 2000 * 10
        # 3600 * 4096Mi * 10 = 147_456_000
        assert usage.memory_mib_seconds == 3600 * 4096 * 10

    def test_usage_fallback_on_direct_succeeded(self, mock_delete, mock_fetch_nodes, db_session):
        """Jobs that complete within 1 scan cycle (never observed RUNNING)
        should still record usage on SUCCEEDED transition."""
        _insert_job(db_session, 1, status="DISPATCHED", cpu="2", memory="4Gi",
                     gpu=0, time_limit_seconds=3600,
                     cpu_millicores=2000, memory_mib=4096)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1",
                                   conditions=[V1JobCondition(type="Complete", status="True")])]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "SUCCEEDED"
        assert job.started_at is None

        usage = self._get_usage(db_session)
        assert usage is not None
        assert usage.cpu_millicores_seconds == 3600 * 2000
        assert usage.memory_mib_seconds == 3600 * 4096

    def test_usage_fallback_on_direct_failed(self, mock_delete, mock_fetch_nodes, db_session):
        """Jobs that fail within 1 scan cycle (never observed RUNNING)
        should still record usage on FAILED transition."""
        _insert_job(db_session, 1, status="DISPATCHED", cpu="1", memory="1Gi",
                     gpu=0, time_limit_seconds=100,
                     cpu_millicores=1000, memory_mib=1024)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1",
                                   conditions=[V1JobCondition(type="Failed", status="True")])]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"
        assert job.started_at is None

        usage = self._get_usage(db_session)
        assert usage is not None
        assert usage.cpu_millicores_seconds == 100 * 1000
        assert usage.memory_mib_seconds == 100 * 1024

    def test_usage_not_duplicated_when_running_observed(self, mock_delete, mock_fetch_nodes, db_session):
        """When RUNNING was already observed, completion should not record usage again."""
        from datetime import datetime, timezone
        _insert_job(db_session, 1, status="RUNNING", cpu="2", memory="4Gi",
                     time_limit_seconds=3600,
                     cpu_millicores=2000, memory_mib=4096,
                     started_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1",
                                   conditions=[V1JobCondition(type="Complete", status="True")])]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "SUCCEEDED"

        usage = self._get_usage(db_session)
        assert usage is None

    def test_usage_fallback_on_sweep_direct_failed(self, mock_delete, mock_fetch_nodes, db_session):
        """Sweep jobs that complete within 1 scan cycle should use fallback with parallelism."""
        _insert_job(db_session, 1, status="DISPATCHED", cpu="2", memory="4Gi",
                     gpu=0, time_limit_seconds=3600,
                     completions=100, parallelism=10,
                     succeeded_count=0, failed_count=0,
                     cpu_millicores=2000, memory_mib=4096)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1",
                                   conditions=[V1JobCondition(type="Failed", status="True")])]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"
        assert job.started_at is None

        usage = self._get_usage(db_session)
        assert usage is not None
        assert usage.cpu_millicores_seconds == 3600 * 2000 * 10
        assert usage.memory_mib_seconds == 3600 * 4096 * 10


# ── Sweep status tracking ──


def _make_sweep_k8s_job(namespace, job_id, name, conditions=None, active=None,
                         ready=_UNSET, succeeded=None, failed=None,
                         completed_indexes=None, failed_indexes=None):
    """Build a LightK8sJob with sweep-specific status fields.

    When ``ready`` is not specified, it defaults to ``active`` so existing
    call sites continue to work (see ``_make_k8s_job`` for the rationale).
    """
    if ready is _UNSET:
        ready = active
    return LightK8sJob(
        namespace=namespace,
        job_id=job_id,
        name=name,
        uid=_uid(name),
        conditions=tuple(_light_condition(c) for c in (conditions or [])),
        active=active,
        ready=ready,
        succeeded=succeeded,
        failed=failed,
        completed_indexes=completed_indexes,
        failed_indexes=failed_indexes,
    )


@patch.object(NamespacePodNodeResolver, "resolve", return_value=[])
@patch("cjob.watcher.reconciler._delete_k8s_job")
class TestReconcileSweep:
    """Test sweep-specific reconciliation behavior."""

    def test_sweep_complete_all_succeeded(self, mock_delete, mock_fetch_nodes, db_session):
        """Sweep with all tasks succeeded → SUCCEEDED."""
        _insert_job(db_session, 1, status="RUNNING",
                     completions=10, parallelism=5,
                     succeeded_count=0, failed_count=0)
        k8s_jobs = [_make_sweep_k8s_job(
            NS, 1, "cjob-alice-1",
            conditions=[V1JobCondition(type="Complete", status="True")],
            succeeded=10, failed=0,
            completed_indexes="0-9",
        )]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "SUCCEEDED"
        assert job.succeeded_count == 10
        assert job.failed_count == 0
        assert job.completed_indexes == "0-9"

    def test_sweep_complete_with_failures(self, mock_delete, mock_fetch_nodes, db_session):
        """Sweep with K8s Complete but failed_count > 0 → FAILED."""
        _insert_job(db_session, 1, status="RUNNING",
                     completions=10, parallelism=5,
                     succeeded_count=0, failed_count=0)
        k8s_jobs = [_make_sweep_k8s_job(
            NS, 1, "cjob-alice-1",
            conditions=[V1JobCondition(type="Complete", status="True")],
            succeeded=8, failed=2,
            completed_indexes="0-7",
            failed_indexes="8,9",
        )]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"
        assert job.succeeded_count == 8
        assert job.failed_count == 2
        assert job.completed_indexes == "0-7"
        assert job.failed_indexes == "8,9"

    def test_sweep_failed_condition(self, mock_delete, mock_fetch_nodes, db_session):
        """Sweep with K8s Failed condition (e.g. DeadlineExceeded) → FAILED."""
        _insert_job(db_session, 1, status="RUNNING",
                     completions=100, parallelism=10,
                     succeeded_count=0, failed_count=0)
        k8s_jobs = [_make_sweep_k8s_job(
            NS, 1, "cjob-alice-1",
            conditions=[V1JobCondition(
                type="Failed", status="True", reason="DeadlineExceeded"
            )],
            succeeded=50, failed=5,
            completed_indexes="0-49",
            failed_indexes="50-54",
        )]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"
        assert job.last_error == "time limit exceeded"

    def test_sweep_index_tracking_updates(self, mock_delete, mock_fetch_nodes, db_session):
        """Index tracking should update on each reconcile cycle."""
        _insert_job(db_session, 1, status="RUNNING",
                     completions=100, parallelism=10,
                     succeeded_count=0, failed_count=0)
        k8s_jobs = [_make_sweep_k8s_job(
            NS, 1, "cjob-alice-1",
            active=10, succeeded=40, failed=1,
            completed_indexes="0-39",
            failed_indexes="40",
        )]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "RUNNING"
        assert job.succeeded_count == 40
        assert job.failed_count == 1
        assert job.completed_indexes == "0-39"
        assert job.failed_indexes == "40"


# ── _merge_node_names ──


class TestMergeNodeNames:
    def test_none_with_empty_list(self):
        assert _merge_node_names(None, []) is None

    def test_none_with_single_name(self):
        assert _merge_node_names(None, ["node-1"]) == "node-1"

    def test_none_with_multiple_names(self):
        assert _merge_node_names(None, ["node-2", "node-1"]) == "node-1,node-2"

    def test_existing_with_new_name(self):
        assert _merge_node_names("node-1", ["node-2"]) == "node-1,node-2"

    def test_existing_with_duplicate(self):
        assert _merge_node_names("node-1", ["node-1"]) == "node-1"

    def test_existing_list_with_partial_overlap(self):
        assert _merge_node_names("node-1,node-2", ["node-2", "node-3"]) == "node-1,node-2,node-3"

    def test_existing_with_empty_list(self):
        assert _merge_node_names("node-1", []) == "node-1"


# ── Sweep node_name accumulation ──


@patch.object(NamespacePodNodeResolver, "resolve")
@patch("cjob.watcher.reconciler._delete_k8s_job")
class TestSweepNodeNameAccumulation:
    """Test node_name accumulation for sweep jobs."""

    def test_running_transition_records_multiple_nodes(self, mock_delete, mock_fetch_nodes, db_session):
        """RUNNING transition should record all Pod node names."""
        mock_fetch_nodes.return_value = ["node-2", "node-1"]
        _insert_job(db_session, 1, status="DISPATCHED",
                     completions=10, parallelism=5,
                     succeeded_count=0, failed_count=0)
        k8s_jobs = [_make_sweep_k8s_job(NS, 1, "cjob-alice-1", active=5)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.node_name == "node-1,node-2"

    def test_count_change_adds_new_nodes(self, mock_delete, mock_fetch_nodes, db_session):
        """When succeeded_count changes, new node names should be merged."""
        mock_fetch_nodes.return_value = ["node-3"]
        _insert_job(db_session, 1, status="RUNNING", node_name="node-1,node-2",
                     completions=100, parallelism=10,
                     succeeded_count=40, failed_count=0)
        k8s_jobs = [_make_sweep_k8s_job(
            NS, 1, "cjob-alice-1",
            active=10, succeeded=50, failed=0,
            completed_indexes="0-49",
        )]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.node_name == "node-1,node-2,node-3"

    def test_count_change_deduplicates_nodes(self, mock_delete, mock_fetch_nodes, db_session):
        """Duplicate node names should not be added."""
        mock_fetch_nodes.return_value = ["node-1", "node-2"]
        _insert_job(db_session, 1, status="RUNNING", node_name="node-1,node-2",
                     completions=100, parallelism=10,
                     succeeded_count=40, failed_count=0)
        k8s_jobs = [_make_sweep_k8s_job(
            NS, 1, "cjob-alice-1",
            active=10, succeeded=50, failed=0,
            completed_indexes="0-49",
        )]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.node_name == "node-1,node-2"

    def test_no_fetch_when_counts_unchanged(self, mock_delete, mock_fetch_nodes, db_session):
        """No Pod fetch when succeeded/failed counts are unchanged."""
        _insert_job(db_session, 1, status="RUNNING", node_name="node-1",
                     completions=100, parallelism=10,
                     succeeded_count=40, failed_count=0,
                     completed_indexes="0-39")
        k8s_jobs = [_make_sweep_k8s_job(
            NS, 1, "cjob-alice-1",
            active=10, succeeded=40, failed=0,
            completed_indexes="0-39",
        )]

        reconcile_cycle(db_session, k8s_jobs)

        mock_fetch_nodes.assert_not_called()

    def test_failed_count_change_triggers_node_fetch(self, mock_delete, mock_fetch_nodes, db_session):
        """When failed_count changes, node names should be updated."""
        mock_fetch_nodes.return_value = ["node-1", "node-3"]
        _insert_job(db_session, 1, status="RUNNING", node_name="node-1,node-2",
                     completions=100, parallelism=10,
                     succeeded_count=40, failed_count=0)
        k8s_jobs = [_make_sweep_k8s_job(
            NS, 1, "cjob-alice-1",
            active=9, succeeded=40, failed=1,
            completed_indexes="0-39",
            failed_indexes="40",
        )]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.node_name == "node-1,node-2,node-3"


# ── Retrying node_name after a failed Pod fetch ──


@patch("cjob.watcher.reconciler._delete_k8s_job")
class TestNodeNameRetry:
    """Jobs that have run but lack node_name are retried (watcher.md §4.3.1)."""

    RUNNING = dict(active=1)
    SUCCEEDED = dict(conditions=[V1JobCondition(type="Complete", status="True")])
    FAILED = dict(conditions=[V1JobCondition(type="Failed", status="True")])

    @staticmethod
    def _cycle(session, k8s_status):
        reconcile_cycle(
            session, [_make_k8s_job(NS, 1, "cjob-alice-1", **k8s_status)]
        )
        session.expire_all()
        return session.get(Job, (NS, 1))

    @pytest.mark.parametrize("error", POD_FETCH_ERRORS)
    @pytest.mark.parametrize("status, k8s_status", [
        ("RUNNING", RUNNING),
        ("SUCCEEDED", SUCCEEDED),
        ("FAILED", FAILED),
    ])
    def test_recorded_once_fetch_recovers(
        self, mock_delete, core_v1_api, db_session, status, k8s_status, error
    ):
        _insert_job(db_session, 1, status="DISPATCHED")
        list_pods = core_v1_api.list_namespaced_pod
        list_pods.return_value.items = [_make_pod("cjob-alice-1", None)]

        # The status is updated even while the fetch keeps failing.
        list_pods.side_effect = error
        for _ in range(2):
            job = self._cycle(db_session, k8s_status)
            assert (job.status, job.node_name) == (status, None)

        list_pods.side_effect = None
        job = self._cycle(db_session, k8s_status)
        assert (job.status, job.node_name) == (status, "node-1")

        # Once recorded, the Pods are not fetched again.
        list_pods.reset_mock()
        self._cycle(db_session, k8s_status)
        list_pods.assert_not_called()

    def test_retry_does_not_repeat_the_transition(
        self, mock_delete, core_v1_api, db_session
    ):
        """Recording node_name later adds no event, usage or timestamp change."""
        _insert_job(db_session, 1, status="DISPATCHED")
        list_pods = core_v1_api.list_namespaced_pod
        list_pods.return_value.items = [_make_pod("cjob-alice-1", None)]

        def snapshot(job):
            usage = db_session.query(NamespaceDailyUsage).one()
            events = db_session.query(JobEvent.event_type).all()
            return (
                job.finished_at, usage.cpu_millicores_seconds,
                [e.event_type for e in events],
            )

        list_pods.side_effect = ApiException(status=503)
        before = snapshot(self._cycle(db_session, self.SUCCEEDED))
        list_pods.side_effect = None
        job = self._cycle(db_session, self.SUCCEEDED)

        assert job.node_name == "node-1"
        assert snapshot(job) == before


# ── Disappeared K8s Jobs (Step 8) ──


@patch("cjob.watcher.reconciler._delete_k8s_job")
class TestReconcileDisappearedJobs:
    """Test Step 8: DISPATCHED/RUNNING jobs with no K8s Job are marked FAILED."""

    def test_dispatched_job_without_k8s_job_marked_failed(self, mock_delete, db_session):
        _insert_job(db_session, 1, status="DISPATCHED")

        reconcile_cycle(db_session, [])

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"

    def test_running_job_without_k8s_job_marked_failed(self, mock_delete, db_session):
        _insert_job(db_session, 1, status="RUNNING")

        reconcile_cycle(db_session, [])

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"

    def test_disappeared_job_sets_last_error(self, mock_delete, db_session):
        _insert_job(db_session, 1, status="DISPATCHED")

        reconcile_cycle(db_session, [])

        job = db_session.get(Job, (NS, 1))
        assert job.last_error == "K8s Job not found (TTL expired or manually deleted)"

    def test_disappeared_job_sets_finished_at(self, mock_delete, db_session):
        _insert_job(db_session, 1, status="RUNNING")

        reconcile_cycle(db_session, [])

        job = db_session.get(Job, (NS, 1))
        assert job.finished_at is not None

    def test_succeeded_job_not_affected(self, mock_delete, db_session):
        _insert_job(db_session, 1, status="SUCCEEDED")

        reconcile_cycle(db_session, [])

        job = db_session.get(Job, (NS, 1))
        assert job.status == "SUCCEEDED"
        assert job.last_error is None

    def test_job_with_k8s_job_not_affected(self, mock_delete, db_session):
        """DISPATCHED job with a corresponding K8s Job should not be marked FAILED."""
        _insert_job(db_session, 1, status="DISPATCHED")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1")]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "DISPATCHED"

    def test_dispatched_within_grace_period_spared(self, mock_delete, db_session):
        """A DISPATCHED job whose dispatched_at is still within the grace
        period must NOT be marked FAILED even when its K8s Job is absent.
        This is the race-window protection against Dispatcher/Watcher
        ordering (watcher.md §3 Step 8 dispatcher grace period)."""
        recent = datetime.now(timezone.utc) - timedelta(seconds=5)
        _insert_job(db_session, 1, status="DISPATCHED", dispatched_at=recent)

        reconcile_cycle(db_session, [], dispatch_grace_sec=30)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "DISPATCHED"
        assert job.finished_at is None
        assert job.last_error is None

    def test_dispatched_past_grace_period_marked_failed(self, mock_delete, db_session):
        """A DISPATCHED job that has been dispatched longer ago than the
        grace period is still subject to the disappearance check."""
        old = datetime.now(timezone.utc) - timedelta(seconds=120)
        _insert_job(db_session, 1, status="DISPATCHED", dispatched_at=old)

        reconcile_cycle(db_session, [], dispatch_grace_sec=30)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"
        assert job.finished_at is not None

    def test_dispatched_null_dispatched_at_still_marked_failed(
        self, mock_delete, db_session
    ):
        """Legacy/fixture rows with NULL dispatched_at retain the original
        Step 8 behaviour (no grace period protection)."""
        _insert_job(db_session, 1, status="DISPATCHED", dispatched_at=None)

        reconcile_cycle(db_session, [], dispatch_grace_sec=30)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"

    def test_running_job_not_subject_to_grace_period(self, mock_delete, db_session):
        """Grace period applies only to DISPATCHED. A RUNNING job whose
        K8s Job is missing must be marked FAILED regardless of timestamps."""
        recent = datetime.now(timezone.utc) - timedelta(seconds=5)
        _insert_job(
            db_session,
            1,
            status="RUNNING",
            dispatched_at=recent,
            started_at=recent,
        )

        reconcile_cycle(db_session, [], dispatch_grace_sec=30)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"


# ── Terminal state regression guard ──


@patch.object(NamespacePodNodeResolver, "resolve", return_value=[])
@patch("cjob.watcher.reconciler._delete_k8s_job")
class TestTerminalStateRegressionGuard:
    """Defense-in-depth: SUCCEEDED/FAILED must never roll back to RUNNING
    via the normal status sync, even if the K8s Job temporarily looks
    active again (watcher.md §3 Terminal 状態復帰ガード)."""

    def test_failed_job_does_not_regress_to_running(
        self, mock_delete, mock_fetch_nodes, db_session
    ):
        finished = datetime.now(timezone.utc) - timedelta(seconds=60)
        _insert_job(
            db_session,
            1,
            status="FAILED",
            finished_at=finished,
            last_error="K8s Job not found (TTL expired or manually deleted)",
        )
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"
        assert job.finished_at is not None
        # last_error preserved
        assert job.last_error is not None

    def test_succeeded_job_does_not_regress_to_running(
        self, mock_delete, mock_fetch_nodes, db_session
    ):
        finished = datetime.now(timezone.utc) - timedelta(seconds=60)
        _insert_job(
            db_session,
            1,
            status="SUCCEEDED",
            finished_at=finished,
        )
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "SUCCEEDED"

    def test_dispatched_to_running_still_allowed(
        self, mock_delete, mock_fetch_nodes, db_session
    ):
        """The regression guard must not block the normal forward path."""
        _insert_job(db_session, 1, status="DISPATCHED")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "RUNNING"


# ── K8s API failure propagation ──


def _raw_v1job(namespace, job_id, name, conditions=None, active=None,
               ready=None, succeeded=None, failed=None,
               completed_indexes=None, failed_indexes=None):
    """Build a raw V1Job (used to drive list_cjob_k8s_jobs via mocks)."""
    return V1Job(
        metadata=V1ObjectMeta(
            name=name,
            namespace=namespace,
            uid=_uid(name),
            labels={
                "cjob.io/namespace": namespace,
                "cjob.io/job-id": str(job_id),
            },
        ),
        status=V1JobStatus(
            conditions=conditions,
            active=active,
            ready=ready,
            succeeded=succeeded,
            failed=failed,
            completed_indexes=completed_indexes,
            failed_indexes=failed_indexes,
        ),
    )


class _FakeJobList:
    def __init__(self, items, continue_token=None):
        self.items = items
        self.metadata = V1ListMeta(_continue=continue_token)


class TestListCjobK8sJobs:
    """Test that list_cjob_k8s_jobs pages results and propagates API errors."""

    @patch("cjob.watcher.reconciler.k8s_client.BatchV1Api")
    def test_api_failure_propagates(self, mock_batch_cls):
        mock_api = MagicMock()
        mock_api.list_job_for_all_namespaces.side_effect = ApiException(
            status=503, reason="Service Unavailable"
        )
        mock_batch_cls.return_value = mock_api

        with pytest.raises(ApiException):
            list_cjob_k8s_jobs()

    @patch("cjob.watcher.reconciler.k8s_client.BatchV1Api")
    def test_success_returns_light_k8s_jobs(self, mock_batch_cls):
        mock_api = MagicMock()
        mock_api.list_job_for_all_namespaces.return_value = _FakeJobList(
            items=[_raw_v1job("alice", 7, "cjob-alice-7", active=1)],
        )
        mock_batch_cls.return_value = mock_api

        result = list_cjob_k8s_jobs()

        assert len(result) == 1
        light = result[0]
        assert isinstance(light, LightK8sJob)
        assert light.namespace == "alice"
        assert light.job_id == 7
        assert light.name == "cjob-alice-7"
        assert light.active == 1

    @patch("cjob.watcher.reconciler.k8s_client.BatchV1Api")
    def test_paginates_until_continue_is_empty(self, mock_batch_cls):
        mock_api = MagicMock()
        mock_api.list_job_for_all_namespaces.side_effect = [
            _FakeJobList(
                items=[_raw_v1job("alice", 1, "cjob-alice-1", active=1)],
                continue_token="token-1",
            ),
            _FakeJobList(
                items=[_raw_v1job("bob", 1, "cjob-bob-1", active=1)],
                continue_token="token-2",
            ),
            _FakeJobList(
                items=[_raw_v1job("carol", 1, "cjob-carol-1", active=1)],
                continue_token=None,
            ),
        ]
        mock_batch_cls.return_value = mock_api

        result = list_cjob_k8s_jobs(page_size=1)

        assert [(j.namespace, j.job_id) for j in result] == [
            ("alice", 1),
            ("bob", 1),
            ("carol", 1),
        ]
        # Page 1: no continue token; pages 2 and 3: continue token passed through
        calls = mock_api.list_job_for_all_namespaces.call_args_list
        assert len(calls) == 3
        assert "_continue" not in calls[0].kwargs
        assert calls[1].kwargs["_continue"] == "token-1"
        assert calls[2].kwargs["_continue"] == "token-2"
        for call in calls:
            assert call.kwargs["limit"] == 1
            assert call.kwargs["label_selector"] == "cjob.io/job-id"

    @patch("cjob.watcher.reconciler.k8s_client.BatchV1Api")
    def test_skips_jobs_with_invalid_labels(self, mock_batch_cls):
        no_labels = V1Job(metadata=V1ObjectMeta(name="cjob-unknown"), status=V1JobStatus())
        bad_job_id = V1Job(
            metadata=V1ObjectMeta(
                name="cjob-alice-x",
                labels={
                    "cjob.io/namespace": "alice",
                    "cjob.io/job-id": "not-a-number",
                },
            ),
            status=V1JobStatus(),
        )
        ok = _raw_v1job("alice", 1, "cjob-alice-1", active=1)

        mock_api = MagicMock()
        mock_api.list_job_for_all_namespaces.return_value = _FakeJobList(
            items=[no_labels, bad_job_id, ok],
        )
        mock_batch_cls.return_value = mock_api

        result = list_cjob_k8s_jobs()

        assert len(result) == 1
        assert result[0].namespace == "alice"
        assert result[0].job_id == 1


class TestLightK8sJobFromV1Job:
    """Test the V1Job → LightK8sJob extraction."""

    def test_extracts_basic_fields(self):
        v1 = _raw_v1job(
            "alice", 5, "cjob-alice-5",
            conditions=[V1JobCondition(type="Complete", status="True")],
            active=0,
            ready=0,
            succeeded=1,
            failed=0,
            completed_indexes="0",
            failed_indexes="",
        )

        light = LightK8sJob.from_v1job(v1)

        assert light is not None
        assert light.namespace == "alice"
        assert light.job_id == 5
        assert light.name == "cjob-alice-5"
        assert light.uid == _uid("cjob-alice-5")
        assert light.conditions == (
            LightJobCondition(type="Complete", status="True", reason=None),
        )
        assert light.active == 0
        assert light.ready == 0
        assert light.succeeded == 1
        assert light.completed_indexes == "0"

    def test_extracts_ready_field(self):
        """status.ready is extracted from V1JobStatus."""
        v1 = _raw_v1job(
            "alice", 1, "cjob-alice-1",
            active=3,
            ready=2,
        )

        light = LightK8sJob.from_v1job(v1)

        assert light is not None
        assert light.active == 3
        assert light.ready == 2

    def test_ready_is_none_when_missing(self):
        """status.ready falls back to None when absent (older K8s)."""
        v1 = _raw_v1job(
            "alice", 1, "cjob-alice-1",
            active=1,
        )

        light = LightK8sJob.from_v1job(v1)

        assert light is not None
        assert light.active == 1
        assert light.ready is None

    def test_returns_none_on_missing_labels(self):
        v1 = V1Job(metadata=V1ObjectMeta(name="x"), status=V1JobStatus())
        assert LightK8sJob.from_v1job(v1) is None

    def test_returns_none_on_invalid_job_id(self):
        v1 = V1Job(
            metadata=V1ObjectMeta(
                name="x",
                labels={
                    "cjob.io/namespace": "alice",
                    "cjob.io/job-id": "abc",
                },
            ),
            status=V1JobStatus(),
        )
        assert LightK8sJob.from_v1job(v1) is None


class TestRequestTimeoutWithRealClient:
    """The other tests mock the API classes, which hides a client version that
    rejects API_REQUEST_TIMEOUT."""

    @pytest.fixture
    def http_request(self, monkeypatch):
        monkeypatch.setattr("cjob.watcher.reconciler.k8s_client.CoreV1Api", CoreV1Api)
        with patch("urllib3.PoolManager.request", side_effect=CONNECTION_ERROR) as mock:
            yield mock

    def _assert_connect_timeout_only(self, http_request):
        timeout = http_request.call_args.kwargs["timeout"]
        assert (timeout.connect_timeout, timeout.read_timeout) == (3, None)

    def test_delete_job(self, http_request):
        with pytest.raises(MaxRetryError):
            _delete_k8s_job(NS, "cjob-alice-1")
        self._assert_connect_timeout_only(http_request)

    def test_list_pods(self, http_request):
        assert NamespacePodNodeResolver().get(NS, "cjob-alice-1") is None
        self._assert_connect_timeout_only(http_request)


class TestNamespacePodNodeResolver:
    """Test that the resolver caches Pods per namespace."""

    @patch("cjob.watcher.reconciler.k8s_client.CoreV1Api")
    def test_single_fetch_per_namespace(self, mock_core_cls):
        mock_api = MagicMock()
        mock_api.list_namespaced_pod.return_value = MagicMock(items=[
            _make_pod("cjob-alice-1", None, node="node-1"),
            _make_pod("cjob-alice-2", None, node="node-2"),
        ])
        mock_core_cls.return_value = mock_api

        resolver = NamespacePodNodeResolver()

        assert resolver.resolve("alice", _uid("cjob-alice-1")) == ["node-1"]
        assert resolver.resolve("alice", _uid("cjob-alice-2")) == ["node-2"]
        # A second resolve for an already-cached namespace should not re-fetch
        assert resolver.resolve("alice", _uid("cjob-alice-1")) == ["node-1"]

        assert mock_api.list_namespaced_pod.call_count == 1
        call = mock_api.list_namespaced_pod.call_args
        assert call.kwargs == {
            "namespace": "alice",
            "label_selector": "job-name",
            "_request_timeout": API_REQUEST_TIMEOUT,
        }

    @patch("cjob.watcher.reconciler.k8s_client.CoreV1Api")
    def test_api_failure_returns_empty(self, mock_core_cls):
        mock_api = MagicMock()
        mock_api.list_namespaced_pod.side_effect = ApiException(
            status=500, reason="boom"
        )
        mock_core_cls.return_value = mock_api

        resolver = NamespacePodNodeResolver()
        assert resolver.resolve("alice", _uid("cjob-alice-1")) == []
        # Cached negative result: a second lookup should not retry
        assert resolver.resolve("alice", _uid("cjob-alice-2")) == []
        assert mock_api.list_namespaced_pod.call_count == 1

    @patch("cjob.watcher.reconciler.k8s_client.CoreV1Api")
    def test_unknown_job_uid_returns_empty(self, mock_core_cls):
        mock_api = MagicMock()
        mock_api.list_namespaced_pod.return_value = MagicMock(
            items=[_make_pod("cjob-alice-1", None)]
        )
        mock_core_cls.return_value = mock_api

        resolver = NamespacePodNodeResolver()
        assert resolver.resolve("alice", _uid("cjob-alice-999")) == []

    def test_image_pull_failures_share_the_cached_fetch(self, core_v1_api):
        core_v1_api.list_namespaced_pod.return_value.items = [
            _make_pod("cjob-alice-1", "ErrImagePull"),
            _make_pod("cjob-alice-2", None),
        ]

        resolver = NamespacePodNodeResolver()

        assert resolver.resolve(NS, _uid("cjob-alice-1")) == ["node-1"]
        (failure,) = resolver.get(NS, _uid("cjob-alice-1")).image_pull_failures
        assert (failure.reason, failure.image) == ("ErrImagePull", BAD_IMAGE)
        assert resolver.get(NS, _uid("cjob-alice-2")).image_pull_failures == []
        assert core_v1_api.list_namespaced_pod.call_count == 1

    def test_pods_of_earlier_job_are_kept_apart(self, core_v1_api):
        core_v1_api.list_namespaced_pod.return_value.items = [
            _make_pod("cjob-alice-1", None, node="node-old", **EARLIER),
            _make_pod("cjob-alice-1", None, node="node-new"),
        ]

        resolver = NamespacePodNodeResolver()

        assert resolver.resolve(NS, _uid("cjob-alice-1")) == ["node-new"]

    @pytest.mark.parametrize("error", POD_FETCH_ERRORS)
    def test_fetch_failure_is_distinguished_from_no_pods(self, core_v1_api, error):
        core_v1_api.list_namespaced_pod.side_effect = error

        resolver = NamespacePodNodeResolver()

        assert resolver.get(NS, _uid("cjob-alice-1")) is None
        assert resolver.resolve(NS, _uid("cjob-alice-1")) == []
        assert core_v1_api.list_namespaced_pod.call_count == 1

    @pytest.mark.parametrize("error, other_namespace_fetched", [
        (ApiException(status=403), True),
        (CONNECTION_ERROR, False),
    ])
    def test_connection_error_stops_further_fetches(
        self, core_v1_api, error, other_namespace_fetched
    ):
        """Only a connection error is expected to hit every namespace."""
        list_pods = core_v1_api.list_namespaced_pod
        resolver = NamespacePodNodeResolver()
        resolver.get("fetched-before", _uid("cjob-1"))
        list_pods.reset_mock()

        list_pods.side_effect = error
        assert resolver.get(NS, _uid("cjob-1")) is None
        list_pods.side_effect = None

        assert (resolver.get("bob", _uid("cjob-1")) is not None) == other_namespace_fetched
        assert list_pods.call_count == 1 + other_namespace_fetched
        # Results fetched before the error stay available.
        assert resolver.get("fetched-before", _uid("cjob-1")) is not None


# ── Prometheus metrics ──


@patch.object(NamespacePodNodeResolver, "resolve", return_value=[])
@patch("cjob.watcher.reconciler._delete_k8s_job")
class TestMetrics:
    def test_succeeded_increments_completed_counter(self, mock_delete, mock_fetch_nodes, db_session):
        _insert_job(db_session, 1, status="RUNNING")
        k8s_jobs = [
            _make_k8s_job(NS, 1, "cjob-alice-1",
                          conditions=[V1JobCondition(type="Complete", status="True")])
        ]
        before = JOBS_COMPLETED_TOTAL.labels(status="succeeded")._value.get()
        reconcile_cycle(db_session, k8s_jobs)
        assert JOBS_COMPLETED_TOTAL.labels(status="succeeded")._value.get() - before == 1

    def test_failed_increments_completed_counter(self, mock_delete, mock_fetch_nodes, db_session):
        _insert_job(db_session, 1, status="RUNNING")
        k8s_jobs = [
            _make_k8s_job(NS, 1, "cjob-alice-1",
                          conditions=[V1JobCondition(type="Failed", status="True")])
        ]
        before = JOBS_COMPLETED_TOTAL.labels(status="failed")._value.get()
        reconcile_cycle(db_session, k8s_jobs)
        assert JOBS_COMPLETED_TOTAL.labels(status="failed")._value.get() - before == 1

    def test_disappeared_job_increments_failed_counter(self, mock_delete, mock_fetch_nodes, db_session):
        _insert_job(db_session, 1, status="RUNNING")
        before = JOBS_COMPLETED_TOTAL.labels(status="failed")._value.get()
        reconcile_cycle(db_session, [])
        assert JOBS_COMPLETED_TOTAL.labels(status="failed")._value.get() - before == 1


@patch.object(NamespacePodNodeResolver, "resolve", return_value=[])
@patch("cjob.watcher.reconciler._delete_k8s_job")
class TestTimeLimitEnforcement:
    """Test Step 9: RUNNING jobs past started_at + time_limit are terminated."""

    @staticmethod
    def _ago(**kwargs):
        return datetime.now(timezone.utc) - timedelta(**kwargs)

    def test_over_limit_job_marked_failed(self, mock_delete, mock_resolve, db_session):
        _insert_job(db_session, 1, status="RUNNING", time_limit_seconds=3600,
                    started_at=self._ago(hours=2), k8s_job_name="cjob-alice-1")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"
        assert job.last_error == "time limit exceeded"
        assert job.finished_at is not None

    def test_over_limit_job_deletes_k8s_job(self, mock_delete, mock_resolve, db_session):
        _insert_job(db_session, 1, status="RUNNING", time_limit_seconds=3600,
                    started_at=self._ago(hours=2), k8s_job_name="cjob-alice-1")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        mock_delete.assert_called_once_with(NS, "cjob-alice-1")

    def test_over_limit_job_records_event(self, mock_delete, mock_resolve, db_session):
        _insert_job(db_session, 1, status="RUNNING", time_limit_seconds=3600,
                    started_at=self._ago(hours=2), k8s_job_name="cjob-alice-1")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        events = db_session.query(JobEvent).filter_by(namespace=NS, job_id=1).all()
        assert [e.event_type for e in events] == ["FAILED"]

    def test_over_limit_job_increments_failed_counter(self, mock_delete, mock_resolve, db_session):
        _insert_job(db_session, 1, status="RUNNING", time_limit_seconds=3600,
                    started_at=self._ago(hours=2), k8s_job_name="cjob-alice-1")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        before = JOBS_COMPLETED_TOTAL.labels(status="failed")._value.get()
        reconcile_cycle(db_session, k8s_jobs)
        assert JOBS_COMPLETED_TOTAL.labels(status="failed")._value.get() - before == 1

    def test_over_limit_job_does_not_record_usage_again(self, mock_delete, mock_resolve, db_session):
        """Usage was already added on the RUNNING transition (watcher.md §3 Step 9)."""
        _insert_job(db_session, 1, status="RUNNING", time_limit_seconds=3600,
                    started_at=self._ago(hours=2), k8s_job_name="cjob-alice-1")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        assert db_session.query(NamespaceDailyUsage).all() == []

    def test_within_limit_job_untouched(self, mock_delete, mock_resolve, db_session):
        _insert_job(db_session, 1, status="RUNNING", time_limit_seconds=3600,
                    started_at=self._ago(minutes=10), k8s_job_name="cjob-alice-1")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "RUNNING"
        assert job.finished_at is None
        mock_delete.assert_not_called()

    def test_naive_started_at_treated_as_utc(self, mock_delete, mock_resolve, db_session):
        """SQLite returns naive timestamps; they must be read as UTC, not local time."""
        _insert_job(db_session, 1, status="RUNNING", time_limit_seconds=3600,
                    started_at=datetime.now(timezone.utc).replace(tzinfo=None),
                    k8s_job_name="cjob-alice-1")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "RUNNING"

    def test_delete_failure_keeps_job_running(self, mock_delete, mock_resolve, db_session):
        """DB is only updated once the K8s Job is confirmed gone."""
        mock_delete.return_value = False
        _insert_job(db_session, 1, status="RUNNING", time_limit_seconds=3600,
                    started_at=self._ago(hours=2), k8s_job_name="cjob-alice-1")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "RUNNING"
        assert job.last_error is None
        assert db_session.query(JobEvent).filter_by(namespace=NS, job_id=1).all() == []

    def test_started_at_null_not_targeted(self, mock_delete, mock_resolve, db_session):
        _insert_job(db_session, 1, status="RUNNING", time_limit_seconds=1,
                    started_at=None, k8s_job_name="cjob-alice-1")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "RUNNING"
        mock_delete.assert_not_called()

    def test_terminal_job_not_targeted(self, mock_delete, mock_resolve, db_session):
        _insert_job(db_session, 1, status="SUCCEEDED", time_limit_seconds=3600,
                    started_at=self._ago(hours=2), k8s_job_name="cjob-alice-1")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1",
                                  conditions=[V1JobCondition(type="Complete", status="True")])]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "SUCCEEDED"
        assert job.last_error is None

    def test_job_completed_in_same_cycle_not_killed(self, mock_delete, mock_resolve, db_session):
        """Step 9 runs after the status sync, so a job that finished wins."""
        _insert_job(db_session, 1, status="RUNNING", time_limit_seconds=3600,
                    started_at=self._ago(hours=2), k8s_job_name="cjob-alice-1")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1",
                                  conditions=[V1JobCondition(type="Complete", status="True")])]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "SUCCEEDED"
        assert job.last_error is None
        mock_delete.assert_not_called()

    def test_job_starting_this_cycle_not_killed(self, mock_delete, mock_resolve, db_session):
        """started_at is set in this very cycle, so the deadline is far away."""
        _insert_job(db_session, 1, status="DISPATCHED", time_limit_seconds=3600,
                    k8s_job_name="cjob-alice-1")
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "RUNNING"
        mock_delete.assert_not_called()

    def test_falls_back_to_observed_k8s_job_name(self, mock_delete, mock_resolve, db_session):
        _insert_job(db_session, 1, status="RUNNING", time_limit_seconds=3600,
                    started_at=self._ago(hours=2), k8s_job_name=None)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        mock_delete.assert_called_once_with(NS, "cjob-alice-1")
        assert db_session.get(Job, (NS, 1)).status == "FAILED"

    def test_unknown_k8s_job_name_skipped(self, mock_delete, mock_resolve, db_session):
        _insert_job(db_session, 1, status="RUNNING", time_limit_seconds=3600,
                    started_at=self._ago(hours=2), k8s_job_name=None)
        k8s_jobs = [_make_k8s_job(NS, 1, "", active=1)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "RUNNING"
        mock_delete.assert_not_called()

    def test_sweep_job_enforced(self, mock_delete, mock_resolve, db_session):
        """One time limit applies to the whole sweep, measured from started_at."""
        _insert_job(db_session, 1, status="RUNNING", time_limit_seconds=3600,
                    started_at=self._ago(hours=2), k8s_job_name="cjob-alice-1",
                    completions=10, parallelism=5)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=5)]

        reconcile_cycle(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"
        assert job.last_error == "time limit exceeded"
        mock_delete.assert_called_once_with(NS, "cjob-alice-1")

    def test_only_over_limit_job_affected(self, mock_delete, mock_resolve, db_session):
        _insert_job(db_session, 1, status="RUNNING", time_limit_seconds=3600,
                    started_at=self._ago(hours=2), k8s_job_name="cjob-alice-1")
        _insert_job(db_session, 2, status="RUNNING", time_limit_seconds=86400,
                    started_at=self._ago(hours=2), k8s_job_name="cjob-alice-2")
        k8s_jobs = [
            _make_k8s_job(NS, 1, "cjob-alice-1", active=1),
            _make_k8s_job(NS, 2, "cjob-alice-2", active=1),
        ]

        reconcile_cycle(db_session, k8s_jobs)

        assert db_session.get(Job, (NS, 1)).status == "FAILED"
        assert db_session.get(Job, (NS, 2)).status == "RUNNING"
        mock_delete.assert_called_once_with(NS, "cjob-alice-1")


@patch.object(NamespacePodNodeResolver, "resolve", return_value=[])
@patch("cjob.watcher.reconciler._delete_k8s_job")
class TestDispatchStallGuard:
    """Test Step 10: DISPATCHED jobs that never start are requeued.

    See watcher.md §3 Step 10. The K8s Job is deleted and the job goes back to
    QUEUED with an exponential backoff in ``retry_after``.
    """

    TIMEOUT = 1800
    BACKOFF_MAX = 7200

    @staticmethod
    def _ago(**kwargs):
        return datetime.now(timezone.utc) - timedelta(**kwargs)

    def _run(self, session, k8s_jobs, **overrides):
        kwargs = dict(
            dispatch_timeout_sec=self.TIMEOUT,
            dispatch_backoff_max_sec=self.BACKOFF_MAX,
        )
        kwargs.update(overrides)
        reconcile_cycle(session, k8s_jobs, **kwargs)

    def _stalled(self, session, job_id=1, **kwargs):
        defaults = dict(
            status="DISPATCHED",
            dispatched_at=self._ago(hours=2),
            k8s_job_name=f"cjob-alice-{job_id}",
        )
        defaults.update(kwargs)
        return _insert_job(session, job_id, **defaults)

    def test_stalled_job_requeued(self, mock_delete, mock_resolve, db_session):
        self._stalled(db_session)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        self._run(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "QUEUED"
        assert job.unschedulable_count == 1
        assert job.retry_after is not None
        assert job.finished_at is None

    def test_stalled_job_deletes_k8s_job(self, mock_delete, mock_resolve, db_session):
        self._stalled(db_session)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        self._run(db_session, k8s_jobs)

        mock_delete.assert_called_once_with(NS, "cjob-alice-1")

    def test_stalled_job_records_event_with_payload(
        self, mock_delete, mock_resolve, db_session
    ):
        self._stalled(db_session)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        self._run(db_session, k8s_jobs)

        events = db_session.query(JobEvent).filter_by(namespace=NS, job_id=1).all()
        assert [e.event_type for e in events] == ["UNSCHEDULABLE"]
        payload = events[0].payload_json
        assert payload["attempt"] == 1
        assert payload["backoff_sec"] == self.TIMEOUT
        assert payload["waited_sec"] >= self.TIMEOUT

    def test_stalled_job_increments_counter(self, mock_delete, mock_resolve, db_session):
        self._stalled(db_session)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        before = JOBS_UNSCHEDULABLE_REQUEUED_TOTAL._value.get()
        self._run(db_session, k8s_jobs)
        assert JOBS_UNSCHEDULABLE_REQUEUED_TOTAL._value.get() - before == 1

    def test_backoff_is_first_timeout_on_first_requeue(
        self, mock_delete, mock_resolve, db_session
    ):
        self._stalled(db_session)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        before = datetime.now(timezone.utc)
        self._run(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        delay = (_as_utc(job.retry_after) - before).total_seconds()
        assert self.TIMEOUT - 5 <= delay <= self.TIMEOUT + 5

    def test_backoff_doubles_on_second_requeue(
        self, mock_delete, mock_resolve, db_session
    ):
        self._stalled(db_session, unschedulable_count=1)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        before = datetime.now(timezone.utc)
        self._run(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.unschedulable_count == 2
        delay = (_as_utc(job.retry_after) - before).total_seconds()
        assert 2 * self.TIMEOUT - 5 <= delay <= 2 * self.TIMEOUT + 5

    def test_backoff_capped_at_max(self, mock_delete, mock_resolve, db_session):
        # attempt 4 => 1800 * 2^3 = 14400, capped to BACKOFF_MAX (7200)
        self._stalled(db_session, unschedulable_count=3)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        before = datetime.now(timezone.utc)
        self._run(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.unschedulable_count == 4
        delay = (_as_utc(job.retry_after) - before).total_seconds()
        assert self.BACKOFF_MAX - 5 <= delay <= self.BACKOFF_MAX + 5

    def test_backoff_capped_for_very_large_attempt_count(
        self, mock_delete, mock_resolve, db_session
    ):
        """The exponent is clamped so the doubling cannot build a huge int."""
        self._stalled(db_session, unschedulable_count=10_000)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        before = datetime.now(timezone.utc)
        self._run(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        delay = (_as_utc(job.retry_after) - before).total_seconds()
        assert self.BACKOFF_MAX - 5 <= delay <= self.BACKOFF_MAX + 5

    def test_retry_count_not_incremented(self, mock_delete, mock_resolve, db_session):
        """Cluster-side stalls must not consume the dispatch retry budget."""
        self._stalled(db_session, retry_count=2)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        self._run(db_session, k8s_jobs)

        assert db_session.get(Job, (NS, 1)).retry_count == 2

    def test_usage_not_recorded(self, mock_delete, mock_resolve, db_session):
        """The job never ran, so nothing is charged to namespace_daily_usage."""
        self._stalled(db_session)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        self._run(db_session, k8s_jobs)

        assert db_session.query(NamespaceDailyUsage).all() == []

    def test_within_timeout_untouched(self, mock_delete, mock_resolve, db_session):
        self._stalled(db_session, dispatched_at=self._ago(minutes=5))
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        self._run(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "DISPATCHED"
        assert job.unschedulable_count == 0
        assert job.retry_after is None
        mock_delete.assert_not_called()

    def test_null_dispatched_at_not_targeted(self, mock_delete, mock_resolve, db_session):
        self._stalled(db_session, dispatched_at=None)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        self._run(db_session, k8s_jobs)

        assert db_session.get(Job, (NS, 1)).status == "DISPATCHED"
        mock_delete.assert_not_called()

    def test_missing_k8s_job_left_to_disappearance_check(
        self, mock_delete, mock_resolve, db_session
    ):
        """A DISPATCHED job with no K8s Job belongs to Step 8, not Step 10."""
        self._stalled(db_session)

        self._run(db_session, [])

        job = db_session.get(Job, (NS, 1))
        assert job.status == "FAILED"
        assert job.last_error == "K8s Job not found (TTL expired or manually deleted)"
        assert job.unschedulable_count == 0

    def test_delete_failure_keeps_job_dispatched(
        self, mock_delete, mock_resolve, db_session
    ):
        """DB is only updated once the K8s Job is confirmed gone."""
        mock_delete.return_value = False
        self._stalled(db_session)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        self._run(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "DISPATCHED"
        assert job.unschedulable_count == 0
        assert job.retry_after is None
        assert db_session.query(JobEvent).filter_by(namespace=NS, job_id=1).all() == []

    def test_k8s_job_name_falls_back_to_observed_job(
        self, mock_delete, mock_resolve, db_session
    ):
        self._stalled(db_session, k8s_job_name=None)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        self._run(db_session, k8s_jobs)

        mock_delete.assert_called_once_with(NS, "cjob-alice-1")
        assert db_session.get(Job, (NS, 1)).status == "QUEUED"

    def test_running_transition_this_cycle_protected(
        self, mock_delete, mock_resolve, db_session
    ):
        """A job that reached RUNNING in this cycle must not be requeued."""
        self._stalled(db_session)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=1)]

        self._run(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "RUNNING"
        assert job.unschedulable_count == 0
        mock_delete.assert_not_called()

    def test_completed_this_cycle_protected(self, mock_delete, mock_resolve, db_session):
        """Jobs that finished within one scan cycle go DISPATCHED -> SUCCEEDED."""
        self._stalled(db_session)
        k8s_jobs = [
            _make_k8s_job(
                NS, 1, "cjob-alice-1",
                conditions=[V1JobCondition(type="Complete", status="True")],
            )
        ]

        self._run(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "SUCCEEDED"
        assert job.unschedulable_count == 0

    def test_running_job_not_targeted(self, mock_delete, mock_resolve, db_session):
        self._stalled(
            db_session, status="RUNNING", started_at=self._ago(minutes=1)
        )
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=1)]

        self._run(db_session, k8s_jobs)

        job = db_session.get(Job, (NS, 1))
        assert job.status == "RUNNING"
        assert job.unschedulable_count == 0
        mock_delete.assert_not_called()

    def test_zero_timeout_disables_guard(self, mock_delete, mock_resolve, db_session):
        self._stalled(db_session)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        self._run(db_session, k8s_jobs, dispatch_timeout_sec=0)

        assert db_session.get(Job, (NS, 1)).status == "DISPATCHED"
        mock_delete.assert_not_called()

    def test_naive_dispatched_at_treated_as_utc(
        self, mock_delete, mock_resolve, db_session
    ):
        """SQLite returns naive timestamps; they must be read as UTC."""
        self._stalled(
            db_session,
            dispatched_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None)]

        self._run(db_session, k8s_jobs)

        assert db_session.get(Job, (NS, 1)).status == "DISPATCHED"
        mock_delete.assert_not_called()

    def test_only_stalled_job_affected(self, mock_delete, mock_resolve, db_session):
        self._stalled(db_session, job_id=1)
        self._stalled(db_session, job_id=2, dispatched_at=self._ago(minutes=5))
        k8s_jobs = [
            _make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=None),
            _make_k8s_job(NS, 2, "cjob-alice-2", active=1, ready=None),
        ]

        self._run(db_session, k8s_jobs)

        assert db_session.get(Job, (NS, 1)).status == "QUEUED"
        assert db_session.get(Job, (NS, 2)).status == "DISPATCHED"
        mock_delete.assert_called_once_with(NS, "cjob-alice-1")


# ── Step 11: image pull failures ──


BAD_IMAGE = "registry/cjob-cuda:9.9.9"


def _make_pod(job_name, reason, *, scheduled_ago=timedelta(0), ready=False,
              node="node-1", **metadata):
    """Build a Pod placed ``scheduled_ago`` ago and waiting with ``reason``.

    ``reason=None`` is a running container; ``scheduled_ago=None`` leaves out
    the PodScheduled condition.
    """
    now = datetime.now(timezone.utc)
    conditions = []
    if scheduled_ago is not None:
        conditions.append(V1PodCondition(
            type="PodScheduled", status="True",
            last_transition_time=now - scheduled_ago,
        ))
    if ready:
        conditions.append(V1PodCondition(type="Ready", status="True"))
    waiting = V1ContainerStateWaiting(reason=reason) if reason else None
    return V1Pod(
        metadata=_pod_metadata(job_name, **metadata),
        spec=V1PodSpec(containers=[], node_name=node),
        status=V1PodStatus(
            conditions=conditions,
            container_statuses=[V1ContainerStatus(
                name="worker", image=BAD_IMAGE, image_id="", ready=False,
                restart_count=0, state=V1ContainerState(waiting=waiting),
            )],
        ),
    )


@patch("cjob.watcher.reconciler._delete_k8s_job", return_value=True)
class TestImagePullFailure:
    """Test Step 11 and its interaction with the stall guard (Step 10)."""

    DISPATCH_TIMEOUT = 1800
    PULL_TIMEOUT = 600
    OVER = timedelta(seconds=610)
    UNDER = timedelta(seconds=590)
    RETRYABLE = [
        "ErrImagePull",
        "ImagePullBackOff",
        "RegistryUnavailable",
        "SignatureValidationFailed",
    ]

    def _run(self, session, k8s_jobs=None, **overrides):
        kwargs = dict(
            dispatch_timeout_sec=self.DISPATCH_TIMEOUT,
            image_pull_timeout_sec=self.PULL_TIMEOUT,
        )
        kwargs.update(overrides)
        if k8s_jobs is None:
            k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=0)]
        reconcile_cycle(session, k8s_jobs, **kwargs)
        session.expire_all()
        return session.get(Job, (NS, 1))

    @staticmethod
    def _dispatched(session, job_id=1, ago=timedelta(minutes=15), **kwargs):
        defaults = dict(
            status="DISPATCHED",
            dispatched_at=datetime.now(timezone.utc) - ago,
            k8s_job_name=f"cjob-alice-{job_id}",
        )
        defaults.update(kwargs)
        return _insert_job(session, job_id, **defaults)

    @staticmethod
    def _pods(core_v1_api, *pods):
        core_v1_api.list_namespaced_pod.return_value.items = list(pods)

    # -- Judgment per reason --

    def test_invalid_image_name_fails_at_once(self, mock_delete, core_v1_api, db_session):
        self._dispatched(db_session)
        self._pods(core_v1_api, _make_pod("cjob-alice-1", "InvalidImageName"))
        failed = JOBS_COMPLETED_TOTAL.labels(status="failed")
        before = failed._value.get()

        job = self._run(db_session)

        assert job.status == "FAILED"
        assert job.last_error == (
            f"image pull failed: InvalidImageName (image: {BAD_IMAGE})"
        )
        assert job.finished_at is not None
        assert job.started_at is None
        mock_delete.assert_called_once_with(NS, "cjob-alice-1")
        events = db_session.query(JobEvent).filter_by(namespace=NS, job_id=1).all()
        assert [e.event_type for e in events] == ["FAILED"]
        assert failed._value.get() - before == 1

    @pytest.mark.parametrize("reason", RETRYABLE)
    def test_retryable_reason_fails_after_threshold(
        self, mock_delete, core_v1_api, db_session, reason
    ):
        self._dispatched(db_session)
        self._pods(core_v1_api, _make_pod("cjob-alice-1", reason, scheduled_ago=self.OVER))

        job = self._run(db_session)

        assert job.status == "FAILED"
        assert job.last_error == f"image pull failed: {reason} (image: {BAD_IMAGE})"

    @pytest.mark.parametrize("reason", RETRYABLE)
    def test_retryable_reason_is_tolerated_before_threshold(
        self, mock_delete, core_v1_api, db_session, reason
    ):
        self._dispatched(db_session)
        self._pods(core_v1_api, _make_pod("cjob-alice-1", reason, scheduled_ago=self.UNDER))

        assert self._run(db_session).status == "DISPATCHED"
        mock_delete.assert_not_called()

    @pytest.mark.parametrize("reason", ["ContainerCreating", None])
    def test_other_states_are_ignored(self, mock_delete, core_v1_api, db_session, reason):
        self._dispatched(db_session)
        self._pods(core_v1_api, _make_pod("cjob-alice-1", reason, scheduled_ago=self.OVER))

        assert self._run(db_session).status == "DISPATCHED"
        mock_delete.assert_not_called()

    def test_pod_of_earlier_job_is_ignored(self, mock_delete, core_v1_api, db_session):
        """It has the same job-name label."""
        self._dispatched(db_session)
        self._pods(
            core_v1_api,
            _make_pod("cjob-alice-1", "InvalidImageName", **EARLIER),
        )

        assert self._run(db_session).status == "DISPATCHED"
        mock_delete.assert_not_called()

    def test_terminating_pod_is_ignored(self, mock_delete, core_v1_api, db_session):
        """Another task of the sweep may still be pulling the image normally."""
        self._dispatched(db_session, completions=3, parallelism=1)
        self._pods(
            core_v1_api,
            _make_pod("cjob-alice-1", "ErrImagePull", scheduled_ago=self.OVER,
                      terminating=True),
            _make_pod("cjob-alice-1", "ContainerCreating"),
        )
        k8s_jobs = [_make_sweep_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=0)]

        assert self._run(db_session, k8s_jobs).status == "DISPATCHED"
        mock_delete.assert_not_called()

    def test_delete_failure_keeps_dispatched(self, mock_delete, core_v1_api, db_session):
        """The stall guard must not requeue the job in the same cycle either."""
        mock_delete.return_value = False
        self._dispatched(db_session, ago=timedelta(hours=2))
        self._pods(core_v1_api, _make_pod("cjob-alice-1", "InvalidImageName"))

        job = self._run(db_session)

        assert job.status == "DISPATCHED"
        assert job.last_error is None
        mock_delete.assert_called_once_with(NS, "cjob-alice-1")

    # -- Which jobs are inspected --

    def test_sweep_fails_when_any_pod_fails(self, mock_delete, core_v1_api, db_session):
        self._dispatched(db_session, completions=3, parallelism=2)
        self._pods(
            core_v1_api,
            _make_pod("cjob-alice-1", "ContainerCreating", scheduled_ago=self.OVER),
            _make_pod("cjob-alice-1", "ErrImagePull", scheduled_ago=self.OVER),
        )
        k8s_jobs = [_make_sweep_k8s_job(NS, 1, "cjob-alice-1", active=2, ready=0)]

        assert self._run(db_session, k8s_jobs).status == "FAILED"

    @pytest.mark.parametrize("status", ["DISPATCHED", "RUNNING"])
    def test_sweep_with_a_running_pod_is_not_inspected(
        self, mock_delete, core_v1_api, db_session, status
    ):
        self._dispatched(
            db_session, status=status, completions=3, parallelism=2,
            started_at=datetime.now(timezone.utc) if status == "RUNNING" else None,
        )
        self._pods(
            core_v1_api,
            _make_pod("cjob-alice-1", "ErrImagePull", scheduled_ago=self.OVER),
        )
        k8s_jobs = [_make_sweep_k8s_job(NS, 1, "cjob-alice-1", active=2, ready=1)]

        assert self._run(db_session, k8s_jobs).status == "RUNNING"
        mock_delete.assert_not_called()

    @pytest.mark.parametrize("counts", [{"succeeded": 1}, {"failed": 1}])
    def test_sweep_with_a_finished_task_is_not_inspected(
        self, mock_delete, core_v1_api, db_session, counts
    ):
        """The status sync makes it RUNNING: the image name must be correct."""
        self._dispatched(db_session, completions=3, parallelism=2)
        self._pods(
            core_v1_api,
            _make_pod("cjob-alice-1", "ErrImagePull", scheduled_ago=self.OVER),
        )
        k8s_jobs = [
            _make_sweep_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=0, **counts)
        ]

        assert self._run(db_session, k8s_jobs).status == "RUNNING"
        mock_delete.assert_not_called()

    @pytest.mark.parametrize("ago", [timedelta(minutes=15), timedelta(hours=2)])
    def test_pod_started_after_job_list_protects_the_sweep(
        self, mock_delete, core_v1_api, db_session, ago
    ):
        """Neither Step 11 nor the stall guard may act on the stale ready count."""
        self._dispatched(db_session, ago=ago, completions=3, parallelism=2)
        self._pods(
            core_v1_api,
            _make_pod("cjob-alice-1", None, ready=True),
            _make_pod("cjob-alice-1", "ImagePullBackOff", scheduled_ago=self.OVER),
        )
        k8s_jobs = [_make_sweep_k8s_job(NS, 1, "cjob-alice-1", active=2, ready=0)]

        assert self._run(db_session, k8s_jobs).status == "DISPATCHED"
        mock_delete.assert_not_called()

    def test_ready_pod_of_earlier_job_does_not_protect_the_job(
        self, mock_delete, core_v1_api, db_session
    ):
        self._dispatched(db_session)
        self._pods(
            core_v1_api,
            _make_pod("cjob-alice-1", None, ready=True, **EARLIER),
            _make_pod("cjob-alice-1", "ErrImagePull", scheduled_ago=self.OVER),
        )

        assert self._run(db_session).status == "FAILED"

    def test_pods_are_not_fetched_without_active_pods(
        self, mock_delete, core_v1_api, db_session
    ):
        self._dispatched(db_session)
        k8s_jobs = [_make_k8s_job(NS, 1, "cjob-alice-1", active=0, ready=0)]

        assert self._run(db_session, k8s_jobs).status == "DISPATCHED"
        core_v1_api.list_namespaced_pod.assert_not_called()

    # -- Resource usage --

    def test_no_usage_when_nothing_ran(self, mock_delete, core_v1_api, db_session):
        self._dispatched(db_session, completions=3, parallelism=2)
        self._pods(core_v1_api, _make_pod("cjob-alice-1", "InvalidImageName"))
        k8s_jobs = [_make_sweep_k8s_job(NS, 1, "cjob-alice-1", active=2, ready=0)]

        assert self._run(db_session, k8s_jobs).status == "FAILED"
        assert db_session.query(NamespaceDailyUsage).count() == 0

    # -- Interaction with the stall guard --

    def test_stall_guard_waits_for_pull_threshold(
        self, mock_delete, core_v1_api, db_session
    ):
        """Placed late: dispatch timeout passes before the pull threshold."""
        self._dispatched(db_session, ago=timedelta(minutes=35))
        self._pods(
            core_v1_api,
            _make_pod("cjob-alice-1", "ImagePullBackOff", scheduled_ago=self.UNDER),
        )
        assert self._run(db_session).status == "DISPATCHED"
        mock_delete.assert_not_called()

        self._pods(
            core_v1_api,
            _make_pod("cjob-alice-1", "ImagePullBackOff", scheduled_ago=self.OVER),
        )
        assert self._run(db_session).status == "FAILED"

    def test_unknown_placement_time_leaves_job_to_stall_guard(
        self, mock_delete, core_v1_api, db_session
    ):
        self._dispatched(db_session, ago=timedelta(minutes=35))
        self._pods(
            core_v1_api, _make_pod("cjob-alice-1", "ErrImagePull", scheduled_ago=None)
        )

        assert self._run(db_session).status == "QUEUED"

    @pytest.mark.parametrize("minutes, status", [(39, "DISPATCHED"), (41, "QUEUED")])
    def test_fetch_failure_defers_requeue_up_to_limit(
        self, mock_delete, core_v1_api, db_session, minutes, status
    ):
        self._dispatched(db_session, ago=timedelta(minutes=minutes))
        core_v1_api.list_namespaced_pod.side_effect = ApiException(status=503)

        assert self._run(db_session).status == status

    def test_fetch_failure_does_not_defer_job_without_pods(
        self, mock_delete, core_v1_api, db_session
    ):
        self._dispatched(db_session, ago=timedelta(minutes=31))
        self._dispatched(db_session, job_id=2, ago=timedelta(minutes=31))
        core_v1_api.list_namespaced_pod.side_effect = ApiException(status=503)
        k8s_jobs = [
            _make_k8s_job(NS, 1, "cjob-alice-1", active=0, ready=0),
            _make_k8s_job(NS, 2, "cjob-alice-2", active=1, ready=0),
        ]

        assert self._run(db_session, k8s_jobs).status == "QUEUED"
        assert db_session.get(Job, (NS, 2)).status == "DISPATCHED"

    # -- Disabled by a threshold of 0 or less --

    @pytest.mark.parametrize("timeout", [0, -1])
    def test_disabled_threshold_leaves_job_to_stall_guard(
        self, mock_delete, core_v1_api, db_session, timeout
    ):
        self._dispatched(db_session, ago=timedelta(minutes=29))
        self._pods(
            core_v1_api,
            _make_pod("cjob-alice-1", "ErrImagePull", scheduled_ago=self.OVER),
        )
        job = self._run(db_session, image_pull_timeout_sec=timeout)
        assert job.status == "DISPATCHED"

        job.dispatched_at = datetime.now(timezone.utc) - timedelta(minutes=31)
        assert self._run(db_session, image_pull_timeout_sec=timeout).status == "QUEUED"

    @pytest.mark.parametrize("offset, status", [(-30, "DISPATCHED"), (5, "QUEUED")])
    def test_disabled_threshold_does_not_shift_requeue_on_fetch_failure(
        self, mock_delete, core_v1_api, db_session, offset, status
    ):
        self._dispatched(
            db_session, ago=timedelta(seconds=self.DISPATCH_TIMEOUT + offset)
        )
        core_v1_api.list_namespaced_pod.side_effect = ApiException(status=503)

        assert self._run(db_session, image_pull_timeout_sec=-60).status == status

    def test_invalid_image_name_fails_even_when_disabled(
        self, mock_delete, core_v1_api, db_session
    ):
        self._dispatched(db_session)
        self._pods(core_v1_api, _make_pod("cjob-alice-1", "InvalidImageName"))

        assert self._run(db_session, image_pull_timeout_sec=0).status == "FAILED"


# ── Jobs that failed without starting ──

# Pod statuses observed on a real cluster (kubelet with containerd), reduced to
# the fields that matter.
REJECTED = {
    "phase": "Failed",
    "reason": "OutOfcpu",
    "message": "Pod was rejected: Node didn't have enough resource: cpu",
}


def _with_container(container_state, phase="Failed"):
    return {
        "phase": phase,
        "containerStatuses": [{
            "name": "worker", "image": "test:1.0", "imageID": "", "ready": False,
            "restartCount": 0, "state": container_state,
        }],
    }


def _exited(started_at, reason="Error", exit_code=1, message=None):
    return _with_container({"terminated": {
        "exitCode": exit_code, "reason": reason, "startedAt": started_at,
        "message": message,
    }})


START_ERROR = _exited("1970-01-01T00:00:00Z", "StartError", 128)
START_ERROR_MESSAGE = "container failed to start: StartError (image: test:1.0)"
RAN = _exited("2026-12-26T11:04:25Z")
RUNNING = _with_container(
    {"running": {"startedAt": "2026-12-26T11:04:25Z"}}, phase="Running"
)
READY = RUNNING | {"conditions": [{"type": "Ready", "status": "True"}]}
STATUS_UNKNOWN = _exited(None, "ContainerStatusUnknown", 137)
# The control plane can fail the Pod of a lost node, leaving a stale status.
STALE_WAITING = _with_container({"waiting": {"reason": "ContainerCreating"}})
CREATING = STALE_WAITING | {"phase": "Pending"}


def _pod_from_status(status, **metadata):
    """Build a Pod whose status goes through the client's own JSON parsing."""
    return V1Pod(
        metadata=_pod_metadata("cjob-alice-1", **metadata),
        spec=V1PodSpec(containers=[], node_name="node-1"),
        status=ApiClient().deserialize(
            MagicMock(data=json.dumps(status)), "V1PodStatus"
        ),
    )


def _set_pods(core_v1_api, statuses):
    """Set the Pods of the K8s Job; ``None`` makes the Pod fetch fail."""
    if statuses is None:
        core_v1_api.list_namespaced_pod.side_effect = ApiException(status=503)
    else:
        core_v1_api.list_namespaced_pod.return_value.items = [
            status if isinstance(status, V1Pod) else _pod_from_status(status)
            for status in statuses
        ]


@patch("cjob.watcher.reconciler._delete_k8s_job", return_value=True)
class TestUnstartedJobUsage:
    """A job confirmed to have never started is not charged (watcher.md §3 Step 2)."""

    @staticmethod
    def _charged(session, core_v1_api, pods, **counts):
        """Run a cycle in which the job fails; return whether usage was added."""
        _insert_job(session, 1, completions=3, parallelism=2)
        core_v1_api.list_namespaced_pod.return_value.items = pods
        k8s_job = _make_sweep_k8s_job(
            NS, 1, "cjob-alice-1",
            conditions=[V1JobCondition(type="Failed", status="True")],
            **counts,
        )
        reconcile_cycle(session, [k8s_job])
        session.expire_all()
        assert session.get(Job, (NS, 1)).status == "FAILED"
        return session.query(NamespaceDailyUsage).count() > 0

    @pytest.mark.parametrize("status, charged", [
        (REJECTED, False),
        (START_ERROR, False),
        (RAN, True),
        (STATUS_UNKNOWN, True),
        (STALE_WAITING, True),
    ], ids=["rejected", "start_error", "ran", "status_unknown", "stale_waiting"])
    def test_single_pod(self, mock_delete, core_v1_api, db_session, status, charged):
        pods = [_pod_from_status(status)]

        assert self._charged(db_session, core_v1_api, pods, failed=1) == charged
        assert core_v1_api.list_namespaced_pod.call_count == 1

    @pytest.mark.parametrize("statuses, last_error", [
        ([START_ERROR], START_ERROR_MESSAGE),
        ([REJECTED, START_ERROR], START_ERROR_MESSAGE),
        ([REJECTED], None),
        ([START_ERROR, RAN], None),
        ([RAN], None),
    ], ids=["start_error", "one_rejected", "rejected", "one_ran", "ran"])
    def test_start_error_is_recorded(
        self, mock_delete, core_v1_api, db_session, statuses, last_error
    ):
        pods = [_pod_from_status(status) for status in statuses]

        self._charged(db_session, core_v1_api, pods, failed=len(pods))

        assert db_session.get(Job, (NS, 1)).last_error == last_error

    def test_start_error_of_regular_job(self, mock_delete, core_v1_api, db_session):
        _insert_job(db_session, 1)
        _set_pods(core_v1_api, [START_ERROR])
        k8s_job = _make_sweep_k8s_job(
            NS, 1, "cjob-alice-1", failed=1,
            conditions=[V1JobCondition(type="Failed", status="True")],
        )

        reconcile_cycle(db_session, [k8s_job])

        db_session.expire_all()
        job = db_session.get(Job, (NS, 1))
        assert (job.status, job.last_error) == ("FAILED", START_ERROR_MESSAGE)

    def test_start_error_does_not_replace_the_deadline(
        self, mock_delete, core_v1_api, db_session
    ):
        _insert_job(db_session, 1, completions=3, parallelism=2)
        _set_pods(core_v1_api, [START_ERROR])
        k8s_job = _make_sweep_k8s_job(
            NS, 1, "cjob-alice-1", failed=1,
            conditions=[V1JobCondition(
                type="Failed", status="True", reason="DeadlineExceeded"
            )],
        )

        reconcile_cycle(db_session, [k8s_job])

        db_session.expire_all()
        assert db_session.get(Job, (NS, 1)).last_error == "time limit exceeded"

    def test_charged_without_pods(self, mock_delete, core_v1_api, db_session):
        assert self._charged(db_session, core_v1_api, [], failed=1)

    @pytest.mark.parametrize("error", POD_FETCH_ERRORS)
    def test_charged_when_pod_fetch_fails(
        self, mock_delete, core_v1_api, db_session, error
    ):
        core_v1_api.list_namespaced_pod.side_effect = error

        assert self._charged(db_session, core_v1_api, [], failed=1)

    @pytest.mark.parametrize("statuses, charged", [
        # The current Job's own Pod is gone.
        ([(REJECTED, EARLIER)], True),
        # e.g. job 1 was canceled and submitted again after `cjob reset`.
        ([(RUNNING, EARLIER), (REJECTED, {})], False),
    ], ids=["earlier_unstarted", "earlier_ran"])
    def test_pod_of_earlier_job_is_not_evidence(
        self, mock_delete, core_v1_api, db_session, statuses, charged
    ):
        pods = [_pod_from_status(status, **metadata) for status, metadata in statuses]

        assert self._charged(db_session, core_v1_api, pods, failed=1) == charged

    @pytest.mark.parametrize("statuses, counts, charged", [
        ([REJECTED, START_ERROR, REJECTED], {"failed": 3}, False),
        ([REJECTED, START_ERROR, RAN], {"failed": 3}, True),
        # One of the failed Pods is gone.
        ([REJECTED, START_ERROR], {"failed": 3}, True),
        # The Pod of the succeeded task is gone.
        ([REJECTED, START_ERROR], {"failed": 2, "succeeded": 1}, True),
    ], ids=["none_started", "one_ran", "pod_missing", "one_succeeded"])
    def test_sweep(
        self, mock_delete, core_v1_api, db_session, statuses, counts, charged
    ):
        pods = [_pod_from_status(status) for status in statuses]

        assert self._charged(db_session, core_v1_api, pods, **counts) == charged

    def test_image_pull_failure(self, mock_delete, core_v1_api, db_session):
        """Step 11 applies the same check to the tasks that have finished."""
        _insert_job(db_session, 1, completions=3, parallelism=2,
                    dispatched_at=datetime.now(timezone.utc))
        core_v1_api.list_namespaced_pod.return_value.items = [
            _pod_from_status(REJECTED),
            _make_pod("cjob-alice-1", "InvalidImageName"),
        ]
        k8s_job = _make_sweep_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=0, failed=1)

        reconcile_cycle(db_session, [k8s_job])

        db_session.expire_all()
        assert db_session.get(Job, (NS, 1)).last_error.startswith("image pull failed")
        assert db_session.query(NamespaceDailyUsage).count() == 0

    @pytest.mark.parametrize("ran_pod", [
        _pod_from_status(RAN),
        _pod_from_status({"phase": "Succeeded"}),
        # kubelet updates the phase only after the Pod has fully stopped.
        _pod_from_status(RAN | {"phase": "Running"}),
        _pod_from_status(RUNNING),
        _pod_from_status(RAN, terminating=True),
    ], ids=["failed", "succeeded", "phase_not_updated", "running", "terminating"])
    def test_finished_task_with_pod_rejected_after_job_list(
        self, mock_delete, core_v1_api, db_session, ran_pod
    ):
        """The rejected Pod must not stand in for the one that ran."""
        _insert_job(db_session, 1, completions=3, parallelism=3,
                    dispatched_at=datetime.now(timezone.utc))
        core_v1_api.list_namespaced_pod.return_value.items = [
            ran_pod,
            _pod_from_status(REJECTED),
        ]
        k8s_job = _make_sweep_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=0, failed=1)

        reconcile_cycle(db_session, [k8s_job])

        db_session.expire_all()
        assert db_session.get(Job, (NS, 1)).status == "RUNNING"
        assert db_session.query(NamespaceDailyUsage).count() == 1


@patch("cjob.watcher.reconciler._delete_k8s_job", return_value=True)
class TestUsageBeforeRunningObserved:
    """Jobs that ran before RUNNING was observed are charged when their K8s Job
    is deleted (watcher.md §3 Steps 5, 6 and 11), and are not requeued (Step 10)."""

    # (K8s Job counts, Pod statuses, charged); no Pod statuses if the fetch fails
    EVIDENCE = {
        "waiting_for_admission": ({"active": 0}, [], False),
        "waiting_for_node": ({"active": 1}, [], False),
        "container_creating": ({"active": 1}, [CREATING], False),
        "rejected": ({"failed": 1}, [REJECTED], False),
        "ready": ({"active": 1, "ready": 1}, [], True),
        "succeeded": ({"succeeded": 1}, [], True),
        "failed": ({"failed": 1}, [RAN], True),
        "failed_without_pod": ({"failed": 1}, [], True),
        "started_after_job_list": ({"active": 1}, [RUNNING], True),
        "exit_not_counted_yet": ({"active": 0}, [RAN], True),
        "fetch_failed_waiting": ({"active": 1}, None, False),
        "fetch_failed_ready": ({"active": 1, "ready": 1}, None, True),
        "fetch_failed_failed": ({"failed": 1}, None, True),
    }
    STALLED = dict(
        k8s_job_name="cjob-alice-1",
        dispatched_at=datetime.now(timezone.utc) - timedelta(hours=2),
    )

    @staticmethod
    def _k8s_job(**counts):
        return _make_sweep_k8s_job(
            NS, 1, "cjob-alice-1", **({"ready": None} | counts)
        )

    @staticmethod
    def _charges(session):
        """How many times the job inserted by these tests was charged."""
        session.expire_all()
        total = sum(
            usage.cpu_millicores_seconds for usage in session.query(NamespaceDailyUsage)
        )
        return total / (100 * 1000 * 2)

    @staticmethod
    def _insert(session, **kwargs):
        defaults = dict(completions=3, parallelism=2, time_limit_seconds=100)
        return _insert_job(session, 1, **(defaults | kwargs))

    @pytest.mark.parametrize(
        "counts, pod_statuses, charged", EVIDENCE.values(), ids=EVIDENCE.keys()
    )
    def test_cancel(
        self, mock_delete, core_v1_api, db_session, counts, pod_statuses, charged
    ):
        self._insert(db_session, status="CANCELLED")
        _set_pods(core_v1_api, pod_statuses)

        reconcile_cycle(db_session, [self._k8s_job(**counts)])

        assert self._charges(db_session) == charged
        job = db_session.get(Job, (NS, 1))
        assert job.status == "CANCELLED"
        assert (job.started_at is not None) == charged
        assert db_session.query(JobEvent).count() == 0
        mock_delete.assert_called_once_with(NS, "cjob-alice-1")

    def test_reset_after_cancel(self, mock_delete, core_v1_api, db_session):
        self._insert(db_session, status="DELETING")

        reconcile_cycle(db_session, [self._k8s_job(active=1, ready=1)])

        assert self._charges(db_session) == 1
        assert db_session.get(Job, (NS, 1)).status == "DELETING"
        mock_delete.assert_called_once_with(NS, "cjob-alice-1")

    @pytest.mark.parametrize("timestamp", ["started_at", "finished_at"])
    def test_settled_job_is_not_charged_again(
        self, mock_delete, core_v1_api, db_session, timestamp
    ):
        """e.g. `cjob reset` after a job completed without RUNNING being observed."""
        self._insert(
            db_session, status="DELETING", **{timestamp: datetime.now(timezone.utc)}
        )

        reconcile_cycle(db_session, [self._k8s_job(succeeded=3)])

        assert self._charges(db_session) == 0
        mock_delete.assert_called_once()

    @pytest.mark.parametrize("result", [
        {"return_value": False}, {"side_effect": CONNECTION_ERROR},
    ], ids=["api_error", "connection_error"])
    def test_charged_once_when_deletion_is_retried(
        self, mock_delete, core_v1_api, db_session, result
    ):
        self._insert(db_session, status="CANCELLED")
        mock_delete.configure_mock(**result)

        for _ in range(2):
            reconcile_cycle(db_session, [self._k8s_job(active=1, ready=1)])

        assert mock_delete.call_count == 2
        assert self._charges(db_session) == 1

    @pytest.mark.parametrize("completions, active, pod_status", [
        (None, 0, RUNNING), (None, 1, RUNNING), (None, 1, RAN),
        (3, 0, READY), (3, 1, RAN),
    ], ids=["admitted", "started", "finished", "sweep_admitted", "sweep_finished"])
    def test_stall_guard_leaves_job_started_after_job_list(
        self, mock_delete, core_v1_api, db_session, completions, active, pod_status
    ):
        self._insert(db_session, completions=completions, **self.STALLED)
        _set_pods(core_v1_api, [pod_status])

        reconcile_cycle(db_session, [self._k8s_job(active=active)])

        assert self._charges(db_session) == 0
        assert db_session.get(Job, (NS, 1)).status == "DISPATCHED"
        mock_delete.assert_not_called()

    def test_image_pull_failure_with_exit_not_counted_yet(
        self, mock_delete, core_v1_api, db_session
    ):
        self._insert(db_session, dispatched_at=datetime.now(timezone.utc))
        core_v1_api.list_namespaced_pod.return_value.items = [
            _pod_from_status(RAN),
            _make_pod("cjob-alice-1", "InvalidImageName"),
        ]

        reconcile_cycle(db_session, [self._k8s_job(active=1)])

        assert self._charges(db_session) == 1
        assert db_session.get(Job, (NS, 1)).status == "FAILED"


def _run_stalled_cycle(session, core_v1_api, pod_statuses, *, completions=1000, **counts):
    """Run a cycle long after the dispatch timeout, with no Ready Pod."""
    if session.get(Job, (NS, 1)) is None:
        _insert_job(
            session, 1, completions=completions, parallelism=1,
            time_limit_seconds=100, k8s_job_name="cjob-alice-1",
            dispatched_at=datetime.now(timezone.utc) - timedelta(hours=2),
        )
    _set_pods(core_v1_api, pod_statuses)
    k8s_job = _make_sweep_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=0, **counts)
    reconcile_cycle(session, [k8s_job])
    session.expire_all()
    return session.get(Job, (NS, 1))


@patch("cjob.watcher.reconciler._delete_k8s_job", return_value=True)
class TestSweepRunningOnFinishedTask:
    """A sweep whose tasks end between scans becomes RUNNING (watcher.md §4.3)."""

    @pytest.mark.parametrize("counts, pod_statuses", [
        ({"succeeded": 1}, []),
        ({"failed": 1}, [RAN]),
        ({"failed": 2}, [REJECTED, RAN]),
        ({"failed": 1}, []),
        ({"failed": 1}, None),
    ], ids=["succeeded", "failed", "one_unstarted", "pod_missing", "fetch_failed"])
    def test_becomes_running(
        self, mock_delete, core_v1_api, db_session, counts, pod_statuses
    ):
        job = _run_stalled_cycle(db_session, core_v1_api, pod_statuses, **counts)

        assert job.status == "RUNNING"
        assert job.started_at is not None
        assert job.unschedulable_count == 0
        assert [e.event_type for e in db_session.query(JobEvent)] == ["RUNNING"]
        assert db_session.query(NamespaceDailyUsage).one().cpu_millicores_seconds == 100_000
        mock_delete.assert_not_called()

    def test_time_limit_applies_while_the_rest_is_pending(
        self, mock_delete, core_v1_api, db_session
    ):
        job = _run_stalled_cycle(db_session, core_v1_api, [RAN], failed=1)
        assert _run_stalled_cycle(db_session, core_v1_api, [RAN], failed=1).status == "RUNNING"

        job.started_at = datetime.now(timezone.utc) - timedelta(seconds=110)
        db_session.commit()
        job = _run_stalled_cycle(db_session, core_v1_api, [RAN], failed=1)

        assert job.status == "FAILED"
        assert job.last_error == "time limit exceeded"
        mock_delete.assert_called_once_with(NS, "cjob-alice-1")
        assert db_session.query(NamespaceDailyUsage).one().cpu_millicores_seconds == 100_000

    def test_unstarted_failures_leave_it_to_the_stall_guard(
        self, mock_delete, core_v1_api, db_session
    ):
        job = _run_stalled_cycle(db_session, core_v1_api, [REJECTED, START_ERROR], failed=2)

        assert job.status == "QUEUED"
        assert job.started_at is None
        assert db_session.query(NamespaceDailyUsage).count() == 0

    def test_regular_job_waits_for_its_final_status(
        self, mock_delete, core_v1_api, db_session
    ):
        job = _run_stalled_cycle(db_session, core_v1_api, [RAN], completions=None, failed=1)

        assert job.status == "DISPATCHED"
        mock_delete.assert_not_called()


@patch("cjob.watcher.reconciler._delete_k8s_job", return_value=True)
class TestStalledStartFailure:
    """The stall guard fails jobs that cannot start (watcher.md §3 Step 10)."""

    MESSAGE = 'exec: "/bin/bash": stat /bin/bash: no such file or directory'

    def test_sweep_fails(self, mock_delete, core_v1_api, db_session):
        before = JOBS_COMPLETED_TOTAL.labels(status="failed")._value.get()
        start_error = _exited(
            "1970-01-01T00:00:00Z", "StartError", 128, message=self.MESSAGE
        )

        job = _run_stalled_cycle(db_session, core_v1_api, [start_error, CREATING], failed=1)

        assert job.status == "FAILED"
        assert job.last_error == (
            f"container failed to start: StartError: {self.MESSAGE} (image: test:1.0)"
        )
        assert job.finished_at is not None
        assert job.started_at is None
        assert job.unschedulable_count == 0
        assert job.retry_after is None
        assert [e.event_type for e in db_session.query(JobEvent)] == ["FAILED"]
        assert db_session.query(NamespaceDailyUsage).count() == 0
        mock_delete.assert_called_once_with(NS, "cjob-alice-1")
        assert JOBS_COMPLETED_TOTAL.labels(status="failed")._value.get() == before + 1

    @pytest.mark.parametrize("completions", [None, 1000], ids=["job", "sweep"])
    def test_failure_not_counted_yet(
        self, mock_delete, core_v1_api, db_session, completions
    ):
        """The Pod failed after the K8s Job list was taken."""
        job = _run_stalled_cycle(
            db_session, core_v1_api, [START_ERROR], completions=completions
        )

        assert job.status == "FAILED"
        assert job.last_error == START_ERROR_MESSAGE

    @pytest.mark.parametrize("pod_statuses, counts", [
        ([REJECTED], {"failed": 1}),
        ([START_ERROR, REJECTED], {"failed": 2}),
        ([START_ERROR, REJECTED], {"failed": 1}),
        ([CREATING], {}),
        ([_pod_from_status(START_ERROR, terminating=True)], {"failed": 1}),
    ], ids=[
        "rejected", "one_rejected", "rejection_not_counted_yet", "still_creating",
        "terminating",
    ])
    def test_otherwise_requeued(
        self, mock_delete, core_v1_api, db_session, pod_statuses, counts
    ):
        job = _run_stalled_cycle(db_session, core_v1_api, pod_statuses, **counts)

        assert job.status == "QUEUED"
        assert job.last_error is None
        assert job.unschedulable_count == 1

    def test_delete_failure_keeps_dispatched(
        self, mock_delete, core_v1_api, db_session
    ):
        mock_delete.return_value = False

        job = _run_stalled_cycle(db_session, core_v1_api, [START_ERROR], failed=1)

        assert job.status == "DISPATCHED"
        assert job.last_error is None


@pytest.fixture
def delete_api():
    with patch("cjob.watcher.reconciler.k8s_client.BatchV1Api") as mock_cls:
        yield mock_cls.return_value.delete_namespaced_job


class TestDeleteK8sJob:
    @pytest.mark.parametrize("error, expected", [
        (None, True),
        (ApiException(status=404), True),
        (ApiException(status=500), False),
    ])
    def test_result(self, delete_api, error, expected):
        delete_api.side_effect = error

        assert _delete_k8s_job(NS, "cjob-alice-1") is expected
        assert delete_api.call_args.kwargs["_request_timeout"] == API_REQUEST_TIMEOUT


class TestConnectionError:
    """A connection error on delete ends the cycle but keeps finished work."""

    @staticmethod
    def _jobs(session, core_v1_api, *job_ids, reason="InvalidImageName", **kwargs):
        names = {job_id: f"cjob-alice-{job_id}" for job_id in job_ids}
        for job_id, name in names.items():
            _insert_job(session, job_id, k8s_job_name=name, **kwargs)
        core_v1_api.list_namespaced_pod.return_value.items = [
            _make_pod(name, reason) for name in names.values()
        ]
        return [
            _make_k8s_job(NS, job_id, name, active=1, ready=0)
            for job_id, name in names.items()
        ]

    @staticmethod
    def _statuses(session, *job_ids):
        return [session.get(Job, (NS, job_id)).status for job_id in job_ids]

    def test_finished_jobs_are_kept_and_the_rest_left(
        self, delete_api, core_v1_api, db_session
    ):
        k8s_jobs = self._jobs(db_session, core_v1_api, 1, 2, 3)
        delete_api.side_effect = [None, CONNECTION_ERROR]

        reconcile_cycle(db_session, k8s_jobs)

        assert self._statuses(db_session, 1, 2, 3) == [
            "FAILED", "DISPATCHED", "DISPATCHED",
        ]
        assert delete_api.call_count == 2

        delete_api.side_effect = None
        reconcile_cycle(db_session, k8s_jobs)

        assert self._statuses(db_session, 2, 3) == ["FAILED", "FAILED"]

    def test_api_error_does_not_end_the_cycle(
        self, delete_api, core_v1_api, db_session
    ):
        k8s_jobs = self._jobs(db_session, core_v1_api, 1, 2)
        delete_api.side_effect = [ApiException(status=500), None]

        reconcile_cycle(db_session, k8s_jobs)

        assert self._statuses(db_session, 1, 2) == ["DISPATCHED", "FAILED"]

    def test_status_sync_is_left_to_the_next_cycle(
        self, delete_api, core_v1_api, db_session
    ):
        """A transition made without the Pod list would lose the node name."""
        k8s_jobs = self._jobs(db_session, core_v1_api, 1, status="CANCELLED")
        _insert_job(db_session, 2, k8s_job_name="cjob-alice-2")
        k8s_jobs.append(_make_k8s_job(NS, 2, "cjob-alice-2", active=1, ready=1))
        core_v1_api.list_namespaced_pod.return_value.items = [
            _make_pod("cjob-alice-2", None, ready=True)
        ]
        delete_api.side_effect = CONNECTION_ERROR

        reconcile_cycle(db_session, k8s_jobs)
        assert self._statuses(db_session, 2) == ["DISPATCHED"]

        delete_api.side_effect = None
        reconcile_cycle(db_session, k8s_jobs)
        assert self._statuses(db_session, 2) == ["RUNNING"]
        assert db_session.get(Job, (NS, 2)).node_name == "node-1"

    def test_disappearance_check_is_left_to_the_next_cycle(
        self, delete_api, core_v1_api, db_session
    ):
        k8s_jobs = self._jobs(db_session, core_v1_api, 1, status="CANCELLED")
        _insert_job(db_session, 2, status="RUNNING")
        delete_api.side_effect = CONNECTION_ERROR

        reconcile_cycle(db_session, k8s_jobs)

        assert self._statuses(db_session, 2) == ["RUNNING"]

    def test_pod_fetch_error_does_not_end_the_cycle(
        self, delete_api, core_v1_api, db_session
    ):
        k8s_jobs = self._jobs(db_session, core_v1_api, 1)
        _insert_job(
            db_session, 2, k8s_job_name="cjob-alice-2", status="RUNNING",
            started_at=datetime.now(timezone.utc) - timedelta(days=9),
            time_limit_seconds=60,
        )
        k8s_jobs.append(_make_k8s_job(NS, 2, "cjob-alice-2", active=1, ready=1))
        _insert_job(db_session, 3, k8s_job_name="cjob-alice-3", status="CANCELLED",
                    namespace="user-bob")
        k8s_jobs.append(
            _make_k8s_job("user-bob", 3, "cjob-alice-3", active=1, ready=1)
        )
        core_v1_api.list_namespaced_pod.side_effect = CONNECTION_ERROR

        reconcile_cycle(db_session, k8s_jobs)

        assert self._statuses(db_session, 1, 2) == ["DISPATCHED", "FAILED"]
        assert delete_api.call_count == 2


def test_grace_period_is_measured_from_the_cycle_start(delete_api, db_session):
    """A slow API call must not use up the grace period of a new job."""
    start = datetime.now(timezone.utc)
    clock = [start]
    _insert_job(db_session, 1, k8s_job_name="cjob-alice-1", status="CANCELLED")
    _insert_job(db_session, 2, dispatched_at=start)

    def slow_delete(**kwargs):
        clock[0] = start + timedelta(seconds=48)

    delete_api.side_effect = slow_delete

    with patch("cjob.watcher.reconciler.datetime") as mock_datetime:
        mock_datetime.now.side_effect = lambda tz=None: clock[0]
        reconcile_cycle(
            db_session,
            [_make_k8s_job(NS, 1, "cjob-alice-1", active=1, ready=1)],
            dispatch_grace_sec=30,
        )

    assert clock[0] > start
    assert db_session.get(Job, (NS, 2)).status == "DISPATCHED"
