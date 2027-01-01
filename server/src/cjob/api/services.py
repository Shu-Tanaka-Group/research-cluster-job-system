import logging
from collections.abc import Callable, Mapping
from typing import NamedTuple

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.orm import Session

from cjob.config import get_settings
from cjob.db import lock_namespace
from cjob.metrics import JOBS_COMPLETED_TOTAL, JOBS_SUBMITTED_TOTAL
from cjob.models import Job, JobEvent, UserJobCounter
from cjob.resource_utils import (
    MAX_INTEGER,
    count_placeable_pods,
    parse_cpu_millicores,
    parse_flavor_quota,
    parse_memory_mib,
)

from .schemas import (
    CancelResponse,
    DailyUsage,
    DeleteResponse,
    FlavorInfo,
    FlavorListResponse,
    FlavorNodeInfo,
    FlavorQuotaInfo,
    HoldResponse,
    JobDetailResponse,
    JobEventItem,
    JobListResponse,
    JobSubmitRequest,
    JobSubmitResponse,
    JobSummary,
    ReleaseResponse,
    ResourceQuota,
    ResourceSpec,
    SetResponse,
    SkippedItem,
    SweepSubmitRequest,
    UsageResponse,
)

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = {"SUCCEEDED", "FAILED", "CANCELLED"}
ACTIVE_STATUSES = {"QUEUED", "DISPATCHING", "DISPATCHED", "RUNNING", "HELD"}
CANCELLABLE_STATUSES = {"QUEUED", "DISPATCHING", "DISPATCHED", "RUNNING", "HELD"}
DELETABLE_STATUSES = {"SUCCEEDED", "FAILED", "CANCELLED"}
HOLDABLE_STATUSES = {"QUEUED"}

JOB_EVENT_DETAIL_LIMIT = 10
RELEASABLE_STATUSES = {"HELD"}
SETTABLE_STATUSES = {"QUEUED", "HELD"}
# Statuses counted toward MAX_QUEUED_JOBS_PER_NAMESPACE
COUNTED_STATUSES = {"QUEUED", "DISPATCHING", "DISPATCHED", "CANCELLED", "HELD"}


def allocate_job_id(session: Session, namespace: str) -> int:
    result = session.execute(
        text(
            "INSERT INTO user_job_counters (namespace, next_id) "
            "VALUES (:namespace, 2) "
            "ON CONFLICT (namespace) DO UPDATE "
            "SET next_id = user_job_counters.next_id + 1 "
            "RETURNING next_id - 1"
        ),
        {"namespace": namespace},
    )
    return result.scalar_one()


def _parse_positive(
    label: str, value: str, parse: Callable[[str], int], examples: str
) -> int:
    """Parse a requested quantity. Raises HTTPException if it is malformed or out of range."""
    from fastapi import HTTPException

    try:
        parsed = parse(value)
    except (ValueError, OverflowError):  # OverflowError: "inf" and huge numbers
        raise HTTPException(
            status_code=400,
            detail=f"{label} ({value}) has an invalid format (e.g., {examples})",
        ) from None
    if parsed <= 0:
        raise HTTPException(
            status_code=400,
            detail=f"{label} ({value}) must be greater than 0",
        )
    if parsed > MAX_INTEGER:  # jobs.cpu_millicores / memory_mib
        raise HTTPException(
            status_code=400,
            detail=f"{label} ({value}) is too large",
        )
    return parsed


def _fetch_flavor_quota(session: Session, flavor: str) -> dict[str, int] | None:
    """Fetch the nominalQuota of a flavor. None if it is not synced or cannot be parsed."""
    row = session.execute(
        text("SELECT flavor, cpu, memory, gpu FROM flavor_quotas WHERE flavor = :flavor"),
        {"flavor": flavor},
    ).mappings().first()
    return parse_flavor_quota(row) if row else None


def _fetch_flavor_nodes(session: Session, flavor: str) -> list[Mapping]:
    """Fetch {"cpu", "mem", "gpu"} of each node of a flavor. Empty if not synced."""
    return session.execute(
        text(
            "SELECT cpu_millicores AS cpu, memory_mib AS mem, gpu "
            "FROM node_resources WHERE flavor = :flavor"
        ),
        {"flavor": flavor},
    ).mappings().all()


class FlavorCapacity(NamedTuple):
    nodes: list[Mapping]  # see _fetch_flavor_nodes
    quota: dict[str, int] | None  # see _fetch_flavor_quota


