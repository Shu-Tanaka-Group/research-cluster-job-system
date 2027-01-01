import logging
import math
import time
from collections import defaultdict
from datetime import datetime, timezone

from sqlalchemy import select, text, tuple_
from sqlalchemy.orm import Session

from cjob.config import Settings
from cjob.metrics import JOBS_COMPLETED_TOTAL
from cjob.models import Job, JobEvent
from cjob.resource_utils import count_placeable_pods, parse_flavor_quota

logger = logging.getLogger(__name__)


def _cleanup_old_usage(session: Session, settings: Settings):
    """Delete namespace_daily_usage rows outside the retention window."""
    session.execute(
        text(
            "DELETE FROM namespace_daily_usage "
            "WHERE usage_date <= CURRENT_DATE - :retention_days"
        ),
        {"retention_days": settings.USAGE_RETENTION_DAYS},
    )
    session.commit()


def _fetch_flavor_caps(
    session: Session,
) -> dict[str, dict[str, float]]:
    """Fetch per-flavor capacity and DRF weight.

    For each flavor, takes MIN(allocatable total, nominalQuota) as capacity
    and stores drf_weight separately.  If flavor_quotas is empty (Watcher not
    yet synced), falls back to raw allocatable totals with weight 1.0.  A quota
    that cannot be parsed is ignored, but its drf_weight is still used.
    Returns empty dict when node_resources is empty (DRF disabled).
    """
    # Per-flavor allocatable from node_resources
    alloc_rows = session.execute(
        text(
            "SELECT flavor, "
            "  COALESCE(SUM(cpu_millicores), 0) AS total_cpu, "
            "  COALESCE(SUM(memory_mib), 0) AS total_memory, "
            "  COALESCE(SUM(gpu), 0) AS total_gpu "
            "FROM node_resources "
            "GROUP BY flavor"
        )
    ).mappings().all()

    if not alloc_rows:
        return {}

    # Per-flavor nominalQuota and drf_weight from flavor_quotas
    quota_rows = session.execute(
        text("SELECT flavor, cpu, memory, gpu, drf_weight FROM flavor_quotas")
    ).mappings().all()

    quotas = {row["flavor"]: parse_flavor_quota(row) for row in quota_rows}
    weights = {row["flavor"]: float(row["drf_weight"]) for row in quota_rows}

    caps: dict[str, dict[str, float]] = {}
    for row in alloc_rows:
        flavor = row["flavor"]
        cap = {
            "cpu": row["total_cpu"],
            "mem": row["total_memory"],
            "gpu": row["total_gpu"],
        }
        quota = quotas.get(flavor) or cap
        caps[flavor] = {res: float(min(cap[res], quota[res])) for res in cap}
        caps[flavor]["weight"] = weights.get(flavor, 1.0)

    return caps


