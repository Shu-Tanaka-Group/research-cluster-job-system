import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from kubernetes import client as k8s_client
from kubernetes.client.rest import ApiException
from sqlalchemy import Row, and_, func, or_, select, text, tuple_, update
from sqlalchemy.orm import Session
from urllib3.exceptions import HTTPError

from cjob.db import lock_namespace
from cjob.metrics import (
    JOBS_COMPLETED_TOTAL,
    JOBS_UNSCHEDULABLE_REQUEUED_TOTAL,
)
from cjob.models import Job, JobEvent

logger = logging.getLogger(__name__)

# Container waiting reasons that mean the image cannot be pulled
# (watcher.md §3 Step 11). A malformed image name never recovers; the others
# also occur during temporary registry failures. kubelet reports the last two
# instead of ErrImagePull depending on the error the container runtime returns.
INVALID_IMAGE_NAME = "InvalidImageName"
RETRYABLE_IMAGE_PULL_REASONS = frozenset({
    "ErrImagePull",
    "ImagePullBackOff",
    "RegistryUnavailable",
    "SignatureValidationFailed",
})

# (connect, read) timeout in seconds for deleting Jobs and listing Pods. There is
# no read timeout: a slow response must not be mistaken for a failure
# (watcher.md §3 Step 9, §5.4).
API_REQUEST_TIMEOUT = (3, None)

# Jobs are read as plain rows, not ORM entities: a row is a snapshot that
# neither the per-job commits nor later queries change (watcher.md §5.3).
JOB_COLUMNS = (
    Job.namespace,
    Job.job_id,
    Job.status,
    Job.flavor,
    Job.cpu_millicores,
    Job.memory_mib,
    Job.gpu,
    Job.time_limit_seconds,
    Job.k8s_job_name,
    Job.dispatched_at,
    Job.started_at,
    Job.finished_at,
    Job.node_name,
    Job.unschedulable_count,
    Job.completions,
    Job.parallelism,
    Job.succeeded_count,
    Job.failed_count,
    Job.completed_indexes,
    Job.failed_indexes,
)


@dataclass(frozen=True)
class LightJobCondition:
    """Minimal representation of a V1JobCondition (§5.1 of watcher.md)."""

    type: str
    status: str
    reason: str | None


@dataclass(frozen=True)
class LightK8sJob:
    """Memory-efficient snapshot of a K8s Job used by the reconciler.

    Only the fields required by the reconcile algorithm are kept so that raw
    V1Job objects can be discarded immediately after each page is parsed
    (see watcher.md §5.1).
    """

    namespace: str
    job_id: int
    name: str
    uid: str
    conditions: tuple[LightJobCondition, ...]
    active: int | None
    ready: int | None
    succeeded: int | None
    failed: int | None
    completed_indexes: str | None
    failed_indexes: str | None

    @classmethod
    def from_v1job(cls, v1: k8s_client.V1Job) -> "LightK8sJob | None":
        meta = v1.metadata
        if meta is None:
            return None
        labels = meta.labels or {}
        ns = labels.get("cjob.io/namespace")
        jid_str = labels.get("cjob.io/job-id")
        if not ns or jid_str is None:
            return None
        try:
            jid = int(jid_str)
        except ValueError:
            logger.warning("Invalid cjob.io/job-id label: %s", jid_str)
            return None

        conditions: tuple[LightJobCondition, ...] = ()
        active: int | None = None
        ready: int | None = None
        succeeded: int | None = None
        failed: int | None = None
        completed_indexes: str | None = None
        failed_indexes: str | None = None

        status = v1.status
        if status is not None:
            if status.conditions:
                conditions = tuple(
                    LightJobCondition(
                        type=c.type or "",
                        status=c.status or "",
                        reason=c.reason,
                    )
                    for c in status.conditions
                )
            active = status.active
            ready = getattr(status, "ready", None)
            succeeded = status.succeeded
            failed = status.failed
            completed_indexes = getattr(status, "completed_indexes", None)
            failed_indexes = getattr(status, "failed_indexes", None)

        return cls(
            namespace=ns,
            job_id=jid,
            name=meta.name or "",
            uid=meta.uid or "",
            conditions=conditions,
            active=active,
            ready=ready,
            succeeded=succeeded,
            failed=failed,
            completed_indexes=completed_indexes,
            failed_indexes=failed_indexes,
        )


def list_cjob_k8s_jobs(page_size: int = 500) -> list[LightK8sJob]:
    """List all K8s Jobs with cjob.io/job-id label across all namespaces.

    Pages through the K8s API (``limit``/``_continue``) and converts each page
    to ``LightK8sJob`` so raw V1Job objects can be garbage-collected per page
    (watcher.md §5.1).

    Raises ApiException on any page failure so the caller (main loop) skips
    the entire reconcile cycle. Processing with an incomplete job list would
    cause Step 8 to mark healthy jobs as FAILED and DELETING Phase 2 to
    prematurely clean up DB records.
    """
    batch_v1 = k8s_client.BatchV1Api()
    results: list[LightK8sJob] = []
    continue_token: str | None = None
    while True:
        kwargs: dict[str, object] = {
            "label_selector": "cjob.io/job-id",
            "limit": page_size,
        }
        if continue_token:
            kwargs["_continue"] = continue_token
        page = batch_v1.list_job_for_all_namespaces(**kwargs)
        for v1 in page.items:
            light = LightK8sJob.from_v1job(v1)
            if light is not None:
                results.append(light)
        meta = page.metadata
        continue_token = getattr(meta, "_continue", None) if meta else None
        if not continue_token:
            break
    return results