def _validate_resources(
    session: Session, flavor: str, cpu: str, memory: str, gpu: int,
    time_limit_seconds: int,
) -> FlavorCapacity:
    """Validate resource format and lower bounds, flavor limits, node allocatable, quotas, and time limit bounds.

    All parameters must be fully resolved (no None defaults). Raises HTTPException on failure.
    Returns the capacity of the flavor for _validate_sweep_capacity.
    """
    from fastapi import HTTPException

    settings = get_settings()

    # Flavor existence check
    flavor_def = settings.get_flavor_definition(flavor)
    if flavor_def is None:
        available = ", ".join(f.name for f in settings.flavors)
        raise HTTPException(
            status_code=400,
            detail=f"The specified flavor '{flavor}' does not exist. Available flavors: {available}",
        )

    # Check format and range. Usage is computed from the requested values, so
    # out-of-range values would bypass resource limits and fair sharing
    # (docs/architecture/api.md section 2).
    req_cpu = _parse_positive("Requested CPU", cpu, parse_cpu_millicores, "2, 0.5, 500m")
    req_mem = _parse_positive("Requested memory", memory, parse_memory_mib, "4Gi, 500Mi")
    if gpu < 0:
        raise HTTPException(
            status_code=400,
            detail=f"Requested GPU ({gpu}) must be 0 or greater",
        )

    # Check resource exceeds max node allocatable (per-flavor)
    nodes = _fetch_flavor_nodes(session, flavor)

    # Fetch nominalQuota for the flavor
    quota = _fetch_flavor_quota(session, flavor)

    if nodes:
        effective_cpu = max(node["cpu"] for node in nodes)
        cpu_source = "maximum node capacity"
        effective_memory = max(node["mem"] for node in nodes)
        memory_source = "maximum node capacity"

        if quota:
            if quota["cpu"] < effective_cpu:
                effective_cpu = quota["cpu"]
                cpu_source = "quota"
            if quota["mem"] < effective_memory:
                effective_memory = quota["mem"]
                memory_source = "quota"

        if req_cpu > effective_cpu:
            raise HTTPException(
                status_code=400,
                detail=f"Requested CPU ({cpu}) exceeds the {cpu_source} "
                       f"({effective_cpu}m) for flavor '{flavor}'",
            )
        if req_mem > effective_memory:
            raise HTTPException(
                status_code=400,
                detail=f"Requested memory ({memory}) exceeds the {memory_source} "
                       f"({effective_memory}Mi) for flavor '{flavor}'",
            )

    # Check GPU resource
    if gpu > 0:
        if flavor_def.gpu_resource_name is None:
            raise HTTPException(
                status_code=400,
                detail=f"flavor '{flavor}' does not support GPU",
            )
        max_gpu = max((node["gpu"] for node in nodes), default=0)
        if max_gpu == 0:
            raise HTTPException(
                status_code=400,
                detail=f"No GPU nodes registered for flavor '{flavor}'",
            )
        effective_gpu = max_gpu
        gpu_source = "maximum node capacity"
        if quota and quota["gpu"] < effective_gpu:
            effective_gpu = quota["gpu"]
            gpu_source = "quota"
        if gpu > effective_gpu:
            raise HTTPException(
                status_code=400,
                detail=f"Requested GPU ({gpu}) exceeds the {gpu_source} "
                       f"({effective_gpu}) for flavor '{flavor}'",
            )

    # The limits above can come from different nodes
    if nodes and count_placeable_pods(nodes, req_cpu, req_mem, gpu) == 0:
        raise HTTPException(
            status_code=400,
            detail=f"Requested CPU ({cpu}), memory ({memory}), and GPU ({gpu}) do not fit together "
                   f"on any node for flavor '{flavor}'",
        )

    # Validate time_limit bounds
    if time_limit_seconds > settings.MAX_TIME_LIMIT_SECONDS:
        raise HTTPException(
            status_code=400,
            detail=f"time_limit_seconds must be {settings.MAX_TIME_LIMIT_SECONDS} seconds or less",
        )
    if time_limit_seconds <= 0:
        raise HTTPException(
            status_code=400,
            detail="time_limit_seconds must be 1 or greater",
        )

    return FlavorCapacity(nodes, quota)