def fetch_dispatchable_jobs(session: Session, settings: Settings) -> list[Job]:
    """Fetch up to batch_size QUEUED jobs, round-robin across namespaces.

    Uses DRF (Dominant Resource Fairness) to prioritise namespaces with
    lower cumulative resource consumption over a sliding window.
    """
    _cleanup_old_usage(session, settings)

    flavor_caps = _fetch_flavor_caps(session)

    # If node_resources is empty (Watcher not yet running), fall back to
    # simple namespace-name ordering without DRF.
    if not flavor_caps:
        logger.debug("node_resources is empty; DRF disabled, using namespace order")
        result = session.execute(
            text(
                "WITH active AS ("
                "  SELECT namespace, flavor, COUNT(*) AS active_count"
                "  FROM jobs"
                "  WHERE status IN ('DISPATCHING', 'DISPATCHED', 'RUNNING')"
                "  GROUP BY namespace, flavor"
                "), "
                "queued AS ("
                "  SELECT *,"
                "    ROW_NUMBER() OVER ("
                "      PARTITION BY namespace ORDER BY created_at ASC"
                "    ) AS rn,"
                "    ROW_NUMBER() OVER ("
                "      PARTITION BY namespace, flavor ORDER BY created_at ASC"
                "    ) AS flavor_rn"
                "  FROM jobs"
                "  WHERE status = 'QUEUED'"
                "    AND (retry_after IS NULL OR retry_after <= NOW())"
                ") "
                "SELECT q.* FROM queued q"
                "  LEFT JOIN active a"
                "    ON q.namespace = a.namespace AND q.flavor = a.flavor"
                "  LEFT JOIN namespace_weights w ON q.namespace = w.namespace "
                "WHERE COALESCE(a.active_count, 0) < :dispatch_limit "
                "  AND q.flavor_rn <= :dispatch_limit - COALESCE(a.active_count, 0) "
                "  AND COALESCE(w.weight, 1) > 0 "
                "ORDER BY CEIL(q.rn * 1.0 / :round_size) ASC, "
                "  q.namespace ASC, "
                "  q.rn ASC "
                "LIMIT :fetch_limit"
            ),
            {
                "dispatch_limit": settings.DISPATCH_BUDGET_PER_NAMESPACE,
                "fetch_limit": (
                    settings.DISPATCH_BATCH_SIZE * settings.DISPATCH_FETCH_MULTIPLIER
                ),
                "round_size": settings.DISPATCH_ROUND_SIZE,
            },
        )
    else:
        # Build VALUES clause for per-flavor capacities
        values_parts = []
        params: dict = {
            "dispatch_limit": settings.DISPATCH_BUDGET_PER_NAMESPACE,
            "fetch_limit": (
                settings.DISPATCH_BATCH_SIZE * settings.DISPATCH_FETCH_MULTIPLIER
            ),
            "round_size": settings.DISPATCH_ROUND_SIZE,
            "window_days": settings.FAIR_SHARE_WINDOW_DAYS,
        }
        for i, (flavor, cap) in enumerate(flavor_caps.items()):
            if i == 0:
                # First row needs explicit CAST to define column types
                row = (
                    f"(CAST(:f_{i} AS TEXT), CAST(:cpu_{i} AS FLOAT),"
                    f" CAST(:mem_{i} AS FLOAT), CAST(:gpu_{i} AS FLOAT),"
                    f" CAST(:w_{i} AS FLOAT))"
                )
            else:
                row = f"(:f_{i}, :cpu_{i}, :mem_{i}, :gpu_{i}, :w_{i})"
            values_parts.append(row)
            params[f"f_{i}"] = flavor
            params[f"cpu_{i}"] = cap["cpu"]
            params[f"mem_{i}"] = cap["mem"]
            params[f"gpu_{i}"] = cap["gpu"]
            params[f"w_{i}"] = cap["weight"]
        values_sql = ", ".join(values_parts)

        result = session.execute(
            text(
                f"WITH flavor_caps(flavor, cap_cpu, cap_mem, cap_gpu, w) AS ("
                f"  VALUES {values_sql}"
                f"), "
                "active AS ("
                "  SELECT namespace, flavor, COUNT(*) AS active_count"
                "  FROM jobs"
                "  WHERE status IN ('DISPATCHING', 'DISPATCHED', 'RUNNING')"
                "  GROUP BY namespace, flavor"
                "), "
                "queued AS ("
                "  SELECT *,"
                "    ROW_NUMBER() OVER ("
                "      PARTITION BY namespace ORDER BY created_at ASC"
                "    ) AS rn,"
                "    ROW_NUMBER() OVER ("
                "      PARTITION BY namespace, flavor ORDER BY created_at ASC"
                "    ) AS flavor_rn"
                "  FROM jobs"
                "  WHERE status = 'QUEUED'"
                "    AND (retry_after IS NULL OR retry_after <= NOW())"
                "), "
                "usage AS ("
                "  SELECT u.namespace, u.flavor,"
                "    SUM(u.cpu_millicores_seconds) AS cpu_ms,"
                "    SUM(u.memory_mib_seconds) AS mem_ms,"
                "    SUM(u.gpu_seconds) AS gpu_s"
                "  FROM namespace_daily_usage u"
                "  WHERE u.usage_date > CURRENT_DATE - :window_days"
                "  GROUP BY u.namespace, u.flavor"
                "), "
                "in_flight AS ("
                "  SELECT j.namespace, j.flavor,"
                "    SUM(j.time_limit_seconds::BIGINT * j.cpu_millicores"
                "        * CASE WHEN j.completions IS NOT NULL THEN j.parallelism ELSE 1 END"
                "    ) AS cpu_ms,"
                "    SUM(j.time_limit_seconds::BIGINT * j.memory_mib"
                "        * CASE WHEN j.completions IS NOT NULL THEN j.parallelism ELSE 1 END"
                "    ) AS mem_ms,"
                "    SUM(j.time_limit_seconds::BIGINT * j.gpu"
                "        * CASE WHEN j.completions IS NOT NULL THEN j.parallelism ELSE 1 END"
                "    ) AS gpu_s"
                "  FROM jobs j"
                "  WHERE j.status IN ('DISPATCHING', 'DISPATCHED')"
                "  GROUP BY j.namespace, j.flavor"
                "), "
                "drf_scores AS ("
                "  SELECT nfc.namespace,"
                "    SUM("
                "      GREATEST("
                "        nfc.total_cpu / NULLIF(fc.cap_cpu, 0),"
                "        nfc.total_mem / NULLIF(fc.cap_mem, 0),"
                "        nfc.total_gpu / NULLIF(fc.cap_gpu, 0)"
                "      ) * fc.w"
                "    ) AS drf_score"
                "  FROM ("
                "    SELECT COALESCE(u.namespace, inf.namespace) AS namespace,"
                "           COALESCE(u.flavor, inf.flavor) AS flavor,"
                "           COALESCE(u.cpu_ms, 0) + COALESCE(inf.cpu_ms, 0) AS total_cpu,"
                "           COALESCE(u.mem_ms, 0) + COALESCE(inf.mem_ms, 0) AS total_mem,"
                "           COALESCE(u.gpu_s, 0) + COALESCE(inf.gpu_s, 0) AS total_gpu"
                "    FROM usage u"
                "    FULL OUTER JOIN in_flight inf"
                "      ON u.namespace = inf.namespace AND u.flavor = inf.flavor"
                "  ) nfc"
                "  JOIN flavor_caps fc ON nfc.flavor = fc.flavor"
                "  GROUP BY nfc.namespace"
                ") "
                "SELECT q.* FROM queued q"
                "  LEFT JOIN active a"
                "    ON q.namespace = a.namespace AND q.flavor = a.flavor"
                "  LEFT JOIN drf_scores d ON q.namespace = d.namespace"
                "  LEFT JOIN namespace_weights w ON q.namespace = w.namespace "
                "WHERE COALESCE(a.active_count, 0) < :dispatch_limit "
                "  AND q.flavor_rn <= :dispatch_limit - COALESCE(a.active_count, 0) "
                "  AND COALESCE(w.weight, 1) > 0 "
                "ORDER BY CEIL(q.rn * 1.0 / :round_size) ASC, "
                "  COALESCE(d.drf_score, 0)"
                "    / COALESCE(w.weight, 1) ASC NULLS FIRST, "
                "  q.namespace ASC, "
                "  q.rn ASC "
                "LIMIT :fetch_limit"
            ),
            params,
        )

    jobs = []
    for row in result.mappings():
        job = session.get(Job, (row["namespace"], row["job_id"]))
        if job is not None:
            jobs.append(job)
    return jobs