def determine_status(k8s_job: LightK8sJob) -> tuple[str | None, str | None]:
    """Map K8s Job conditions to (DB status, reason).

    Returns a tuple of (status, reason). reason is set for specific failure
    modes (e.g. "DeadlineExceeded") and None otherwise.
    """
    for cond in k8s_job.conditions:
        if cond.type == "Complete" and cond.status == "True":
            return "SUCCEEDED", None
        if cond.type == "Failed" and cond.status == "True":
            return "FAILED", cond.reason

    # Pending Pod を RUNNING と誤判定しないため status.ready で
    # 「実際にコンテナが Running 中の Pod」の存在を確認する (watcher.md §3)。
    if (
        k8s_job.active and k8s_job.active > 0
        and k8s_job.ready and k8s_job.ready > 0
    ):
        return "RUNNING", None

    return None, None


def _delete_k8s_job(namespace: str, name: str) -> bool:
    """Delete a K8s Job with background propagation.

    Returns True when the Job is known to be gone (deletion accepted or the
    Job was already absent), False when the deletion request failed. Callers
    that must not update the DB while the K8s Job may still be running check
    this return value (watcher.md §3 Step 9).

    Raises HTTPError on a connection error, which ends the cycle (see
    reconcile_cycle).
    """
    batch_v1 = k8s_client.BatchV1Api()
    try:
        batch_v1.delete_namespaced_job(
            name=name,
            namespace=namespace,
            body=k8s_client.V1DeleteOptions(
                propagation_policy="Background",
            ),
            _request_timeout=API_REQUEST_TIMEOUT,
        )
        logger.info("Deleted K8s Job %s/%s", namespace, name)
        return True
    except ApiException as e:
        if e.status == 404:
            logger.debug("K8s Job %s/%s already deleted", namespace, name)
            return True
        logger.error("Failed to delete K8s Job %s/%s: %s", namespace, name, e)
        return False


@dataclass(frozen=True)
class ImagePullFailure:
    """A container that is waiting because its image cannot be pulled."""

    reason: str
    image: str
    # When the Pod was placed on its node; None if the condition is missing.
    scheduled_at: datetime | None


@dataclass
class JobPods:
    """What the reconciler needs to know about the Pods of one K8s Job."""

    node_names: list[str] = field(default_factory=list)
    image_pull_failures: list[ImagePullFailure] = field(default_factory=list)
    has_ready_pod: bool = False
    # Failed Pods confirmed to have never started a container.
    unstarted_pod_count: int = 0
    # Some of them were rejected by their node, which a retry may resolve.
    has_rejected_pod: bool = False
    # Why one of them failed to start its container, as a last_error message.
    start_error: str | None = None
    # A container has started, or a finished Pod is not confirmed as unstarted.
    has_possibly_run_pod: bool = False


def _image_pull_failures(pod: k8s_client.V1Pod) -> list[ImagePullFailure]:
    scheduled_at = next(
        (
            cond.last_transition_time
            for cond in pod.status.conditions or []
            if cond.type == "PodScheduled" and cond.status == "True"
        ),
        None,
    )
    failures = []
    for container in pod.status.container_statuses or []:
        waiting = container.state.waiting if container.state else None
        reason = waiting.reason if waiting else None
        if reason == INVALID_IMAGE_NAME or reason in RETRYABLE_IMAGE_PULL_REASONS:
            failures.append(
                ImagePullFailure(
                    reason=reason,
                    image=container.image,
                    scheduled_at=scheduled_at,
                )
            )
    return failures


def _container_started(container: k8s_client.V1ContainerStatus) -> bool | None:
    """Whether the container has started, or None if its status proves neither.

    A container that failed to start has the Unix epoch as its start time. A
    missing start time proves nothing: kubelet lost track of the container,
    which may have run (watcher.md §3 Step 2).
    """
    state = container.state
    if state is None:
        return None
    if state.running is not None:
        return True
    started_at = state.terminated.started_at if state.terminated else None
    return None if started_at is None else started_at.timestamp() > 0


def _never_started(pod: k8s_client.V1Pod) -> bool:
    """Whether the Pod is confirmed to have failed before any container started.

    A Pod rejected by its node has no container statuses.
    """
    return pod.status.phase == "Failed" and all(
        _container_started(c) is False for c in pod.status.container_statuses or []
    )


def _start_error(pod: k8s_client.V1Pod) -> str:
    """Describe why the container of a Pod failed to start."""
    container = pod.status.container_statuses[0]
    terminated = container.state.terminated
    cause = ": ".join(filter(None, [terminated.reason, terminated.message]))
    return f"container failed to start: {cause} (image: {container.image})"


def _has_started_container(pod: k8s_client.V1Pod) -> bool:
    """Whether the Pod shows evidence that a container has started.

    The phase is ignored: kubelet holds it back until the Pod has fully stopped,
    even after its containers exit (watcher.md §3 Step 2).
    """
    return any(_container_started(c) for c in pod.status.container_statuses or [])


def _controller_uid(meta: k8s_client.V1ObjectMeta) -> str | None:
    return next(
        (ref.uid for ref in meta.owner_references or [] if ref.controller), None
    )