def _validate_sweep_capacity(
    capacity: FlavorCapacity, flavor: str, cpu: str, memory: str, gpu: int, parallelism: int,
) -> None:
    """Validate that all parallel tasks of a sweep fit on the nodes at once.

    ``capacity`` is the result of _validate_resources for the same resources. Skipped
    when the flavor has no nodes in node_resources. Raises HTTPException on failure.
    See docs/architecture/api.md section 2.1.
    """
    from fastapi import HTTPException

    nodes, quota = capacity
    if not nodes:
        return

    req_cpu = parse_cpu_millicores(cpu)
    req_mem = parse_memory_mib(memory)

    # Check parallelism * per_pod_resource <= flavor total (capped by nominalQuota)
    limits = {res: sum(node[res] for node in nodes) for res in ("cpu", "mem", "gpu")}
    if quota:
        limits = {res: min(limits[res], quota[res]) for res in limits}

    for res, label, requested, unit in (
        ("cpu", "CPU", req_cpu, "m"),
        ("mem", "memory", req_mem, "Mi"),
        ("gpu", "GPU", gpu, ""),
    ):
        total = requested * parallelism
        if total > limits[res]:
            raise HTTPException(
                status_code=400,
                detail=f"parallelism × requested {label} ({total}{unit}) exceeds the total {label} "
                       f"({limits[res]}{unit}) for flavor '{flavor}'",
            )

    # The totals can suffice even though a node has no room for another task
    placeable = count_placeable_pods(nodes, req_cpu, req_mem, gpu)
    if parallelism > placeable:
        raise HTTPException(
            status_code=400,
            detail=f"parallelism ({parallelism}) exceeds the number of tasks that fit on the nodes "
                   f"({placeable}) for flavor '{flavor}'",
        )


def _validate_common(
    session: Session, namespace: str, resources: ResourceSpec,
    time_limit_seconds: int | None,
) -> tuple[int, str, FlavorCapacity]:
    """Shared validation for submit_job and submit_sweep.

    Returns (resolved_time_limit, resolved_flavor, capacity of the flavor).
    """
    from fastapi import HTTPException

    settings = get_settings()

    # Resolve flavor and time_limit
    flavor = resources.flavor or settings.DEFAULT_FLAVOR
    time_limit = time_limit_seconds if time_limit_seconds is not None else settings.DEFAULT_TIME_LIMIT_SECONDS

    lock_namespace(session, namespace)

    # Check for DELETING jobs (reset in progress)
    deleting_count = (
        session.query(func.count())
        .select_from(Job)
        .filter(Job.namespace == namespace, Job.status == "DELETING")
        .scalar()
    )
    if deleting_count > 0:
        raise HTTPException(
            status_code=409,
            detail="Cannot submit jobs while reset is in progress. Please wait and try again.",
        )

    # Check job count limit
    job_count = (
        session.query(func.count())
        .select_from(Job)
        .filter(Job.namespace == namespace, Job.status.in_(COUNTED_STATUSES))
        .scalar()
    )
    if job_count >= settings.MAX_QUEUED_JOBS_PER_NAMESPACE:
        raise HTTPException(
            status_code=429,
            detail=f"The maximum number of submittable jobs ({settings.MAX_QUEUED_JOBS_PER_NAMESPACE}) has been reached",
        )

    # Validate resources, GPU, and time limit
    capacity = _validate_resources(
        session, flavor, resources.cpu, resources.memory, resources.gpu, time_limit
    )

    return time_limit, flavor, capacity


def _resolve_image(flavor: str, image: str | None, fallback_image: str | None) -> str:
    """Resolve the Job Pod image.

    Priority: explicit --image > flavor default > submitting pod's image.
    Empty strings count as unset so that an old CLI (which always sends
    ``image``) keeps working while a new CLI can omit the field.
    See docs/architecture/api.md section 2.2.
    """
    from fastapi import HTTPException

    if image:
        return image

    flavor_def = get_settings().get_flavor_definition(flavor)
    if flavor_def and flavor_def.image:
        return flavor_def.image

    if fallback_image:
        return fallback_image

    raise HTTPException(
        status_code=400,
        detail=(
            f"Cannot resolve image. Specify it with --image, set a default image on flavor '{flavor}', "
            "or set CJOB_IMAGE / JUPYTER_IMAGE"
        ),
    )