def cas_update_to_dispatching(
    session: Session, namespace: str, job_id: int
) -> bool:
    """CAS update: QUEUED -> DISPATCHING. Returns True if successful."""
    result = session.execute(
        text(
            "UPDATE jobs SET status = 'DISPATCHING' "
            "WHERE namespace = :namespace AND job_id = :job_id AND status = 'QUEUED'"
        ),
        {"namespace": namespace, "job_id": job_id},
    )
    session.flush()
    return result.rowcount > 0


def mark_dispatched(
    session: Session, namespace: str, job_id: int, k8s_job_name: str
) -> bool:
    """Mark job as DISPATCHED after K8s Job creation success."""
    result = session.execute(
        text(
            "UPDATE jobs SET status = 'DISPATCHED', "
            "k8s_job_name = :k8s_job_name, dispatched_at = NOW() "
            "WHERE namespace = :namespace AND job_id = :job_id "
            "AND status = 'DISPATCHING'"
        ),
        {"namespace": namespace, "job_id": job_id, "k8s_job_name": k8s_job_name},
    )
    if result.rowcount > 0:
        session.add(
            JobEvent(namespace=namespace, job_id=job_id, event_type="DISPATCHED")
        )
    session.flush()
    return result.rowcount > 0


def mark_failed(
    session: Session, namespace: str, job_id: int, error: str
) -> bool:
    """Mark job as FAILED (permanent error or max retries exceeded)."""
    result = session.execute(
        text(
            "UPDATE jobs SET status = 'FAILED', "
            "finished_at = NOW(), last_error = :error "
            "WHERE namespace = :namespace AND job_id = :job_id "
            "AND status = 'DISPATCHING'"
        ),
        {"namespace": namespace, "job_id": job_id, "error": error},
    )
    if result.rowcount > 0:
        JOBS_COMPLETED_TOTAL.labels(status="failed").inc()
        session.add(
            JobEvent(
                namespace=namespace,
                job_id=job_id,
                event_type="FAILED",
                payload_json={"error": error},
            )
        )
    session.flush()
    return result.rowcount > 0


def increment_retry(
    session: Session, namespace: str, job_id: int, retry_interval_sec: int
) -> bool:
    """Increment retry count and set retry_after, reverting to QUEUED."""
    result = session.execute(
        text(
            "UPDATE jobs SET "
            "retry_count = retry_count + 1, "
            "retry_after = NOW() + MAKE_INTERVAL(secs => :interval), "
            "status = 'QUEUED' "
            "WHERE namespace = :namespace AND job_id = :job_id "
            "AND status = 'DISPATCHING'"
        ),
        {"namespace": namespace, "job_id": job_id, "interval": retry_interval_sec},
    )
    if result.rowcount > 0:
        session.add(
            JobEvent(namespace=namespace, job_id=job_id, event_type="RETRY")
        )
    session.flush()
    return result.rowcount > 0