class NamespacePodNodeResolver:
    """Resolve Pod information for K8s Jobs with a per-namespace cache.

    reconcile_cycle may need node names (RUNNING transition, sweep count
    changes, jobs whose node name is missing), image pull failures and the
    number of Pods that never started for many Jobs in the same namespace.
    Rather than calling ``list_namespaced_pod()`` once per Job (N+1), this class
    caches what it needs from all Pods in a namespace on the first lookup and
    serves subsequent lookups from memory. See watcher.md §5.4.
    """

    def __init__(self) -> None:
        # namespace -> K8s Job UID -> JobPods; None if the fetch failed.
        self._cache: dict[str, dict[str, JobPods] | None] = {}
        self._connection_failed = False

    def get(self, namespace: str, k8s_job_uid: str) -> JobPods | None:
        """Return the Job's Pod information, or None if the fetch failed."""
        if namespace not in self._cache:
            self._cache[namespace] = self._fetch_namespace(namespace)
        jobs = self._cache[namespace]
        return None if jobs is None else jobs.get(k8s_job_uid, JobPods())

    def resolve(self, namespace: str, k8s_job_uid: str) -> list[str]:
        """Return the node names of the Job's Pods (empty if the fetch failed)."""
        pods = self.get(namespace, k8s_job_uid)
        return list(pods.node_names) if pods else []

    def _fetch_namespace(self, namespace: str) -> dict[str, JobPods] | None:
        # Each connection failure takes several seconds, so failing once per
        # namespace could exceed the liveness threshold (watcher.md §5.4).
        if self._connection_failed:
            return None

        core_v1 = k8s_client.CoreV1Api()
        try:
            pods = core_v1.list_namespaced_pod(
                namespace=namespace,
                label_selector="job-name",
                _request_timeout=API_REQUEST_TIMEOUT,
            )
        except (ApiException, HTTPError) as e:
            logger.warning("Failed to fetch Pods for namespace %s: %s", namespace, e)
            self._connection_failed = isinstance(e, HTTPError)
            return None

        result: dict[str, JobPods] = {}
        for pod in pods.items:
            meta = pod.metadata
            spec = pod.spec
            if not meta or not spec or not spec.node_name:
                continue
            # Not matched by name: a new K8s Job can have the name of an earlier
            # one whose Pods are still terminating (watcher.md §5.4).
            job_uid = _controller_uid(meta)
            if not job_uid:
                continue
            job_pods = result.setdefault(job_uid, JobPods())
            if spec.node_name not in job_pods.node_names:
                job_pods.node_names.append(spec.node_name)

            if pod.status is None:
                continue
            if _never_started(pod):
                job_pods.unstarted_pod_count += 1
                if not pod.status.container_statuses:
                    job_pods.has_rejected_pod = True
                elif meta.deletion_timestamp is None:
                    # Deleting a Pod while it starts may itself cause the failure.
                    job_pods.start_error = _start_error(pod)
            elif (
                pod.status.phase in ("Succeeded", "Failed")
                or _has_started_container(pod)
            ):
                job_pods.has_possibly_run_pod = True

            # A Pod that cannot finish terminating (e.g. on a lost node) keeps its
            # last state, which must not decide the job (watcher.md §3 Step 11).
            if meta.deletion_timestamp is not None:
                continue
            job_pods.image_pull_failures.extend(_image_pull_failures(pod))
            if any(
                cond.type == "Ready" and cond.status == "True"
                for cond in pod.status.conditions or []
            ):
                job_pods.has_ready_pod = True
        return result


def _merge_node_names(existing: str | None, new_names: list[str]) -> str | None:
    """Merge new node names into existing comma-separated list.

    Returns a sorted, deduplicated comma-separated string, or None if empty.
    """
    current = set(existing.split(",")) if existing else set()
    current.update(new_names)
    if not current:
        return None
    return ",".join(sorted(current))


def _confirmed_unstarted(kj: LightK8sJob, pods: JobPods | None) -> bool:
    """Whether none of the Job's finished tasks ever started a container.

    False if this cannot be confirmed, e.g. because the Pod fetch failed
    (``pods`` is None) or some failed Pods are gone, so that a job that has run
    never escapes usage accounting (watcher.md §3 Step 2).

    The Pods are listed after the Job, so they may include unstarted Pods that
    ``kj.failed`` does not count yet. Comparing the numbers is therefore not
    enough: there must also be no Pod that may have run.
    """
    if pods is None or kj.succeeded or not kj.failed:
        return False
    return (
        pods.unstarted_pod_count >= kj.failed
        and not pods.has_possibly_run_pod
    )


def _has_run(kj: LightK8sJob, pods: JobPods | None) -> bool:
    """Whether any task of a job that was never observed as RUNNING has run.

    Decides whether a sweep with finished tasks counts as RUNNING, whether to
    charge a job whose K8s Job is about to be deleted, and whether the stall guard
    must leave a job alone. The Pods reveal containers that the Job's counts do
    not reflect yet. If the Pod fetch failed (``pods`` is None), only the counts
    are used, so that a job that was merely waiting for a node is not charged
    (watcher.md §3 Step 2).
    """
    if kj.ready or kj.succeeded:
        return True
    if pods is not None and pods.has_possibly_run_pod:
        return True
    return bool(kj.failed) and not _confirmed_unstarted(kj, pods)