def submit_job(
    session: Session, namespace: str, username: str, req: JobSubmitRequest
) -> JobSubmitResponse:
    from fastapi import HTTPException

    if not req.command:
        raise HTTPException(status_code=400, detail="command cannot be empty")

    settings = get_settings()
    time_limit, flavor, _ = _validate_common(
        session, namespace, req.resources, req.time_limit_seconds
    )
    image = _resolve_image(flavor, req.image, req.fallback_image)

    # Allocate job_id
    job_id = allocate_job_id(session, namespace)

    # Compute log_dir
    log_dir = f"{settings.LOG_BASE_DIR}/{job_id}"

    # Insert job
    job = Job(
        namespace=namespace,
        job_id=job_id,
        user=username,
        image=image,
        command=req.command,
        cwd=req.cwd,
        env_json=req.env,
        cpu=req.resources.cpu,
        memory=req.resources.memory,
        gpu=req.resources.gpu,
        flavor=flavor,
        time_limit_seconds=time_limit,
        status="QUEUED",
        log_dir=log_dir,
        cpu_millicores=parse_cpu_millicores(req.resources.cpu),
        memory_mib=parse_memory_mib(req.resources.memory),
    )
    session.add(job)

    # Record event
    event = JobEvent(
        namespace=namespace,
        job_id=job_id,
        event_type="SUBMITTED",
    )
    session.add(event)

    session.flush()
    JOBS_SUBMITTED_TOTAL.inc()

    return JobSubmitResponse(job_id=job_id, status="QUEUED")


def submit_sweep(
    session: Session, namespace: str, username: str, req: SweepSubmitRequest
) -> JobSubmitResponse:
    from fastapi import HTTPException

    if not req.command:
        raise HTTPException(status_code=400, detail="command cannot be empty")

    settings = get_settings()
    time_limit, flavor, capacity = _validate_common(
        session, namespace, req.resources, req.time_limit_seconds
    )
    image = _resolve_image(flavor, req.image, req.fallback_image)

    # Sweep-specific validation
    if req.completions < 1 or req.completions > settings.MAX_SWEEP_COMPLETIONS:
        raise HTTPException(
            status_code=400,
            detail=f"completions must be between 1 and {settings.MAX_SWEEP_COMPLETIONS}",
        )

    if req.parallelism < 1 or req.parallelism > req.completions:
        raise HTTPException(
            status_code=400,
            detail="parallelism must be between 1 and completions",
        )

    _validate_sweep_capacity(
        capacity, flavor, req.resources.cpu, req.resources.memory, req.resources.gpu,
        req.parallelism,
    )

    # Allocate job_id
    job_id = allocate_job_id(session, namespace)

    # Compute log_dir
    log_dir = f"{settings.LOG_BASE_DIR}/{job_id}"

    # Insert job
    job = Job(
        namespace=namespace,
        job_id=job_id,
        user=username,
        image=image,
        command=req.command,
        cwd=req.cwd,
        env_json=req.env,
        cpu=req.resources.cpu,
        memory=req.resources.memory,
        gpu=req.resources.gpu,
        flavor=flavor,
        time_limit_seconds=time_limit,
        status="QUEUED",
        log_dir=log_dir,
        completions=req.completions,
        parallelism=req.parallelism,
        succeeded_count=0,
        failed_count=0,
        cpu_millicores=parse_cpu_millicores(req.resources.cpu),
        memory_mib=parse_memory_mib(req.resources.memory),
    )
    session.add(job)

    # Record event
    event = JobEvent(
        namespace=namespace,
        job_id=job_id,
        event_type="SUBMITTED",
    )
    session.add(event)

    session.flush()
    JOBS_SUBMITTED_TOTAL.inc()

    return JobSubmitResponse(job_id=job_id, status="QUEUED")


def list_jobs(
    session: Session,
    namespace: str,
    status: str | None = None,
    flavor: str | None = None,
    time_limit_ge: int | None = None,
    time_limit_lt: int | None = None,
    limit: int | None = None,
    order: str = "asc",
) -> JobListResponse:
    settings = get_settings()
    base_query = session.query(Job).filter(Job.namespace == namespace)
    if status:
        base_query = base_query.filter(Job.status == status)
    if flavor:
        base_query = base_query.filter(Job.flavor == flavor)
    if time_limit_ge is not None:
        base_query = base_query.filter(Job.time_limit_seconds >= time_limit_ge)
    if time_limit_lt is not None:
        base_query = base_query.filter(Job.time_limit_seconds < time_limit_lt)

    total_count = base_query.count()

    # Always fetch newest first; limit selects the newest N jobs
    query = base_query.order_by(Job.job_id.desc())
    if limit:
        query = query.limit(limit)

    rows = query.all()

    # Sort for display
    if order != "desc":
        rows.sort(key=lambda j: j.job_id)

    jobs = [
        JobSummary(
            job_id=j.job_id,
            status=j.status,
            flavor=j.flavor,
            command=j.command,
            created_at=j.created_at,
            finished_at=j.finished_at,
            time_limit_seconds=j.time_limit_seconds,
            completions=j.completions,
            parallelism=j.parallelism,
            succeeded_count=j.succeeded_count,
            failed_count=j.failed_count,
        )
        for j in rows
    ]
    return JobListResponse(jobs=jobs, total_count=total_count, log_base_dir=settings.LOG_BASE_DIR)