def defer_to_queue(
    session: Session, namespace: str, job_id: int, defer_sec: int
) -> bool:
    """Revert DISPATCHING -> QUEUED without consuming the retry budget.

    Used when a dispatch attempt fails due to a transient race that is
    not the job's fault (e.g. stale ResourceQuota cache causing K8s
    admission to reject with 403 exceeded quota). ``retry_count`` is
    intentionally left unchanged; only ``retry_after`` is set so the
    dispatcher waits for the next cache sync before re-attempting.
    See docs/architecture/dispatcher.md §2.5.
    """
    result = session.execute(
        text(
            "UPDATE jobs SET "
            "retry_after = NOW() + MAKE_INTERVAL(secs => :interval), "
            "status = 'QUEUED' "
            "WHERE namespace = :namespace AND job_id = :job_id "
            "AND status = 'DISPATCHING'"
        ),
        {"namespace": namespace, "job_id": job_id, "interval": defer_sec},
    )
    if result.rowcount > 0:
        session.add(
            JobEvent(namespace=namespace, job_id=job_id, event_type="DEFERRED")
        )
    session.flush()
    return result.rowcount > 0


def fetch_stalled_jobs(session: Session, threshold_sec: int) -> list[Job]:
    """Fetch jobs stalled for want of resources (dispatcher.md §2.4.2).

    Two shapes of stall count:

    1. Still DISPATCHED and waiting longer than ``threshold_sec``.
    2. Requeued by the Watcher's DISPATCHED stall guard and waiting out its
       backoff (``unschedulable_count > 0`` and ``retry_after`` in the
       future). Without this clause the stall signal would vanish the moment
       the guard requeues a job, pausing gap filling for that
       ``(namespace, flavor)`` and letting small jobs overtake the large job
       gap filling exists to protect. ``unschedulable_count`` distinguishes
       these from the short-lived ``RETRY`` / ``DEFERRED`` backoffs, which are
       not resource stalls.
    """
    result = session.execute(
        text(
            "SELECT namespace, job_id FROM jobs "
            "WHERE (status = 'DISPATCHED' "
            "       AND dispatched_at <= NOW() "
            "           - MAKE_INTERVAL(secs => :threshold)) "
            "   OR (status = 'QUEUED' "
            "       AND unschedulable_count > 0 "
            "       AND retry_after > NOW())"
        ),
        {"threshold": threshold_sec},
    )
    jobs = []
    for row in result.mappings():
        job = session.get(Job, (row["namespace"], row["job_id"]))
        if job is not None:
            jobs.append(job)
    return jobs


def estimate_shortest_remaining(
    session: Session, namespace: str, flavor: str
) -> int | None:
    """Estimate the shortest remaining time (seconds) among RUNNING jobs.

    Scoped to the same (namespace, flavor) so that only jobs competing
    for the same resource pool are considered.
    Returns None if there are no RUNNING jobs with a known started_at.
    """
    result = session.execute(
        text(
            "SELECT MIN("
            "  EXTRACT(EPOCH FROM "
            "    (started_at + MAKE_INTERVAL(secs => time_limit_seconds)) - NOW()"
            "  )"
            ") AS min_remaining "
            "FROM jobs "
            "WHERE namespace = :namespace "
            "  AND flavor = :flavor "
            "  AND status = 'RUNNING' "
            "  AND started_at IS NOT NULL"
        ),
        {"namespace": namespace, "flavor": flavor},
    )
    row = result.mappings().first()
    if row is None or row["min_remaining"] is None:
        return None
    remaining = int(row["min_remaining"])
    return max(remaining, 0)


def _estimate_next_release(
    session: Session, namespace: str, flavor: str, stalled: set[tuple[str, int]]
) -> float:
    """Estimate the seconds until a job of (namespace, flavor) frees its resources.

    Considers the RUNNING jobs and the dispatched ones, which will soon be
    RUNNING unless they are in ``stalled``, the (namespace, job_id) of the
    stalled jobs. Returns infinity if there are none.
    See docs/architecture/dispatcher.md §2.6.7.
    """
    in_flight = session.execute(
        select(Job.job_id, Job.time_limit_seconds).where(
            Job.namespace == namespace,
            Job.flavor == flavor,
            Job.status.in_(("DISPATCHING", "DISPATCHED")),
        )
    )
    limits = [
        row.time_limit_seconds for row in in_flight
        if (namespace, row.job_id) not in stalled
    ]
    remaining = estimate_shortest_remaining(session, namespace, flavor)
    if remaining is not None:
        limits.append(remaining)
    return min(limits, default=math.inf)