def _record_resource_usage(session: Session, job: Row):
    """Add the job's resource usage to namespace_daily_usage."""
    parallelism = job.parallelism if job.completions is not None else 1
    delta_cpu = job.time_limit_seconds * job.cpu_millicores * parallelism
    delta_mem = job.time_limit_seconds * job.memory_mib * parallelism
    delta_gpu = job.time_limit_seconds * job.gpu * parallelism

    session.execute(
        text(
            "INSERT INTO namespace_daily_usage "
            "(namespace, usage_date, flavor, "
            "cpu_millicores_seconds, memory_mib_seconds, gpu_seconds) "
            "VALUES (:namespace, CURRENT_DATE, :flavor, "
            ":delta_cpu, :delta_mem, :delta_gpu) "
            "ON CONFLICT (namespace, usage_date, flavor) DO UPDATE SET "
            "cpu_millicores_seconds = namespace_daily_usage.cpu_millicores_seconds "
            "+ :delta_cpu, "
            "memory_mib_seconds = namespace_daily_usage.memory_mib_seconds "
            "+ :delta_mem, "
            "gpu_seconds = namespace_daily_usage.gpu_seconds + :delta_gpu"
        ),
        {
            "namespace": job.namespace,
            "flavor": job.flavor,
            "delta_cpu": delta_cpu,
            "delta_mem": delta_mem,
            "delta_gpu": delta_gpu,
        },
    )