def get_job(
    session: Session, namespace: str, job_id: int
) -> JobDetailResponse | None:
    job = session.get(Job, (namespace, job_id))
    if job is None:
        return None

    # Fetch the most recent job_events (limit + 1 to detect overflow), then
    # reverse so the response is ascending (old -> new) as documented in
    # docs/architecture/api.md §4.
    recent_rows = (
        session.query(JobEvent)
        .filter(JobEvent.namespace == namespace, JobEvent.job_id == job_id)
        .order_by(JobEvent.id.desc())
        .limit(JOB_EVENT_DETAIL_LIMIT + 1)
        .all()
    )
    if len(recent_rows) > JOB_EVENT_DETAIL_LIMIT:
        total_events = (
            session.query(func.count(JobEvent.id))
            .filter(
                JobEvent.namespace == namespace,
                JobEvent.job_id == job_id,
            )
            .scalar()
            or 0
        )
        earlier_events_count = max(0, total_events - JOB_EVENT_DETAIL_LIMIT)
        recent_rows = recent_rows[:JOB_EVENT_DETAIL_LIMIT]
    else:
        earlier_events_count = 0
    events = [
        JobEventItem(event_type=ev.event_type, created_at=ev.created_at)
        for ev in reversed(recent_rows)
    ]

    return JobDetailResponse(
        job_id=job.job_id,
        status=job.status,
        namespace=job.namespace,
        command=job.command,
        cwd=job.cwd,
        image=job.image,
        cpu=job.cpu,
        memory=job.memory,
        gpu=job.gpu,
        flavor=job.flavor,
        time_limit_seconds=job.time_limit_seconds,
        k8s_job_name=job.k8s_job_name,
        log_dir=job.log_dir,
        created_at=job.created_at,
        dispatched_at=job.dispatched_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        last_error=job.last_error,
        completions=job.completions,
        parallelism=job.parallelism,
        succeeded_count=job.succeeded_count,
        failed_count=job.failed_count,
        completed_indexes=job.completed_indexes,
        failed_indexes=job.failed_indexes,
        node_name=job.node_name.split(",") if job.node_name else None,
        retry_count=job.retry_count,
        retry_after=job.retry_after,
        events=events,
        earlier_events_count=earlier_events_count,
    )


def _change_statuses(
    session: Session, namespace: str, job_ids: list[int] | None,
    allowed: set[str], new_status: str, event_type: str,
) -> list[int]:
    """Move jobs whose status is in ``allowed`` to ``new_status``.

    ``job_ids`` of None means every job in the namespace. Returns the IDs of
    the changed jobs. The status check is part of the UPDATE so that a
    concurrent change by the Dispatcher, the Watcher or another request is not
    overwritten (docs/architecture/api.md section 5).
    """
    stmt = update(Job).where(Job.namespace == namespace, Job.status.in_(allowed))
    if job_ids is not None:
        stmt = stmt.where(Job.job_id.in_(job_ids))
    changed = sorted(
        session.scalars(
            stmt.values(status=new_status)
            .returning(Job.job_id)
            .execution_options(synchronize_session="fetch")
        )
    )
    for job_id in changed:
        session.add(
            JobEvent(namespace=namespace, job_id=job_id, event_type=event_type)
        )
    session.flush()
    return changed


def _describe_unchanged(session: Session, namespace: str, job_id: int) -> dict:
    """Describe a job that a conditional UPDATE or locking read did not match.

    The row may have been deleted (docs/architecture/api.md sections 5 and 11).
    """
    status = session.scalar(
        select(Job.status).where(Job.namespace == namespace, Job.job_id == job_id)
    )
    if status is None:
        return {"not_found": True}
    return {"job_id": job_id, "status": status, "skipped": True}


def _change_status(
    session: Session, namespace: str, job_id: int,
    allowed: set[str], new_status: str, event_type: str,
) -> dict:
    """Apply _change_statuses to one job and describe the outcome."""
    if _change_statuses(
        session, namespace, [job_id], allowed, new_status, event_type
    ):
        return {"job_id": job_id, "status": new_status}
    return _describe_unchanged(session, namespace, job_id)