def estimate_available_cluster_resources(
    session: Session, settings: Settings
) -> dict[str, dict[str, int]]:
    """Estimate available ClusterQueue resources per flavor.

    Returns a dict mapping flavor name to available {cpu, mem, gpu}.
    Flavors not in flavor_quotas, and flavors whose quota cannot be parsed, are
    omitted (treated as unrestricted).
    """
    # Load nominalQuota per flavor from flavor_quotas table
    quota_rows = session.execute(
        text("SELECT flavor, cpu, memory, gpu FROM flavor_quotas")
    ).mappings().all()

    if not quota_rows:
        return {}

    quotas: dict[str, dict[str, int]] = {}
    for row in quota_rows:
        quota = parse_flavor_quota(row)
        if quota is not None:
            quotas[row["flavor"]] = quota

    # Sum resources consumed by RUNNING jobs per flavor
    running_rows = session.execute(
        text(
            "SELECT flavor, "
            "  SUM(cpu_millicores"
            "    * CASE WHEN completions IS NOT NULL THEN parallelism ELSE 1 END"
            "  ) AS total_cpu, "
            "  SUM(memory_mib"
            "    * CASE WHEN completions IS NOT NULL THEN parallelism ELSE 1 END"
            "  ) AS total_mem, "
            "  SUM(gpu"
            "    * CASE WHEN completions IS NOT NULL THEN parallelism ELSE 1 END"
            "  ) AS total_gpu "
            "FROM jobs "
            "WHERE status = 'RUNNING' "
            "GROUP BY flavor"
        )
    ).mappings().all()

    running: dict[str, dict[str, int]] = {}
    for row in running_rows:
        running[row["flavor"]] = {
            "cpu": int(row["total_cpu"] or 0),
            "mem": int(row["total_mem"] or 0),
            "gpu": int(row["total_gpu"] or 0),
        }

    available: dict[str, dict[str, int]] = {}
    for flavor, quota in quotas.items():
        used = running.get(flavor, {"cpu": 0, "mem": 0, "gpu": 0})
        available[flavor] = {
            "cpu": max(quota["cpu"] - used["cpu"], 0),
            "mem": max(quota["mem"] - used["mem"], 0),
            "gpu": max(quota["gpu"] - used["gpu"], 0),
        }

    return available


def apply_gap_filling(
    session: Session, candidates: list[Job], settings: Settings
) -> list[Job]:
    """Filter dispatch candidates based on gap filling logic.

    When stalled jobs (DISPATCHED for too long) exist in a namespace,
    only dispatch QUEUED jobs whose time_limit_seconds fits within the
    estimated remaining time of RUNNING jobs AND whose resource
    requirements fit within available ClusterQueue resources.
    """
    if not settings.GAP_FILLING_ENABLED:
        return candidates

    stalled = fetch_stalled_jobs(session, settings.GAP_FILLING_STALL_THRESHOLD_SEC)
    stalled_keys = {(job.namespace, job.flavor) for job in stalled}

    if not stalled_keys:
        return candidates

    available = estimate_available_cluster_resources(session, settings)

    result = [c for c in candidates if (c.namespace, c.flavor) not in stalled_keys]

    for ns, flv in stalled_keys:
        key_candidates = [
            c for c in candidates if c.namespace == ns and c.flavor == flv
        ]
        if not key_candidates:
            continue

        remaining = estimate_shortest_remaining(session, ns, flv)

        for c in key_candidates:
            # Time check: skip if remaining is known and job doesn't fit.
            # When remaining is None (no RUNNING jobs), skip time check
            # to avoid deadlock.
            if remaining is not None and c.time_limit_seconds > remaining:
                logger.debug(
                    "Gap filling: holding %s/%d (time_limit=%ds > remaining=%ds)",
                    ns, c.job_id, c.time_limit_seconds, remaining,
                )
                continue

            # Resource check: skip if job exceeds available cluster resources.
            multiplier = c.parallelism if c.completions is not None else 1
            job_cpu = c.cpu_millicores * multiplier
            job_mem = c.memory_mib * multiplier
            job_gpu = c.gpu * multiplier

            flavor_avail = available.get(c.flavor)
            if flavor_avail is not None:
                if (job_cpu > flavor_avail["cpu"]
                        or job_mem > flavor_avail["mem"]
                        or job_gpu > flavor_avail["gpu"]):
                    logger.debug(
                        "Gap filling: holding %s/%d "
                        "(resource exceeds available for flavor=%s)",
                        ns, c.job_id, c.flavor,
                    )
                    continue
                # Track cumulative dispatch within this pass
                flavor_avail["cpu"] -= job_cpu
                flavor_avail["mem"] -= job_mem
                flavor_avail["gpu"] -= job_gpu

            result.append(c)

    return result