def _update_job(
    session: Session,
    namespace: str,
    job_id: int,
    expected_status: str,
    values: dict[str, object],
    *,
    event_type: str | None = None,
    event_payload: dict | None = None,
    usage_job: Row | None = None,
) -> bool:
    """Update a job if it still has the status the Watcher read, and commit.

    Every job update of the reconciler goes through here so that a status set
    by someone else in the meantime (e.g. a user's cancel) is never overwritten
    (watcher.md §3). Returns False, recording nothing, if the status changed or
    the row is gone; the caller must then leave the job to the next cycle.

    The event, and the resource usage of ``usage_job`` if given, are recorded in
    the same transaction. Call K8s APIs before this function and increment
    Prometheus counters after it returns True.
    """
    updated = session.execute(
        update(Job)
        .where(
            Job.namespace == namespace,
            Job.job_id == job_id,
            Job.status == expected_status,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    ).rowcount > 0
    if updated:
        if usage_job is not None:
            _record_resource_usage(session, usage_job)
        if event_type is not None:
            session.add(
                JobEvent(
                    namespace=namespace,
                    job_id=job_id,
                    event_type=event_type,
                    payload_json=event_payload or {},
                )
            )
    else:
        logger.info(
            "Skipped updating %s/%d: its status is no longer %s",
            namespace, job_id, expected_status,
        )
    # Commit even if nothing was updated: PostgreSQL keeps the row locked when
    # the UPDATE waited for a concurrent change and then no longer matched.
    session.commit()
    return updated


def _fail_job(
    session: Session,
    namespace: str,
    job_id: int,
    expected_status: str,
    last_error: str,
    *,
    usage_job: Row | None = None,
) -> bool:
    """Mark a job as FAILED through _update_job and count it."""
    updated = _update_job(
        session, namespace, job_id, expected_status,
        {
            "status": "FAILED",
            "last_error": last_error,
            "finished_at": func.now(),
        },
        event_type="FAILED",
        usage_job=usage_job,
    )
    if updated:
        JOBS_COMPLETED_TOTAL.labels(status="failed").inc()
    return updated


def _as_utc(value: datetime) -> datetime:
    """Normalize a DB timestamp to an aware UTC datetime.

    PostgreSQL returns TIMESTAMPTZ as aware datetimes, while the SQLite test
    fixture returns naive ones. Naive values are stored in UTC (the Watcher
    only writes ``func.now()`` / UTC values), so they are simply tagged.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _delete_unwanted_k8s_job(
    session: Session,
    job: Row,
    kj: LightK8sJob,
    pod_resolver: NamespacePodNodeResolver,
):
    """Delete the K8s Job of a CANCELLED or DELETING job (watcher.md §3 Steps 5, 6).

    A job can be cancelled after it started but before the Watcher observed
    RUNNING, so its usage may still have to be recorded. ``started_at`` is set in
    the same transaction to keep a retried deletion from recording it again. A job
    with ``finished_at`` was already settled when it finished.
    """
    if (
        job.started_at is None
        and job.finished_at is None
        and _has_run(kj, pod_resolver.get(job.namespace, kj.uid))
    ):
        if not _update_job(
            session, job.namespace, job.job_id, job.status,
            {"started_at": func.now()},
            usage_job=job,
        ):
            # Keep the K8s Job: the next cycle needs it to decide again.
            return
        logger.info(
            "Recorded usage of %s/%d: it ran before RUNNING was observed",
            job.namespace, job.job_id,
        )
    _delete_k8s_job(job.namespace, kj.name)


def _enforce_time_limits(
    session: Session, k8s_map: dict[tuple[str, int], LightK8sJob]
):
    """Terminate RUNNING jobs that exceeded their time limit (watcher.md §3 Step 9).

    The time limit is measured from ``started_at`` (when the Watcher observed
    RUNNING) rather than from the K8s Job's ``.status.startTime``, so time
    spent waiting for a node after Kueue admitted the Job is not counted.

    The K8s Job is deleted first and the DB is only updated once the deletion
    succeeded. The reverse order would leave a surviving K8s Job able to
    overwrite the DB with SUCCEEDED on completion (the terminal-state
    regression guard only blocks transitions to RUNNING).
    """
    candidates = session.execute(
        select(*JOB_COLUMNS).where(
            Job.status == "RUNNING", Job.started_at.isnot(None)
        )
    ).all()
    if not candidates:
        return

    now = datetime.now(timezone.utc)
    for job in candidates:
        deadline = _as_utc(job.started_at) + timedelta(
            seconds=job.time_limit_seconds
        )
        if deadline >= now:
            continue

        ns, jid = job.namespace, job.job_id
        kj = k8s_map.get((ns, jid))
        k8s_job_name = job.k8s_job_name or (kj.name if kj else None)
        if not k8s_job_name:
            # Nothing to delete and no way to stop the workload; leave the job
            # RUNNING so Step 8 can handle it once the K8s Job disappears.
            logger.error(
                "Time limit exceeded for %s/%d but k8s_job_name is unknown; "
                "skipping enforcement",
                ns, jid,
            )
            continue

        if not _delete_k8s_job(ns, k8s_job_name):
            # Retry on the next cycle; the job stays RUNNING until the K8s
            # Job is confirmed gone.
            logger.warning(
                "Time limit exceeded for %s/%d but K8s Job deletion failed; "
                "will retry next cycle",
                ns, jid,
            )
            continue

        if _fail_job(session, ns, jid, "RUNNING", "time limit exceeded"):
            logger.info(
                "Marked %s/%d as FAILED: time limit exceeded "
                "(time_limit=%ds, started_at=%s)",
                ns, jid, job.time_limit_seconds, job.started_at,
            )


def _fail_image_pull_errors(
    session: Session,
    k8s_map: dict[tuple[str, int], LightK8sJob],
    db_jobs: dict[tuple[str, int], Row],
    pod_resolver: NamespacePodNodeResolver,
    *,
    timeout_sec: int,
) -> tuple[set[tuple[str, int]], set[tuple[str, int]]]:
    """Fail DISPATCHED jobs whose image cannot be pulled (watcher.md §3 Step 11).

    A malformed image name fails the job at once. Other pull errors may be a
    temporary registry failure, so they fail the job only once ``timeout_sec``
    has passed since the Pod was placed on its node (0 or less disables this).

    Returns two sets of job keys for the stall guard (Step 10): jobs it must
    leave alone, because this step will settle them or a Pod has just started,
    and jobs whose Pods could not be fetched.
    """
    guard_exempt: set[tuple[str, int]] = set()
    pods_unknown: set[tuple[str, int]] = set()

    now = datetime.now(timezone.utc)
    for key, kj in k8s_map.items():
        job = db_jobs.get(key)
        if job is None or job.status != "DISPATCHED":
            continue
        if not kj.active or kj.ready:
            continue

        ns, jid = key
        pods = pod_resolver.get(ns, kj.uid)
        if pods is None:
            pods_unknown.add(key)
            continue
        if pods.has_ready_pod:
            # Started after the K8s Job list was taken; the next cycle's
            # status sync will see it.
            guard_exempt.add(key)
            continue

        fatal: ImagePullFailure | None = None
        for failure in pods.image_pull_failures:
            if failure.reason == INVALID_IMAGE_NAME:
                fatal = failure
                break
            if timeout_sec <= 0 or failure.scheduled_at is None:
                continue
            guard_exempt.add(key)
            elapsed = (now - _as_utc(failure.scheduled_at)).total_seconds()
            if elapsed >= timeout_sec:
                fatal = failure
        if fatal is None:
            continue

        # The stall guard must not requeue the job, whether it is failed below,
        # retried on the next cycle or changed by someone else.
        guard_exempt.add(key)
        if not _delete_k8s_job(ns, kj.name):
            logger.warning(
                "Image pull failed for %s/%d but K8s Job deletion failed; "
                "will retry next cycle",
                ns, jid,
            )
            continue

        # A sweep task may have run without the K8s Job reflecting it yet, in
        # which case the status sync has not charged the job.
        ran_tasks = _has_run(kj, pods)
        last_error = f"image pull failed: {fatal.reason} (image: {fatal.image})"
        if _fail_job(
            session, ns, jid, "DISPATCHED", last_error,
            usage_job=job if ran_tasks else None,
        ):
            logger.info("Marked %s/%d as FAILED: %s", ns, jid, last_error)

    return guard_exempt, pods_unknown


def _settle_stalled_dispatched(
    session: Session,
    k8s_map: dict[tuple[str, int], LightK8sJob],
    db_jobs: dict[tuple[str, int], Row],
    pod_resolver: NamespacePodNodeResolver,
    *,
    timeout_sec: int,
    backoff_max_sec: int,
    guard_exempt: set[tuple[str, int]],
    pods_unknown: set[tuple[str, int]],
    pods_unknown_extra_sec: int,
):
    """Requeue or fail DISPATCHED jobs that never started (watcher.md §3 Step 10).

    cjob does not set ``activeDeadlineSeconds`` on K8s Jobs, so a job that
    cannot be placed on any node would otherwise sit in DISPATCHED forever,
    holding ClusterQueue and ResourceQuota capacity. This is the last line of
    defence behind the Dispatcher's per-node bin-packing precheck.

    Only jobs whose K8s Job was observed in this cycle are considered: a
    DISPATCHED job with no K8s Job belongs to Step 8 (FAILED transition), and
    requeueing it here would disable that self-healing path.

    Jobs whose finished Pods all failed to start their container are failed
    instead, because running them again would not help.

    The detection is purely time based; why a Pod is not placed is not inspected
    (see watcher.md §3 Step 10 for the rationale). Jobs whose Pods show that they
    started after the K8s Jobs were listed are left to the next cycle, which
    observes them as RUNNING or finished. The remaining jobs have therefore not
    run, and are not charged. Two results of Step 11 also modify the detection: jobs in
    ``guard_exempt`` are skipped, and jobs in ``pods_unknown`` get
    ``pods_unknown_extra_sec`` more, because a failed Pod fetch hides whether
    Step 11 is still waiting for them. The K8s Job is deleted first and
    the DB is only updated once the deletion succeeded, so a delete failure
    can never leave a surviving Job running behind a QUEUED DB row.

    ``db_jobs`` is the map reconcile_cycle already loaded for the observed
    K8s Jobs, so this step needs no DB query of its own (watcher.md §5.3).
    """
    if timeout_sec <= 0:
        return

    now = datetime.now(timezone.utc)
    for (ns, jid), kj in k8s_map.items():
        job = db_jobs.get((ns, jid))
        if job is None:
            continue
        if job.status != "DISPATCHED" or job.dispatched_at is None:
            continue

        waited = (now - _as_utc(job.dispatched_at)).total_seconds()
        limit = timeout_sec
        if (ns, jid) in pods_unknown:
            limit += pods_unknown_extra_sec
        if waited < limit or (ns, jid) in guard_exempt:
            continue

        k8s_job_name = job.k8s_job_name or kj.name
        if not k8s_job_name:
            logger.error(
                "Dispatch timeout for %s/%d but k8s_job_name is unknown; "
                "skipping it",
                ns, jid,
            )
            continue

        pods = pod_resolver.get(ns, kj.uid)
        if _has_run(kj, pods):
            continue

        if not _delete_k8s_job(ns, k8s_job_name):
            # Retry on the next cycle; the job stays DISPATCHED until the
            # K8s Job is confirmed gone.
            logger.warning(
                "Dispatch timeout for %s/%d but K8s Job deletion failed; "
                "will retry next cycle",
                ns, jid,
            )
            continue

        # No Pod has run, so without a rejected one every finished Pod failed to
        # start its container.
        if pods is not None and pods.start_error and not pods.has_rejected_pod:
            if _fail_job(session, ns, jid, "DISPATCHED", pods.start_error):
                logger.info("Marked %s/%d as FAILED: %s", ns, jid, pods.start_error)
            continue

        attempt = (job.unschedulable_count or 0) + 1
        # Cap the exponent so the doubling cannot build a huge int before
        # min() clamps it.
        exponent = min(attempt - 1, 32)
        backoff = min(timeout_sec * (2 ** exponent), backoff_max_sec)

        if _update_job(
            session, ns, jid, "DISPATCHED",
            {
                "status": "QUEUED",
                "unschedulable_count": attempt,
                "retry_after": now + timedelta(seconds=backoff),
            },
            event_type="UNSCHEDULABLE",
            event_payload={
                "waited_sec": int(waited),
                "attempt": attempt,
                "backoff_sec": backoff,
            },
        ):
            JOBS_UNSCHEDULABLE_REQUEUED_TOTAL.inc()
            logger.info(
                "Requeued %s/%d: not scheduled within %ds "
                "(attempt=%d, backoff=%ds)",
                ns, jid, timeout_sec, attempt, backoff,
            )


def reconcile_cycle(
    session: Session,
    k8s_jobs: list[LightK8sJob],
    *,
    dispatch_grace_sec: int = 30,
    dispatch_timeout_sec: int = 1800,
    dispatch_backoff_max_sec: int = 7200,
    image_pull_timeout_sec: int = 600,
):
    """Run one reconciliation cycle.

    ``dispatch_grace_sec`` is the grace period (seconds) applied to
    Step 8's DISPATCHED-disappearance check. Jobs whose ``dispatched_at``
    is newer than the cycle start minus this are spared from the
    FAILED transition to tolerate the reconcile-vs-dispatcher race
    (watcher.md §3 Step 8). Production always passes the value from
    ``Settings.WATCHER_DISPATCH_GRACE_SEC``; the default exists only to
    keep test setup terse.

    ``dispatch_timeout_sec`` and ``dispatch_backoff_max_sec`` drive Step 10's
    DISPATCHED stall guard: jobs that stay DISPATCHED longer than the timeout
    are requeued with an exponential backoff capped at the maximum, or failed if
    their containers keep failing to start
    (``Settings.WATCHER_DISPATCH_TIMEOUT_SEC`` /
    ``Settings.WATCHER_DISPATCH_BACKOFF_MAX_SEC`` in production).

    ``image_pull_timeout_sec`` drives Step 11: DISPATCHED jobs that still fail
    to pull their image this long after Pod placement are marked FAILED
    (``Settings.WATCHER_IMAGE_PULL_TIMEOUT_SEC`` in production).

    Each job update is committed on its own (see _update_job), and so is the
    final DELETING cleanup of each namespace.

    A connection error while deleting a K8s Job ends the cycle early without
    raising. The rest is left to the next cycle (watcher.md §3 Step 9).
    """
    try:
        _run_steps(
            session,
            k8s_jobs,
            dispatch_grace_sec=dispatch_grace_sec,
            dispatch_timeout_sec=dispatch_timeout_sec,
            dispatch_backoff_max_sec=dispatch_backoff_max_sec,
            image_pull_timeout_sec=image_pull_timeout_sec,
        )
    except HTTPError as e:
        logger.error(
            "Lost connection to the K8s API while deleting a K8s Job; "
            "leaving the rest to the next cycle: %s",
            e,
        )


def _run_steps(
    session: Session,
    k8s_jobs: list[LightK8sJob],
    *,
    dispatch_grace_sec: int,
    dispatch_timeout_sec: int,
    dispatch_backoff_max_sec: int,
    image_pull_timeout_sec: int,
):
    # Step 8 compares dispatched_at with the time of the K8s Job snapshot, not
    # with the time it runs: slow API calls in between must not use up the
    # grace period.
    grace_cutoff = datetime.now(timezone.utc) - timedelta(
        seconds=dispatch_grace_sec
    )

    # Build lookup: (namespace, job_id) -> lightweight K8s Job snapshot
    k8s_map: dict[tuple[str, int], LightK8sJob] = {
        (kj.namespace, kj.job_id): kj for kj in k8s_jobs
    }

    pod_resolver = NamespacePodNodeResolver()

    # Load only the DB jobs that correspond to observed K8s Jobs
    # (watcher.md §5.3: narrow tuple IN instead of namespace-wide fetch).
    db_jobs: dict[tuple[str, int], Row] = {}
    if k8s_map:
        key_pairs = list(k8s_map.keys())
        jobs = session.execute(
            select(*JOB_COLUMNS).where(
                tuple_(Job.namespace, Job.job_id).in_(key_pairs)
            )
        ).all()
        for j in jobs:
            db_jobs[(j.namespace, j.job_id)] = j

    # Also get DELETING jobs that may not have K8s Jobs anymore
    deleting_jobs = session.execute(
        select(*JOB_COLUMNS).where(Job.status == "DELETING")
    ).all()
    deleting_by_ns: dict[str, list[Row]] = defaultdict(list)
    for j in deleting_jobs:
        deleting_by_ns[j.namespace].append(j)
        db_jobs[(j.namespace, j.job_id)] = j

    # Process each K8s Job
    for (ns, jid), kj in k8s_map.items():
        db_job = db_jobs.get((ns, jid))

        if db_job is None:
            # Orphan K8s Job: no DB record
            logger.warning("Orphan K8s Job detected: %s/%s (job_id=%d)", ns, kj.name, jid)
            _delete_k8s_job(ns, kj.name)
            continue

        # Handle CANCELLED and DELETING (Phase 1) jobs: delete the K8s Job, keep
        # the DB status
        if db_job.status in ("CANCELLED", "DELETING"):
            _delete_unwanted_k8s_job(session, db_job, kj, pod_resolver)
            continue

        old_status = db_job.status
        values: dict[str, object] = {}

        # Sweep index tracking
        if db_job.completions is not None:
            progress = {
                "succeeded_count": kj.succeeded or 0,
                "failed_count": kj.failed or 0,
                "completed_indexes": kj.completed_indexes or "",
                "failed_indexes": kj.failed_indexes or "",
            }
            values = {
                column: value
                for column, value in progress.items()
                if getattr(db_job, column) != value
            }

        new_status, reason = determine_status(kj)

        # For sweep: K8s Complete + failed_count > 0 → FAILED
        if db_job.completions is not None and new_status == "SUCCEEDED" and kj.failed:
            new_status = "FAILED"

        # Short sweep tasks can finish between scans without a Ready Pod ever
        # being observed. Without this, neither the time limit would apply nor
        # would the stall guard leave the sweep alone (watcher.md §4.3).
        if (
            new_status is None
            and db_job.completions is not None
            and old_status not in ("RUNNING", "SUCCEEDED", "FAILED")
            and (kj.succeeded or kj.failed)
            and _has_run(kj, pod_resolver.get(ns, kj.uid))
        ):
            new_status = "RUNNING"

        # Defense-in-depth: reject terminal -> RUNNING regressions.
        # The grace period in Step 8 should prevent the race that
        # triggers this, but if a stale FAILED/SUCCEEDED ever coexists
        # with an active K8s Job, block the rollback instead of
        # producing inconsistent (status=RUNNING, finished_at=...) rows.
        if old_status in ("SUCCEEDED", "FAILED") and new_status == "RUNNING":
            logger.warning(
                "Refused status regression %s/%d: %s -> %s "
                "(stale terminal state vs active K8s Job)",
                ns, jid, old_status, new_status,
            )
            new_status = None
        if new_status == old_status:
            new_status = None

        finished = new_status in ("SUCCEEDED", "FAILED")
        if new_status is not None:
            values["status"] = new_status
            if new_status == "RUNNING" and db_job.started_at is None:
                values["started_at"] = func.now()
            if finished:
                values["finished_at"] = func.now()
            if new_status == "FAILED" and reason == "DeadlineExceeded":
                values["last_error"] = "time limit exceeded"

        # A failed Pod fetch does not hold back the status update, so a job that
        # has run may lack its node name. Retry until it is recorded
        # (watcher.md §4.3.1).
        node_name_missing = db_job.node_name is None and (
            (new_status or old_status) in ("RUNNING", "SUCCEEDED", "FAILED")
        )
        if (
            values.keys() & {"succeeded_count", "failed_count", "started_at"}
            or node_name_missing
        ):
            node_name = _merge_node_names(
                db_job.node_name, pod_resolver.resolve(ns, kj.uid)
            )
            if node_name != db_job.node_name:
                values["node_name"] = node_name

        if not values:
            continue

        # Usage is recorded on RUNNING, or on completion if RUNNING was never
        # observed, unless the job is confirmed to have failed without starting.
        record_usage = new_status is not None and db_job.started_at is None
        if record_usage and new_status == "FAILED":
            pods = pod_resolver.get(ns, kj.uid)
            if _confirmed_unstarted(kj, pods):
                record_usage = False
                # The job leaves no log that would tell the user why.
                if pods.start_error:
                    values.setdefault("last_error", pods.start_error)
        updated = _update_job(
            session, ns, jid, old_status, values,
            event_type=new_status,
            usage_job=db_job if record_usage else None,
        )
        if new_status is not None or not updated:
            # db_job no longer reflects the DB; keep the later steps off it.
            del db_jobs[(ns, jid)]
        if new_status is not None and updated:
            if finished:
                JOBS_COMPLETED_TOTAL.labels(status=new_status.lower()).inc()
            logger.info("Updated %s/%d: %s -> %s", ns, jid, old_status, new_status)

    # Step 9: Enforce time limits before the Step 8 disappearance check.
    # Running it after the status sync above avoids killing jobs that already
    # reached a terminal state in this cycle; running it before Step 8 keeps
    # the jobs it just failed out of the disappearance query.
    _enforce_time_limits(session, k8s_map)

    # Step 11: Fail DISPATCHED jobs whose image cannot be pulled. Runs before
    # Step 10, which would otherwise requeue them.
    guard_exempt, pods_unknown = _fail_image_pull_errors(
        session,
        k8s_map,
        db_jobs,
        pod_resolver,
        timeout_sec=image_pull_timeout_sec,
    )

    # Step 10: Requeue or fail DISPATCHED jobs that never reached RUNNING. Runs after
    # Step 9 (disjoint candidate sets) and before Step 8 so the jobs it moves
    # to QUEUED are not picked up by the DISPATCHED disappearance query.
    _settle_stalled_dispatched(
        session,
        k8s_map,
        db_jobs,
        pod_resolver,
        timeout_sec=dispatch_timeout_sec,
        backoff_max_sec=dispatch_backoff_max_sec,
        guard_exempt=guard_exempt,
        pods_unknown=pods_unknown,
        pods_unknown_extra_sec=max(image_pull_timeout_sec, 0),
    )

    # Step 8: Mark DISPATCHED/RUNNING jobs with no K8s Job as FAILED.
    # Only the columns needed for the update are selected, not full Job rows
    # (watcher.md §5.3).
    #
    # DISPATCHED jobs within the grace period are excluded from the query:
    # the Dispatcher may have created their K8s Job after list_cjob_k8s_jobs()
    # snapshotted the cluster, so their absence from k8s_map is not evidence
    # of disappearance (watcher.md §3 Step 8 dispatcher grace period).
    # Cutoff is computed in Python so the comparison works under both
    # PostgreSQL and SQLite (test fixture) without dialect-specific SQL.
    active_jobs = session.execute(
        select(Job.namespace, Job.job_id, Job.status).where(
            or_(
                Job.status == "RUNNING",
                and_(
                    Job.status == "DISPATCHED",
                    or_(
                        Job.dispatched_at.is_(None),
                        Job.dispatched_at <= grace_cutoff,
                    ),
                ),
            )
        )
    ).all()
    for ns, jid, status in active_jobs:
        if (ns, jid) in k8s_map:
            continue
        if _fail_job(
            session, ns, jid, status,
            "K8s Job not found (TTL expired or manually deleted)",
        ):
            logger.info("Marked %s/%d as FAILED: K8s Job not found", ns, jid)

    # DELETING Phase 2: For each namespace with DELETING jobs,
    # check if all K8s Jobs are gone. If so, clean up DB.
    for ns, del_jobs in deleting_by_ns.items():
        all_gone = True
        for dj in del_jobs:
            if (dj.namespace, dj.job_id) in k8s_map:
                all_gone = False
                break

        if all_gone and del_jobs:
            logger.info(
                "All K8s Jobs for namespace %s are deleted. "
                "Cleaning up DB records (%d jobs)",
                ns,
                len(del_jobs),
            )
            # Single transaction: delete the jobs + reset the counter. del_jobs may
            # be outdated, so jobs submitted since then must survive.
            lock_namespace(session, ns)
            session.execute(
                text(
                    "DELETE FROM jobs "
                    "WHERE namespace = :namespace AND status = 'DELETING'"
                ),
                {"namespace": ns},
            )
            counter = session.execute(
                text(
                    "UPDATE user_job_counters SET next_id = 1 "
                    "WHERE namespace = :namespace AND NOT EXISTS "
                    "(SELECT 1 FROM jobs WHERE namespace = :namespace)"
                ),
                {"namespace": ns},
            )
            session.commit()
            if counter.rowcount > 0:
                logger.info("Reset complete for namespace %s", ns)
            else:
                logger.warning(
                    "Kept the job_id counter of namespace %s: "
                    "it has jobs that are not being reset",
                    ns,
                )