def _apply_to_jobs(
    operation: Callable[[Session, str, int], dict],
    session: Session, namespace: str, job_ids: list[int],
) -> tuple[list[int], list[int], list[int]]:
    """Run a single-job operation on each job.

    Returns the IDs of the changed, skipped and missing jobs.
    """
    changed: list[int] = []
    skipped: list[int] = []
    not_found: list[int] = []
    for jid in job_ids:
        result = operation(session, namespace, jid)
        if result.get("not_found"):
            not_found.append(jid)
        elif result.get("skipped"):
            skipped.append(jid)
        else:
            changed.append(jid)
    return changed, skipped, not_found


def cancel_single(
    session: Session, namespace: str, job_id: int
) -> dict:
    result = _change_status(
        session, namespace, job_id, CANCELLABLE_STATUSES, "CANCELLED", "CANCELLED"
    )
    if not (result.get("not_found") or result.get("skipped")):
        JOBS_COMPLETED_TOTAL.labels(status="cancelled").inc()
    return result


def cancel_bulk(
    session: Session, namespace: str, job_ids: list[int]
) -> CancelResponse:
    cancelled, skipped, not_found = _apply_to_jobs(
        cancel_single, session, namespace, job_ids
    )
    return CancelResponse(cancelled=cancelled, skipped=skipped, not_found=not_found)


def hold_single(
    session: Session, namespace: str, job_id: int
) -> dict:
    return _change_status(
        session, namespace, job_id, HOLDABLE_STATUSES, "HELD", "HELD"
    )


def hold_bulk(
    session: Session, namespace: str, job_ids: list[int] | None
) -> HoldResponse:
    if job_ids is None:
        held = _change_statuses(
            session, namespace, None, HOLDABLE_STATUSES, "HELD", "HELD"
        )
        return HoldResponse(held=held, skipped=[], not_found=[])

    held, skipped, not_found = _apply_to_jobs(hold_single, session, namespace, job_ids)
    return HoldResponse(held=held, skipped=skipped, not_found=not_found)


def release_single(
    session: Session, namespace: str, job_id: int
) -> dict:
    return _change_status(
        session, namespace, job_id, RELEASABLE_STATUSES, "QUEUED", "RELEASED"
    )


def release_bulk(
    session: Session, namespace: str, job_ids: list[int] | None
) -> ReleaseResponse:
    if job_ids is None:
        released = _change_statuses(
            session, namespace, None, RELEASABLE_STATUSES, "QUEUED", "RELEASED"
        )
        return ReleaseResponse(released=released, skipped=[], not_found=[])

    released, skipped, not_found = _apply_to_jobs(release_single, session, namespace, job_ids)
    return ReleaseResponse(released=released, skipped=skipped, not_found=not_found)


def _resolve_set_image(job: Job, image: str | None, flavor: str | None, new_flavor: str) -> str:
    """Resolve the image for a set operation.

    An explicit --image always wins. Otherwise a flavor change re-resolves the
    image to the new flavor's default when it has one; without a flavor change
    the image is kept. See docs/architecture/api.md section 11.1.
    """
    if image:
        return image

    if flavor is not None:
        flavor_def = get_settings().get_flavor_definition(new_flavor)
        if flavor_def and flavor_def.image:
            return flavor_def.image

    return job.image


def set_single(
    session: Session, namespace: str, job_id: int,
    cpu: str | None, memory: str | None, gpu: int | None,
    flavor: str | None, image: str | None, time_limit_seconds: int | None,
) -> dict:
    # Lock the row until the commit. Otherwise a concurrent set could commit
    # between the read and the update, and the fields that are not given would be
    # written back with their old values (docs/architecture/api.md section 11).
    # populate_existing refreshes the job if the session has already loaded it.
    job = session.scalar(
        select(Job)
        .where(
            Job.namespace == namespace,
            Job.job_id == job_id,
            Job.status.in_(SETTABLE_STATUSES),
        )
        .with_for_update(key_share=True)  # FOR NO KEY UPDATE
        .execution_options(populate_existing=True)
    )
    if job is None:
        return _describe_unchanged(session, namespace, job_id)

    # Merge: use new value if provided, else keep existing
    new_cpu = cpu if cpu is not None else job.cpu
    new_memory = memory if memory is not None else job.memory
    new_gpu = gpu if gpu is not None else job.gpu
    new_flavor = flavor if flavor is not None else job.flavor
    new_time_limit = time_limit_seconds if time_limit_seconds is not None else job.time_limit_seconds
    new_image = _resolve_set_image(job, image, flavor, new_flavor)

    # Validate the merged resource set
    capacity = _validate_resources(
        session, new_flavor, new_cpu, new_memory, new_gpu, new_time_limit
    )
    if job.completions is not None:
        _validate_sweep_capacity(
            capacity, new_flavor, new_cpu, new_memory, new_gpu, job.parallelism
        )

    new_values = {
        "cpu": new_cpu, "memory": new_memory, "gpu": new_gpu,
        "flavor": new_flavor, "image": new_image, "time_limit_seconds": new_time_limit,
    }
    changes = {
        field: {"old": getattr(job, field), "new": value}
        for field, value in new_values.items()
        if value != getattr(job, field)
    }

    for field, value in new_values.items():
        setattr(job, field, value)
    job.cpu_millicores = parse_cpu_millicores(new_cpu)
    job.memory_mib = parse_memory_mib(new_memory)

    session.add(
        JobEvent(namespace=namespace, job_id=job_id, event_type="SET", payload_json=changes)
    )
    session.flush()

    return {
        "job_id": job_id,
        "status": job.status,
        "image": new_image if "image" in changes else None,
    }