def filter_by_resource_quota(
    session: Session, candidates: list[Job]
) -> list[Job]:
    """Filter dispatch candidates by namespace ResourceQuota remaining capacity.

    Jobs whose resource requirements exceed the remaining ResourceQuota
    are excluded (left in QUEUED). Namespaces without a quota row are
    treated as unrestricted.
    """
    if not candidates:
        return candidates

    # Load quota data for candidate namespaces
    candidate_namespaces = list({c.namespace for c in candidates})
    ph = ", ".join(f":n{i}" for i in range(len(candidate_namespaces)))
    params = {f"n{i}": ns for i, ns in enumerate(candidate_namespaces)}
    rows = session.execute(
        text(
            f"SELECT namespace, hard_cpu_millicores, hard_memory_mib, hard_gpu, "
            f"used_cpu_millicores, used_memory_mib, used_gpu, "
            f"hard_count, used_count "
            f"FROM namespace_resource_quotas WHERE namespace IN ({ph})"
        ),
        params,
    ).mappings().all()

    quota_map = {}
    for row in rows:
        quota_map[row["namespace"]] = {
            "remaining_cpu": row["hard_cpu_millicores"] - row["used_cpu_millicores"],
            "remaining_mem": row["hard_memory_mib"] - row["used_memory_mib"],
            "remaining_gpu": row["hard_gpu"] - row["used_gpu"],
            "remaining_count": (
                row["hard_count"] - row["used_count"]
                if row["hard_count"] is not None
                else None
            ),
        }

    # Track cumulative dispatched resources per namespace within this cycle
    dispatched: dict[str, dict[str, int]] = {}
    result = []

    for job in candidates:
        ns = job.namespace
        if ns not in quota_map:
            result.append(job)
            continue

        remaining = quota_map[ns]
        prev = dispatched.get(ns, {"cpu": 0, "mem": 0, "gpu": 0, "count": 0})

        multiplier = job.parallelism if job.completions is not None else 1
        job_cpu = job.cpu_millicores * multiplier
        job_mem = job.memory_mib * multiplier
        job_gpu = job.gpu * multiplier

        eff_cpu = remaining["remaining_cpu"] - prev["cpu"]
        eff_mem = remaining["remaining_mem"] - prev["mem"]
        eff_gpu = remaining["remaining_gpu"] - prev["gpu"]

        # Job count: always 1 per job (sweep creates 1 K8s Job object)
        remaining_count = remaining["remaining_count"]
        eff_count = (
            remaining_count - prev["count"]
            if remaining_count is not None
            else None
        )

        resource_ok = eff_cpu >= job_cpu and eff_mem >= job_mem and eff_gpu >= job_gpu
        count_ok = eff_count is None or eff_count >= 1

        if resource_ok and count_ok:
            result.append(job)
            dispatched[ns] = {
                "cpu": prev["cpu"] + job_cpu,
                "mem": prev["mem"] + job_mem,
                "gpu": prev["gpu"] + job_gpu,
                "count": prev["count"] + 1,
            }
        else:
            logger.debug(
                "ResourceQuota: skipping %s/%d "
                "(needs cpu=%d mem=%d gpu=%d count=1, "
                "remaining cpu=%d mem=%d gpu=%d count=%s)",
                ns,
                job.job_id,
                job_cpu,
                job_mem,
                job_gpu,
                eff_cpu,
                eff_mem,
                eff_gpu,
                eff_count if eff_count is not None else "unlimited",
            )

    return result


def _build_node_residuals(
    session: Session,
) -> dict[str, list[dict[str, int | str]]]:
    """Build per-flavor list of per-node residual capacities from node_resources.

    Returns a dict mapping flavor name to a list of dicts:
        {"node_name": str, "cpu": int, "mem": int, "gpu": int}
    """
    rows = (
        session.execute(
            text(
                "SELECT node_name, flavor, cpu_millicores, memory_mib, gpu "
                "FROM node_resources "
                "ORDER BY node_name ASC"
            )
        )
        .mappings()
        .all()
    )
    residuals: dict[str, list[dict[str, int | str]]] = {}
    for row in rows:
        residuals.setdefault(row["flavor"], []).append(
            {
                "node_name": row["node_name"],
                "cpu": int(row["cpu_millicores"]),
                "mem": int(row["memory_mib"]),
                "gpu": int(row["gpu"]),
            }
        )
    return residuals


def _find_least_loaded(
    nodes: list[dict[str, int | str]], cpu: int, mem: int, gpu: int
) -> int | None:
    """Return the index of the node with the largest CPU residual that fits.

    This does not predict the node that Kueue assigns: Topology Aware
    Scheduling prefers the node with the least free capacity. Whether a single
    candidate fits does not depend on the choice, because all of its pods have
    the same size. See docs/architecture/dispatcher.md §2.6.5 for the effect on
    jobs whose node is not known yet.
    """
    best_idx: int | None = None
    best_remaining: int | None = None
    for i, n in enumerate(nodes):
        if n["cpu"] >= cpu and n["mem"] >= mem and n["gpu"] >= gpu:
            remaining = int(n["cpu"])
            if best_remaining is None or remaining > best_remaining:
                best_remaining = remaining
                best_idx = i
    return best_idx