def set_bulk(
    session: Session, namespace: str, job_ids: list[int],
    cpu: str | None, memory: str | None, gpu: int | None,
    flavor: str | None, image: str | None, time_limit_seconds: int | None,
) -> SetResponse:
    """Apply the same change to each job.

    If any job fails validation, raises HTTPException that lists every failed job,
    and the caller must roll back (docs/architecture/api.md section 12).
    """
    from fastapi import HTTPException

    modified = []
    skipped = []
    not_found = []
    new_images: set[str] = set()
    failed: dict[str, list[int]] = {}  # reason -> job IDs

    for jid in job_ids:
        try:
            result = set_single(
                session, namespace, jid, cpu, memory, gpu, flavor, image, time_limit_seconds
            )
        except HTTPException as e:
            failed.setdefault(e.detail, []).append(jid)
            continue
        if result.get("not_found"):
            not_found.append(jid)
        elif result.get("skipped"):
            skipped.append(jid)
        else:
            modified.append(jid)
            if result.get("image"):
                new_images.add(result["image"])

    if failed:
        lines = ["No jobs were modified because of validation errors"]
        for reason, ids in failed.items():
            label = "Job" if len(ids) == 1 else "Jobs"
            lines.append(f"{label} {', '.join(map(str, ids))}: {reason}")
        raise HTTPException(status_code=400, detail="\n".join(lines))

    # Every job receives the same flavor/image, so a change can only produce a
    # single value. Report nothing if that ever fails to hold.
    changed_image = new_images.pop() if len(new_images) == 1 else None

    return SetResponse(
        modified=modified, skipped=skipped, not_found=not_found, image=changed_image
    )


def delete_jobs(
    session: Session, namespace: str, job_ids: list[int] | None
) -> DeleteResponse:
    """Delete completed jobs. ``job_ids`` of None means every completed job.

    The status check is part of the DELETE so that a job that a concurrent reset
    marked as DELETING is left to the Watcher (docs/architecture/api.md section 13).
    Given IDs are deleted one by one because PostgreSQL limits the number of
    parameters of a statement.
    """
    stmt = (
        delete(Job)
        .where(Job.namespace == namespace, Job.status.in_(DELETABLE_STATUSES))
        .returning(Job.job_id, Job.log_dir)
        .execution_options(synchronize_session="fetch")
    )
    deleted = []
    skipped = []
    not_found = []

    if job_ids is None:
        deleted = sorted(session.execute(stmt).tuples())
    else:
        for jid in job_ids:
            row = session.execute(stmt.where(Job.job_id == jid)).tuples().first()
            if row is not None:
                deleted.append(row)
                continue
            status = session.scalar(
                select(Job.status).where(
                    Job.namespace == namespace, Job.job_id == jid
                )
            )
            if status is None:
                not_found.append(jid)
            else:
                # A completed status here means that the job finished after the DELETE.
                reason = {"DELETING": "deleting", "HELD": "held"}.get(status, "running")
                skipped.append(SkippedItem(job_id=jid, reason=reason))

    return DeleteResponse(
        deleted=[jid for jid, _ in deleted],
        skipped=skipped,
        not_found=not_found,
        log_dirs=[log_dir for _, log_dir in deleted if log_dir],
    )