def _subtract_running_consumption(
    session: Session, residuals: dict[str, list[dict[str, int | str]]]
) -> None:
    """Subtract RUNNING job consumption from per-node residuals.

    Non-sweep: subtract full per-pod resources from the single recorded node.
    Sweep: distribute parallelism pods evenly across the recorded node list
    (floor + remainder). node_name is a cumulative list (see database.md §1),
    so per-node distribution is an approximation but is correct cluster-wide.
    """
    rows = (
        session.execute(
            text(
                "SELECT namespace, job_id, flavor, node_name, cpu_millicores, "
                "memory_mib, gpu, completions, parallelism "
                "FROM jobs "
                "WHERE status = 'RUNNING' AND node_name IS NOT NULL"
            )
        )
        .mappings()
        .all()
    )
    for row in rows:
        flavor = row["flavor"]
        nodes = residuals.get(flavor)
        if not nodes:
            continue
        node_names = [
            name.strip() for name in (row["node_name"] or "").split(",") if name.strip()
        ]
        if not node_names:
            continue

        is_sweep = row["completions"] is not None
        cpu_pp = int(row["cpu_millicores"] or 0)
        mem_pp = int(row["memory_mib"] or 0)
        gpu_pp = int(row["gpu"] or 0)
        node_map = {n["node_name"]: n for n in nodes}

        if is_sweep:
            parallelism = int(row["parallelism"] or 1)
            base, remainder = divmod(parallelism, len(node_names))
            for i, name in enumerate(node_names):
                pods = base + (1 if i < remainder else 0)
                if pods == 0:
                    continue
                n = node_map.get(name)
                if n is None:
                    continue
                n["cpu"] = max(int(n["cpu"]) - cpu_pp * pods, 0)
                n["mem"] = max(int(n["mem"]) - mem_pp * pods, 0)
                n["gpu"] = max(int(n["gpu"]) - gpu_pp * pods, 0)
        else:
            # Non-sweep: full consumption on the single node. If node_name
            # contains multiple entries (unexpected), apply to the first match.
            for name in node_names:
                n = node_map.get(name)
                if n is None:
                    continue
                n["cpu"] = max(int(n["cpu"]) - cpu_pp, 0)
                n["mem"] = max(int(n["mem"]) - mem_pp, 0)
                n["gpu"] = max(int(n["gpu"]) - gpu_pp, 0)
                break


def _subtract_in_flight_least_loaded(
    session: Session, residuals: dict[str, list[dict[str, int | str]]]
) -> None:
    """Subtract DISPATCHING/DISPATCHED job consumption via least-loaded placement.

    These jobs have not been observed running by Watcher yet, so node_name
    is unknown. Place them virtually so that candidates evaluated later see a
    residual that already accounts for in-flight jobs.

    Also handles RUNNING jobs whose node_name the Watcher could not record yet
    (watcher.md §4.3.1).
    """
    rows = (
        session.execute(
            text(
                "SELECT namespace, job_id, flavor, cpu_millicores, memory_mib, gpu, "
                "completions, parallelism "
                "FROM jobs "
                "WHERE status IN ('DISPATCHING', 'DISPATCHED') "
                "   OR (status = 'RUNNING' AND node_name IS NULL) "
                "ORDER BY namespace ASC, job_id ASC"
            )
        )
        .mappings()
        .all()
    )
    for row in rows:
        flavor = row["flavor"]
        nodes = residuals.get(flavor)
        if not nodes:
            continue
        is_sweep = row["completions"] is not None
        num_pods = int(row["parallelism"] or 1) if is_sweep else 1
        cpu = int(row["cpu_millicores"] or 0)
        mem = int(row["memory_mib"] or 0)
        gpu = int(row["gpu"] or 0)

        for _ in range(num_pods):
            idx = _find_least_loaded(nodes, cpu, mem, gpu)
            if idx is None:
                # No fit; treat the residual as used up and stop.
                break
            nodes[idx]["cpu"] = int(nodes[idx]["cpu"]) - cpu
            nodes[idx]["mem"] = int(nodes[idx]["mem"]) - mem
            nodes[idx]["gpu"] = int(nodes[idx]["gpu"]) - gpu


class NodeWaitTracker:
    """Remembers since when the node precheck has held back each QUEUED job.

    Kept in memory only: the Dispatcher runs as a single pod, and a restart
    merely delays the protection. See docs/architecture/dispatcher.md §2.6.7.
    """

    def __init__(self):
        self._since: dict[tuple[str, int], float] = {}

    def record(self, job: Job) -> float:
        """Record that the job was held back. Returns the seconds since the first time."""
        now = time.monotonic()
        return now - self._since.setdefault((job.namespace, job.job_id), now)

    def prune(self, session: Session) -> None:
        """Forget the jobs that are no longer QUEUED.

        Passing the precheck is no reason to forget a job: it may still be cut by
        DISPATCH_BATCH_SIZE or requeued after a K8s API error.
        """
        if not self._since:
            return
        rows = session.execute(
            select(Job.namespace, Job.job_id).where(
                Job.status == "QUEUED",
                tuple_(Job.namespace, Job.job_id).in_(list(self._since)),
            )
        )
        queued = {(row.namespace, row.job_id) for row in rows}
        self._since = {key: t for key, t in self._since.items() if key in queued}


def filter_by_node_capacity(
    session: Session,
    candidates: list[Job],
    settings: Settings,
    node_waits: NodeWaitTracker,
) -> list[Job]:
    """Filter dispatch candidates by per-node residual capacity.

    For each candidate, simulate bin-packing of its pods (1 for non-sweep,
    parallelism for sweep) onto per-flavor node residuals via least-loaded
    placement. A candidate is dispatched only when ALL of its pods can be
    placed, which is also the condition for Kueue to admit it.

    Residuals are derived from node_resources minus consumption of RUNNING
    jobs (via node_name) and DISPATCHING/DISPATCHED jobs (via least-loaded
    virtual placement). Same-cycle cumulative tracking subtracts admitted
    candidates from the residuals so that later candidates see the updated
    state.

    When a candidate that has waited for GAP_FILLING_STALL_THRESHOLD_SEC still
    does not fit, later candidates of the same (namespace, flavor) are held
    unless they end before another job frees its resources. Otherwise small
    jobs would keep taking the capacity that the waiting job needs (§2.6.7).

    See docs/architecture/dispatcher.md §2.6.
    """
    if not settings.NODE_BIN_PACKING_ENABLED:
        return candidates
    if not candidates:
        return candidates

    residuals = _build_node_residuals(session)
    if not residuals:
        # node_resources is empty (Watcher not yet running) → unrestricted
        return candidates
    capacity = {flavor: [dict(n) for n in nodes] for flavor, nodes in residuals.items()}

    _subtract_running_consumption(session, residuals)
    _subtract_in_flight_least_loaded(session, residuals)

    result: list[Job] = []
    # (namespace, flavor) with a waiting job
    held: set[tuple[str, str]] = set()
    # (namespace, flavor) → seconds until one of its jobs frees resources. Covers
    # the jobs admitted in this cycle and, once the key is held, those in the DB
    next_release: dict[tuple[str, str], float] = defaultdict(lambda: math.inf)
    stalled: set[tuple[str, int]] | None = None  # fetched only if needed
    for job in candidates:
        key = (job.namespace, job.flavor)
        if key in held and job.time_limit_seconds > next_release[key]:
            logger.debug(
                "Node bin-packing: holding %s/%d for a waiting job "
                "(time_limit=%ds > remaining=%ds)",
                job.namespace, job.job_id, job.time_limit_seconds, next_release[key],
            )
            node_waits.record(job)
            continue

        nodes = residuals.get(job.flavor)
        if nodes is None:
            # flavor not present in node_resources → treat as unrestricted
            result.append(job)
            continue

        is_sweep = job.completions is not None
        num_pods = int(job.parallelism or 1) if is_sweep else 1
        cpu = int(job.cpu_millicores or 0)
        mem = int(job.memory_mib or 0)
        gpu = int(job.gpu or 0)

        # Trial placement: try to place all pods via least-loaded on a copy.
        # Only commit to real residuals if all pods fit.
        trial = [dict(n) for n in nodes]
        placements: list[int] = []
        all_fit = True
        for _ in range(num_pods):
            idx = _find_least_loaded(trial, cpu, mem, gpu)
            if idx is None:
                all_fit = False
                break
            trial[idx]["cpu"] = int(trial[idx]["cpu"]) - cpu
            trial[idx]["mem"] = int(trial[idx]["mem"]) - mem
            trial[idx]["gpu"] = int(trial[idx]["gpu"]) - gpu
            placements.append(idx)

        if not all_fit:
            logger.debug(
                "Node bin-packing: skipping %s/%d (pods=%d cpu=%d mem=%d gpu=%d)",
                job.namespace, job.job_id, num_pods, cpu, mem, gpu,
            )
            waited = node_waits.record(job)
            if (
                settings.GAP_FILLING_ENABLED
                and key not in held
                and waited >= settings.GAP_FILLING_STALL_THRESHOLD_SEC
                # A job that not even empty nodes can hold would block forever
                and count_placeable_pods(capacity[job.flavor], cpu, mem, gpu) >= num_pods
            ):
                held.add(key)
                if stalled is None:
                    stalled = {
                        (stalled_job.namespace, stalled_job.job_id)
                        for stalled_job in fetch_stalled_jobs(
                            session, settings.GAP_FILLING_STALL_THRESHOLD_SEC
                        )
                    }
                next_release[key] = min(
                    next_release[key], _estimate_next_release(session, *key, stalled)
                )
            continue

        result.append(job)
        next_release[key] = min(next_release[key], job.time_limit_seconds)
        for idx in placements:
            nodes[idx]["cpu"] = int(nodes[idx]["cpu"]) - cpu
            nodes[idx]["mem"] = int(nodes[idx]["mem"]) - mem
            nodes[idx]["gpu"] = int(nodes[idx]["gpu"]) - gpu

    return result


def reset_stale_dispatching(session: Session) -> int:
    """Reset DISPATCHING jobs to QUEUED on startup."""
    result = session.execute(
        text(
            "UPDATE jobs SET status = 'QUEUED', retry_after = NULL "
            "WHERE status = 'DISPATCHING'"
        )
    )
    session.commit()
    count = result.rowcount
    if count > 0:
        logger.info("Reset %d stale DISPATCHING jobs to QUEUED", count)
    return count