def reset(session: Session, namespace: str) -> tuple[int, dict]:
    lock_namespace(session, namespace)

    # Check for DELETING jobs (previous reset still in progress)
    deleting_count = (
        session.query(func.count())
        .select_from(Job)
        .filter(Job.namespace == namespace, Job.status == "DELETING")
        .scalar()
    )
    if deleting_count > 0:
        return 409, {
            "message": "Cannot re-run reset because a reset is in progress. Please wait and try again."
        }

    # Check for active jobs
    active_jobs = (
        session.query(Job.job_id)
        .filter(Job.namespace == namespace, Job.status.in_(ACTIVE_STATUSES))
        .all()
    )
    if active_jobs:
        return 409, {
            "message": "Cannot reset because there are incomplete jobs",
            "blocking_job_ids": [j.job_id for j in active_jobs],
        }

    # Mark all jobs as DELETING
    session.query(Job).filter(
        Job.namespace == namespace,
        Job.status.in_(TERMINAL_STATUSES),
    ).update({"status": "DELETING"}, synchronize_session="fetch")

    return 202, {"status": "accepted"}


def get_usage(session: Session, namespace: str) -> UsageResponse:
    settings = get_settings()
    window_days = settings.FAIR_SHARE_WINDOW_DAYS

    result = session.execute(
        text(
            "SELECT usage_date, "
            "  SUM(cpu_millicores_seconds) AS cpu_millicores_seconds, "
            "  SUM(memory_mib_seconds) AS memory_mib_seconds, "
            "  SUM(gpu_seconds) AS gpu_seconds "
            "FROM namespace_daily_usage "
            "WHERE namespace = :namespace "
            "  AND usage_date > CURRENT_DATE - :window_days "
            "GROUP BY usage_date "
            "ORDER BY usage_date ASC"
        ),
        {"namespace": namespace, "window_days": window_days},
    )

    daily = []
    total_cpu = 0
    total_mem = 0
    total_gpu = 0
    for row in result.mappings():
        cpu = row["cpu_millicores_seconds"]
        mem = row["memory_mib_seconds"]
        gpu = row["gpu_seconds"]
        daily.append(DailyUsage(
            date=str(row["usage_date"]),
            cpu_millicores_seconds=cpu,
            memory_mib_seconds=mem,
            gpu_seconds=gpu,
        ))
        total_cpu += cpu
        total_mem += mem
        total_gpu += gpu

    quota_row = session.execute(
        text(
            "SELECT hard_cpu_millicores, hard_memory_mib, hard_gpu, hard_count, "
            "       used_cpu_millicores, used_memory_mib, used_gpu, used_count "
            "FROM namespace_resource_quotas "
            "WHERE namespace = :namespace"
        ),
        {"namespace": namespace},
    ).mappings().first()

    resource_quota = ResourceQuota(**quota_row) if quota_row else None

    return UsageResponse(
        window_days=window_days,
        daily=daily,
        total_cpu_millicores_seconds=total_cpu,
        total_memory_mib_seconds=total_mem,
        total_gpu_seconds=total_gpu,
        resource_quota=resource_quota,
    )


def list_flavors(session: Session) -> FlavorListResponse:
    settings = get_settings()

    # Fetch all nodes grouped by flavor
    result = session.execute(
        text(
            "SELECT node_name, cpu_millicores, memory_mib, gpu, flavor "
            "FROM node_resources "
            "ORDER BY flavor, node_name"
        )
    )
    nodes_by_flavor: dict[str, list[FlavorNodeInfo]] = {}
    for row in result.mappings():
        nodes_by_flavor.setdefault(row["flavor"], []).append(
            FlavorNodeInfo(
                node_name=row["node_name"],
                cpu_millicores=row["cpu_millicores"],
                memory_mib=row["memory_mib"],
                gpu=row["gpu"],
            )
        )

    # Fetch flavor quotas
    quota_result = session.execute(
        text("SELECT flavor, cpu, memory, gpu FROM flavor_quotas")
    )
    quotas_by_flavor: dict[str, FlavorQuotaInfo] = {}
    for row in quota_result.mappings():
        quotas_by_flavor[row["flavor"]] = FlavorQuotaInfo(
            cpu=row["cpu"],
            memory=row["memory"],
            gpu=row["gpu"],
        )

    flavors = []
    for flavor_def in settings.flavors:
        flavors.append(FlavorInfo(
            name=flavor_def.name,
            has_gpu=flavor_def.gpu_resource_name is not None,
            image=flavor_def.image,
            nodes=nodes_by_flavor.get(flavor_def.name, []),
            quota=quotas_by_flavor.get(flavor_def.name),
        ))

    return FlavorListResponse(
        flavors=flavors,
        default_flavor=settings.DEFAULT_FLAVOR,
    )
