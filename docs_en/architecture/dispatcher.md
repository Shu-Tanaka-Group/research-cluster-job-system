> *This document was auto-translated from the [Japanese original](../../docs/architecture/dispatcher.md) by Claude and may contain errors. Refer to the original for the authoritative content.*

# Dispatcher Design

## 1. Scheduling Design

### 1.1 Scheduling Policy

The Dispatcher periodically scans PostgreSQL and selects jobs to dispatch based on the following criteria.

1. **Only target (namespace, flavor) pairs with available budget** (DISPATCHING + DISPATCHED + RUNNING for the same (namespace, flavor) < dispatch_limit)
2. **Retrieve QUEUED jobs for the target namespace in ascending `created_at` order**
3. **Fix the number of jobs fetched per cycle at `DISPATCH_BATCH_SIZE` (default 50)**
4. **Round-robin fairly across namespaces** (fetch `DISPATCH_ROUND_SIZE` jobs alternately from each namespace)
5. **Prioritize namespaces with a smaller cumulative resource consumption dominant share** (fairness via DRF)

This approach ensures:
- Jobs from users who have exhausted their budget do not block other users
- Submission order within the same user (`created_at` ascending) is always preserved
- Multiple users with jobs in QUEUED state are handled fairly
- The `DISPATCH_ROUND_SIZE` setting allows tuning from uniform round-robin distribution to consumption-based priority control via DRF (see §1.2 Tuning Guidelines)
- The number of dispatches per cycle is fixed, making K8s API load predictable

**Fair sharing (DRF):** The Dispatcher refers to each namespace's resource consumption over the past `FAIR_SHARE_WINDOW_DAYS` days (the `namespace_daily_usage` table in [database.md](database.md) §5) and determines dispatch priority based on Dominant Resource Fairness (DRF). For each flavor, each resource (CPU, memory, GPU) is normalized by the capacity of that flavor and the maximum value (dominant share) is taken. Namespaces for which the sum of these values across all flavors, divided by the namespace weight ([database.md](database.md) §4), is smaller are dispatched first. This causes namespaces that have consumed more resources to receive lower priority, allowing namespaces with less consumption to receive resources. Namespaces with larger weights remain prioritized until they consume proportionally more resources. Because daily consumption is aggregated using a sliding window, there are no sharp resets.

**Flavor DRF weight:** The DRF score computes the dominant share per flavor and multiplies it by the `drf_weight` from the `flavor_quotas` table ([database.md](database.md) §7), then sums across all flavors. This accurately reflects differences in the "value" of resources per flavor. By assigning a large weight (e.g., 2.0) to scarce resources like GPUs and a small weight (e.g., 0.5) to low-spec flavors, resource scarcity in high-value flavors is appropriately reflected in the score. The default is 1.0 (uniform across all flavors). Set with `cjobctl cluster set-drf-weight`.

```
dominant_share = Σ_f ( GREATEST(consumed_cpu_f / capacity_cpu_f,
                                consumed_mem_f / capacity_mem_f,
                                consumed_gpu_f / capacity_gpu_f) × drf_weight_f )
```

This approach ensures that resource consumption in smaller flavors is not diluted by the capacity of larger flavors, and per-flavor resource scarcity is accurately reflected in the DRF score.

The per-flavor capacity used for DRF normalization is the smaller of the allocatable total from the `node_resources` table ([database.md](database.md) §6) and the nominalQuota from the `flavor_quotas` table ([database.md](database.md) §7) (weight is not applied here; weight is applied after the dominant share calculation). Because the Watcher periodically synchronizes node `allocatable` and ClusterQueue nominalQuota, node additions/removals and quota changes are automatically reflected. If the `flavor_quotas` table is empty (Watcher not yet synchronized), the allocatable total from `node_resources` is used as-is (treated as weight 1.0). The allocatable total is also used as-is for a flavor whose nominalQuota cannot be converted to a number (with the configured weight; see [resources.md](resources.md) §3). If the `node_resources` table is also empty, DRF sorting is disabled and falls back to ordering by namespace name.

**Retention of consumption data:** Deletion of old rows from `namespace_daily_usage` is controlled by `USAGE_RETENTION_DAYS` (default 7). This is configured with a separate key from the DRF calculation window (`FAIR_SHARE_WINDOW_DAYS`), allowing longer retention of consumption data for future use cases beyond DRF. However, both keys must be 1 or higher, and `USAGE_RETENTION_DAYS >= FAIR_SHARE_WINDOW_DAYS` is required (see [resources.md](resources.md) §2).

### 1.2 DB Scan Query Policy

```sql
-- flavor_caps CTE: per-flavor capacity and weight computed on the Python side, injected via VALUES clause
WITH flavor_caps(flavor, cap_cpu, cap_mem, cap_gpu, w) AS (
  VALUES (:f_0::TEXT, :cpu_0::FLOAT, :mem_0::FLOAT, :gpu_0::FLOAT, :w_0::FLOAT),
         (:f_1::TEXT, :cpu_1::FLOAT, :mem_1::FLOAT, :gpu_1::FLOAT, :w_1::FLOAT)
         -- ... one row per flavor
),
-- active CTE: aggregate active job count per (namespace, flavor) for budget control
active AS (
  SELECT namespace, flavor, COUNT(*) AS active_count
  FROM jobs
  WHERE status IN ('DISPATCHING', 'DISPATCHED', 'RUNNING')
  GROUP BY namespace, flavor
),
-- queued CTE: assign per-namespace submission order (rn) and per-(namespace, flavor) order (flavor_rn) to QUEUED jobs
queued AS (
  SELECT *,
    ROW_NUMBER() OVER (PARTITION BY namespace ORDER BY created_at ASC) AS rn,
    ROW_NUMBER() OVER (PARTITION BY namespace, flavor ORDER BY created_at ASC) AS flavor_rn
  FROM jobs
  WHERE status = 'QUEUED'            -- HELD jobs are excluded from dispatch
    AND (retry_after IS NULL OR retry_after <= NOW())
),
-- usage CTE: windowed aggregation for the past N days (separated by flavor, no drf_weight multiplication)
usage AS (
  SELECT u.namespace, u.flavor,
    SUM(u.cpu_millicores_seconds) AS cpu_ms,
    SUM(u.memory_mib_seconds) AS mem_ms,
    SUM(u.gpu_seconds) AS gpu_s
  FROM namespace_daily_usage u
  WHERE u.usage_date > CURRENT_DATE - :window_days
  GROUP BY u.namespace, u.flavor
),
-- in_flight CTE: aggregate estimated consumption of DISPATCHING/DISPATCHED jobs (separated by flavor, no drf_weight multiplication)
in_flight AS (
  SELECT j.namespace, j.flavor,
    SUM(j.time_limit_seconds * j.cpu_millicores
        * CASE WHEN j.completions IS NOT NULL THEN j.parallelism ELSE 1 END
    ) AS cpu_ms,
    SUM(j.time_limit_seconds * j.memory_mib
        * CASE WHEN j.completions IS NOT NULL THEN j.parallelism ELSE 1 END
    ) AS mem_ms,
    SUM(j.time_limit_seconds * j.gpu
        * CASE WHEN j.completions IS NOT NULL THEN j.parallelism ELSE 1 END
    ) AS gpu_s
  FROM jobs j
  WHERE j.status IN ('DISPATCHING', 'DISPATCHED')
  GROUP BY j.namespace, j.flavor
),
-- drf_scores CTE: compute dominant share per flavor, multiply by weight, sum per namespace
drf_scores AS (
  SELECT nfc.namespace,
    SUM(
      GREATEST(
        nfc.total_cpu / NULLIF(fc.cap_cpu, 0),
        nfc.total_mem / NULLIF(fc.cap_mem, 0),
        nfc.total_gpu / NULLIF(fc.cap_gpu, 0)
      ) * fc.w
    ) AS drf_score
  FROM (
    SELECT COALESCE(u.namespace, inf.namespace) AS namespace,
           COALESCE(u.flavor, inf.flavor) AS flavor,
           COALESCE(u.cpu_ms, 0) + COALESCE(inf.cpu_ms, 0) AS total_cpu,
           COALESCE(u.mem_ms, 0) + COALESCE(inf.mem_ms, 0) AS total_mem,
           COALESCE(u.gpu_s, 0) + COALESCE(inf.gpu_s, 0) AS total_gpu
    FROM usage u
    FULL OUTER JOIN in_flight inf ON u.namespace = inf.namespace AND u.flavor = inf.flavor
  ) nfc
  JOIN flavor_caps fc ON nfc.flavor = fc.flavor
  GROUP BY nfc.namespace
)
SELECT q.* FROM queued q
  LEFT JOIN active a ON q.namespace = a.namespace AND q.flavor = a.flavor
  LEFT JOIN drf_scores d ON q.namespace = d.namespace
  LEFT JOIN namespace_weights w ON q.namespace = w.namespace
WHERE COALESCE(a.active_count, 0) < :dispatch_limit              -- only (namespace, flavor) with available budget
  AND q.flavor_rn <= :dispatch_limit - COALESCE(a.active_count, 0)  -- fetch only up to remaining budget (per flavor)
  AND COALESCE(w.weight, 1) > 0                                   -- exclude namespaces with weight=0 from dispatch
ORDER BY CEIL(q.rn * 1.0 / :round_size) ASC,  -- round-robin (fetch round_size jobs alternately from each namespace)
         COALESCE(d.drf_score, 0)              -- DRF: weighted sum of per-flavor dominant shares
           / COALESCE(w.weight, 1)             -- divide by namespace weight
           ASC NULLS FIRST,                    -- namespaces with no consumption records (NULL) have highest priority
         q.namespace ASC,                      -- deterministic tie-breaking by namespace name
         q.rn ASC                              -- submission order within the same namespace
LIMIT :fetch_limit;                            -- fetch excess candidates (DISPATCH_BATCH_SIZE × DISPATCH_FETCH_MULTIPLIER)
```

This query is optimized by the `idx_jobs_namespace_status` index. The `flavor_caps` CTE injects per-flavor capacity computed by `_fetch_flavor_caps()` on the Python side as bind parameters in the VALUES clause (dynamically constructed with one row per flavor). The `usage` CTE and `in_flight` CTE aggregate at the (namespace, flavor) level without multiplying by `drf_weight` (weight is applied in the `drf_scores` CTE after the GREATEST calculation). The `drf_scores` CTE integrates `usage` and `in_flight` via FULL OUTER JOIN, JOINs with `flavor_caps` to compute the dominant share per flavor, multiplies by `w`, and SUMs per namespace. The number of consumption data rows is approximately 20 namespaces × 7 days × 3 flavors = 420 rows, making the additional cost of FULL OUTER JOIN and GREATEST negligible.

**Per-flavor budget separation:** The `active` CTE aggregates active job counts per `(namespace, flavor)`, and the `queued` CTE assigns both a per-namespace `rn` and a per-`(namespace, flavor)` `flavor_rn`. The JOIN with `active` matches on `(namespace, flavor)`, and the budget condition in the WHERE clause uses `flavor_rn`. This ensures that even if active jobs of one flavor exhaust the budget, jobs of other flavors in the same namespace are dispatched with independent budgets. The `rn` used for round-robin remains at the namespace level, so namespaces with many flavors do not disproportionately occupy round-robin slots.

**Round-robin mechanism:** `ROW_NUMBER()` is assigned only to QUEUED jobs, and grouping by `CEIL(rn / round_size)` achieves alternating fetches of `DISPATCH_ROUND_SIZE` jobs from each namespace. `rn` is a per-namespace sequential number; per-flavor separation is handled only by the budget condition (`flavor_rn`). With the default (`round_size = 1`), one job is fetched alternately from each namespace; with `round_size = 5`, five jobs are fetched in a batch. The number of dispatches per cycle is capped at `DISPATCH_BATCH_SIZE` after downstream filtering (see "Excess candidate fetching" below).

**Excess candidate fetching:** The SQL `LIMIT` fetches `DISPATCH_BATCH_SIZE × DISPATCH_FETCH_MULTIPLIER` candidates (default 50 × 10 = 500). The fetched candidates pass through the gap-filling filter in §2.4 and the ResourceQuota pre-check in §2.5, then are trimmed to the first `DISPATCH_BATCH_SIZE` on the Python side for dispatch. Excess fetching ensures that when jobs from a DRF-prioritized namespace are all filtered out (cannot run with current remaining resources), candidates from other namespaces are still dispatched. This prevents the situation where resources are available yet 0 dispatches continue and fairness stagnates. The multiplier can be tuned based on the number of namespaces and the distribution of job sizes. The number of candidates is bounded above by `namespace count × flavor count × DISPATCH_BUDGET_PER_NAMESPACE` due to the WHERE clause condition `q.flavor_rn <= :dispatch_limit - active_count`, so it is not unbounded; only the network transfer volume from DB to Dispatcher and the Python-side filter iteration count increase.

**Fairness guarantee (DRF):** Dominant share is computed independently per flavor, multiplied by `drf_weight`, and then summed across all flavors. Specifically, consumption from the `usage` CTE and `in_flight` CTE is integrated via FULL OUTER JOIN at the (namespace, flavor) level, normalized by the capacity in the `flavor_caps` CTE, the dominant share is computed using `GREATEST`, multiplied by `w` (drf_weight), and `SUM`med per namespace. This aggregated value is divided by the namespace weight (from the `namespace_weights` table, default 1) for sorting. Per-flavor capacity is the smaller of the allocatable total from the `node_resources` table and the nominalQuota from the `flavor_quotas` table (see [database.md](database.md) §6.2 and §7.2). This approach ensures that resource scarcity in smaller flavors is not diluted by the capacity of larger flavors, and per-flavor resource usage is accurately reflected in the score. Namespaces without records in `namespace_daily_usage` are treated as having zero consumption (`COALESCE` + `NULLS FIRST`) and are dispatched first. If the `node_resources` table is empty, DRF sorting is disabled and falls back to ordering by namespace name.

**Handling of resources with zero capacity:** For flavors without GPUs and flavors whose nominalQuota is set to `0`, resources with zero capacity are excluded from the DRF calculation. Because the scores of all flavors are computed in a single query, dividing by 0 would stop dispatching for all flavors. `NULLIF` makes the term for that resource NULL, and `GREATEST` ignores NULL arguments. For a flavor whose CPU, memory, and GPU capacities are all 0, the dominant share itself becomes NULL and is ignored by `SUM`, so consumption in that flavor does not affect the score.

QUEUED jobs in a flavor whose CPU or memory nominalQuota is set to `0` are not excluded from the candidates either. Even when dispatched, they are not admitted by Kueue and are repeatedly requeued by the stall guard ([watcher.md](watcher.md) §3 Step 10). No dedicated check is provided, because dispatching continues for other flavors and these jobs also run once the nominalQuota is restored.

**Reflecting estimated consumption via in-flight CTE:** The current run of a DISPATCHING/DISPATCHED job is not yet recorded in `namespace_daily_usage` (the Watcher records them upon transition to RUNNING), but the in_flight CTE adds estimated consumption of `time_limit_seconds × resource amount` per (namespace, flavor) to the DRF score. Jobs that have transitioned to RUNNING are already recorded in `namespace_daily_usage` and are excluded from the `status IN ('DISPATCHING', 'DISPATCHED')` condition, preventing double-counting. PostgreSQL's MVCC (snapshot isolation) ensures consistency of status transitions within the same transaction. The in_flight CTE uses the `jobs.cpu_millicores` / `jobs.memory_mib` columns (numeric columns set by the Submit API via `parse_cpu_millicores()` / `parse_memory_mib()`) (see [database.md](database.md) §1). `drf_weight` is not multiplied inside the in_flight CTE; it is applied in the `drf_scores` CTE after the GREATEST calculation.

**Deleting old rows:** Before executing `fetch_dispatchable_jobs()`, old rows outside the retention period (`USAGE_RETENTION_DAYS`) are deleted (see [database.md](database.md) §5.4).

**`DISPATCH_ROUND_SIZE` tuning guidelines:** `DISPATCH_ROUND_SIZE` controls the balance between round-robin (primary sort) and DRF (secondary sort). The query's `ORDER BY` sorts by the following priority:

1. `CEIL(rn / round_size)` — round-robin group
2. DRF dominant share / weight — namespace priority within a group
3. Namespace name — deterministic tie-breaking
4. `rn` — submission order within the same namespace. Candidates are in submission order even if `round_size` is 2 or more. The protection in §2.6.7 relies on this order

DRF materially affects dispatch results only when the number of jobs within a single round-robin group exceeds `DISPATCH_BATCH_SIZE` and truncation to `DISPATCH_BATCH_SIZE` occurs. A smaller `round_size` results in fewer jobs per group, limiting DRF to ordering adjustments. A larger `round_size` results in more jobs per group, allowing DRF to determine the allocation of dispatch slots itself.

| Setting | Behavior | Characteristics |
|---|---|---|
| `round_size = 1` (default) | Fetches 1 job alternately from each namespace. DRF determines only the order within a group | When the number of namespaces is ≤ `DISPATCH_BATCH_SIZE`, all namespaces are dispatched equally. DRF's effect appears only when the number of namespaces exceeds `DISPATCH_BATCH_SIZE` |
| `round_size = DISPATCH_BUDGET_PER_NAMESPACE` | All jobs within each namespace's budget fall into the same group; DRF fully determines allocation between namespaces | Namespaces with lower resource consumption are dispatched first; namespaces with higher consumption are throttled. As dispatch progresses, the in_flight CTE is updated and concentration on specific namespaces returns to equilibrium within a few cycles (tens of seconds). Even if jobs from the DRF-prioritized namespace are all filtered out, excess candidate fetching ensures other namespaces continue to be dispatched, preventing equilibrium stagnation due to 0 dispatches |

Intermediate values are not recommended because the influence of DRF varies depending on `DISPATCH_BATCH_SIZE mod (namespace count × round_size)` and becomes unstable as the number of namespaces changes. To intend consumption-based priority control via DRF, set `round_size = DISPATCH_BUDGET_PER_NAMESPACE`. To operate with round-robin only without DRF, keep the default `round_size = 1`.

### 1.3 Retry Management

Retries upon temporary K8s API failures are managed with the `jobs.retry_after` timestamp.
RabbitMQ DLQ/TTL is not required.

```sql
-- On temporary failure: set retry_after and revert to QUEUED
-- AND status = 'DISPATCHING' prevents overwriting CANCELLED
UPDATE jobs
SET retry_count = retry_count + 1,
    retry_after = NOW() + INTERVAL '30 seconds',  -- DISPATCH_RETRY_INTERVAL_SEC seconds later
    status = 'QUEUED'
WHERE namespace = :namespace
  AND job_id    = :job_id
  AND status    = 'DISPATCHING';   -- does not overwrite CANCELLED
```

The condition `retry_after IS NULL OR retry_after <= NOW()` ensures the job is automatically retried in the next scan.

## 2. Dispatcher Detailed Design

### 2.1 Role

The Dispatcher scans PostgreSQL to select QUEUED jobs and creates Kubernetes Jobs.

- Periodically scans the DB to select jobs for dispatch
- Performs fair scheduling across namespaces
- Checks dispatch budget and creates K8s Jobs
- Updates DB state on success or failure
- Resets DISPATCHING state on startup

The Dispatcher's main loop touches the `/tmp/liveness` file after dispatching each job and upon completion of each scan cycle. Kubernetes' Liveness probe checks the last modification time of this file to detect loop stoppage and trigger a restart (see [deployment.md](../deployment.md) §13.4).

Because the file is touched per job, the number of jobs dispatched in one cycle (`DISPATCH_BATCH_SIZE`) does not affect the probe threshold. The longest interval between touches runs from the completion of a cycle until the first job of the next cycle has been dispatched (the `DISPATCH_BUDGET_CHECK_INTERVAL_SEC` wait + fetching and filtering candidates + one dispatch). `DISPATCH_BUDGET_CHECK_INTERVAL_SEC` must therefore be set sufficiently shorter than the probe threshold (120 seconds).

```text
dispatch_budget(namespace, flavor) = dispatch_limit - active_jobs_in_db(namespace, flavor)

dispatch_limit   = 32 (configured via ConfigMap: DISPATCH_BUDGET_PER_NAMESPACE, applied per flavor)
batch_size       = 50 (configured via ConfigMap: DISPATCH_BATCH_SIZE)
fetch_multiplier = 10 (configured via ConfigMap: DISPATCH_FETCH_MULTIPLIER)

active_jobs_in_db(namespace, flavor) is retrieved from PostgreSQL per (namespace, flavor).
K8s API is not queried.

Target statuses:
  - DISPATCHING (being processed by Dispatcher)
  - DISPATCHED (K8s Job created, waiting in Kueue)
  - RUNNING (Pod executing)
```

**Why DB-based approach is used:**

- If the Dispatcher queries the K8s API for every budget calculation, a K8s API failure would propagate to the entire Dispatcher
- Since the Dispatcher updates the status to DISPATCHING before creating the Job, submitted jobs are always reflected in the DB
- Although Watcher sync delays may cause the DB state to differ from reality by a few entries, a few seconds to 10-second discrepancy is negligible in practice compared to research computation runtimes (minutes to hours)
- The direction of discrepancy is always an underestimate of budget (dispatching conservatively), never an overestimate (over-dispatching)

DB queries are optimized by the `idx_jobs_namespace_status` index.

### 2.2 Retry Policy

Handling differs per failure scenario.

| Scenario | Action | Retry Interval | Limit |
|---|---|---|---|
| Temporary K8s API failure | Set `retry_after` and revert to `QUEUED` | After `DISPATCH_RETRY_INTERVAL_SEC` seconds | `DISPATCH_MAX_RETRIES` attempts, including the first one |
| ResourceQuota race (`DEFERRED`, see §2.5) | Set `retry_after` and requeue to `QUEUED` (`retry_count` is not incremented) | After `RESOURCE_QUOTA_SYNC_INTERVAL_SEC × 2` seconds | None (until ResourceQuota capacity recovers) |
| Insufficient dispatch budget | Re-evaluated in the next scan (naturally retried) | Every `DISPATCH_BUDGET_CHECK_INTERVAL_SEC` seconds | None (until budget recovers) |
| Validation error | Immediately FAILED | None | None |
| Permanent K8s error | Immediately FAILED | None | None |

#### Handling Temporary K8s API Failures

```python
# This is pseudocode for conceptual explanation.

except TemporaryK8sError:
    # Retrieve current retry_count and check against limit (before atomic UPDATE)
    # This ensures FAILED transition happens first, bypassing QUEUED
    current_count = db.get_retry_count(namespace, job_id)
    if current_count + 1 >= max_retries:
        # AND status='DISPATCHING' condition prevents overwriting CANCELLED
        updated_rows = db.update_status(
            namespace, job_id, "FAILED",
            error="max retries exceeded", condition_status="DISPATCHING"
        )
        # updated_rows == 0 means cancel API already updated to CANCELLED, skip
        return
    # Within limit: atomically update retry_count, retry_after, and status (see §1.3)
    # AND status='DISPATCHING' condition prevents overwriting CANCELLED
    updated_rows = db.increment_retry_and_set_queued(
        namespace, job_id,
        retry_after=now + int(os.environ["DISPATCH_RETRY_INTERVAL_SEC"])
    )
    if updated_rows == 0:
        return   # cancel API already updated to CANCELLED → skip
    db.record_event(namespace, job_id, "RETRY")   # payload_json is {} (see database.md §3.1)
```

Once `retry_after <= NOW()`, the job automatically becomes a re-dispatch candidate in the next scan.

### 2.3 Dispatch Loop

```python
# This is pseudocode for conceptual explanation.

class Dispatcher:
    def __init__(self):
        self.check_interval = int(os.environ["DISPATCH_BUDGET_CHECK_INTERVAL_SEC"])
        self.batch_size = int(os.environ["DISPATCH_BATCH_SIZE"])
        self.fetch_multiplier = int(os.environ["DISPATCH_FETCH_MULTIPLIER"])
        self.node_waits = NodeWaitTracker()   # Records of the waiting time (§2.6.7)

    def run(self):
        while True:
            # Remove the waiting time records of jobs that are no longer QUEUED (§2.6.7)
            self.node_waits.prune(session)
            # Query from §1.2 (retention reset → round-robin/DRF priority/LIMIT fetch_limit for excess fetching)
            candidates = db.fetch_dispatchable_jobs()
            # Gap-filling filter from §2.4 (limit candidates for namespaces with stalled jobs)
            candidates = apply_gap_filling(session, candidates, settings)
            # ResourceQuota pre-check from §2.5 (limit candidates based on namespace remaining resources)
            candidates = filter_by_resource_quota(session, candidates)
            # Per-node bin-packing pre-check from §2.6 (limit candidates that cannot be placed on any node)
            candidates = filter_by_node_capacity(session, candidates, settings, self.node_waits)
            # Trim to first DISPATCH_BATCH_SIZE after filtering (cap on dispatches per cycle)
            candidates = candidates[:self.batch_size]
            # Extract only the keys first, so that they stay usable even if a row is deleted during processing
            keys = [(job.namespace, job.job_id) for job in candidates]
            for namespace, job_id in keys:
                self.dispatch(namespace, job_id)
                touch("/tmp/liveness")   # See §2.1
            touch("/tmp/liveness")
            time.sleep(self.check_interval)

    def dispatch(self, namespace, job_id):
        # CAS (Compare And Swap) via conditional UPDATE with WHERE status='QUEUED'
        # If the cancel API updates to CANCELLED between scan and UPDATE,
        # or the delete API then also deletes the row,
        # WHERE status='QUEUED' will not match, resulting in updated_rows=0, allowing skip
        updated_rows = db.execute("""
            UPDATE jobs SET status = 'DISPATCHING'
            WHERE namespace = :namespace
              AND job_id    = :job_id
              AND status    = 'QUEUED'
        """, namespace=namespace, job_id=job_id)

        if updated_rows == 0:
            return   # skip

        # Commit the CAS before creating the K8s Job.
        # This ensures that if create_job() raises an exception, rollback does not
        # revert DISPATCHING, and the WHERE status='DISPATCHING' condition in
        # subsequent mark_failed / increment_retry calls matches correctly.
        db.commit()

        # Proceed after DISPATCHING update is confirmed
        try:
            # Load the row used to create the K8s Job
            job = db.get_job(namespace, job_id)
            if job is None:
                # Cancelled and deleted after the CAS commit → skip
                return
            k8s.create_job(job)
            # AND status='DISPATCHING' condition prevents overwriting CANCELLED
            # If updated_rows == 0, status remains CANCELLED and
            # Watcher deletes the CANCELLED job's K8s Job in the next cycle (watcher.md §3 Step 5)
            db.update_status(
                namespace, job_id, "DISPATCHED", condition_status="DISPATCHING"
            )
        except TemporaryK8sError:
            # Retry handling from §2.2
            ...
        except PermanentK8sError:
            # AND status='DISPATCHING' condition prevents overwriting CANCELLED
            # updated_rows == 0 means cancel API already updated to CANCELLED, skip
            db.update_status(
                namespace, job_id, "FAILED", condition_status="DISPATCHING"
            )
        except Exception:
            # Even for uncaught exceptions like ValueError in build_k8s_job() or network errors,
            # transition the job to FAILED to prevent it from stalling in DISPATCHING
            db.update_status(
                namespace, job_id, "FAILED", condition_status="DISPATCHING"
            )
```

**When a row is deleted during processing:** Dispatch commits one job at a time, so the later a candidate is in the list, the more likely it is that the user has finished cancelling and deleting the job (`cjob cancel` → `cjob delete`) between the fetch and the processing. Since this is a normal user operation, it is not treated as an error: only that job is skipped, and dispatch of the remaining candidates continues.

| When the row is deleted | Behavior |
|---|---|
| Before the CAS | The CAS updates 0 rows, and the job is skipped in the same way as when it was cancelled |
| After the CAS commit, before the row is loaded | There is no row, so the job is skipped without creating a K8s Job |
| After the row is loaded | The K8s Job is created, but the update to `DISPATCHED` affects 0 rows. The Watcher deletes the remaining K8s Job as an orphan Job ([watcher.md](watcher.md) §3 Step 7) |

The ORM objects of the candidates must not be referenced inside the loop. SQLAlchemy expires the loaded objects on every commit and reloads the row on the next reference. If the row has been deleted, an exception (`ObjectDeletedError`) is raised, which aborts the whole cycle and leaves the remaining candidates undispatched until the next cycle.

### 2.4 Gap Filling

#### 2.4.1 Background and Purpose

Kueue's `BestEffortFIFO` admits smaller subsequent jobs first when the head-of-line job cannot be admitted. Under the `preemption: Never` constraint, large jobs requiring an entire node may starve in environments where small jobs are continuously submitted.

To address this, the Dispatcher uses time_limit to perform gap filling in the time dimension. Space-based packing (node placement) is delegated to Kueue's Topology Aware Scheduling ([kueue.md](kueue.md) §1.4), while the Dispatcher focuses exclusively on the control of "dispatching only jobs that fit in the gap until resources free up for large jobs."

#### 2.4.2 Detecting Stalled Jobs

Jobs that have remained in the DISPATCHED state for longer than `GAP_FILLING_STALL_THRESHOLD_SEC` (default 300 seconds = 5 minutes), as well as jobs requeued by the DISPATCHED stall guard and waiting out their backoff, are considered "stalled jobs."

```sql
SELECT namespace, job_id
FROM jobs
WHERE (status = 'DISPATCHED'
       AND dispatched_at <= NOW() - MAKE_INTERVAL(secs => :threshold))
   OR (status = 'QUEUED'
       AND unschedulable_count > 0
       AND retry_after > NOW())
```

Stalled jobs represent "jobs passed to Kueue but not yet admitted due to insufficient resources." Normal jobs typically transition from DISPATCHED to RUNNING within seconds to tens of seconds, so exceeding the threshold indicates the job is waiting due to resource shortage.

**Why jobs waiting out a backoff are included:** The Watcher's DISPATCHED stall guard ([watcher.md](watcher.md) §3 Step 10) deletes the K8s Job of a job that stayed DISPATCHED beyond `WATCHER_DISPATCH_TIMEOUT_SEC`, requeues it to `QUEUED`, and sets an exponential backoff in `retry_after`. A requeued job no longer matches the `status = 'DISPATCHED'` condition, so the first clause alone would break the stall signal. As a result, gap filling would not fire while the backoff is in effect, and small jobs in the same `(namespace, flavor)` would keep overtaking the large job (a regression of the starvation countermeasure introduced in §2.4.1). The second clause keeps gap filling active after a requeue for as long as the stall itself persists.

`unschedulable_count > 0` is part of the condition because `retry_after` is also set by the `RETRY` path for transient K8s API errors and the `DEFERRED` path for ResourceQuota races (see [database.md](database.md) §1). Those are transient rollbacks that clear within tens of seconds and mean something different from a resource stall, so they are not included as gap filling triggers.

**Jobs waiting in the pre-check are not included:** A job excluded by the per-node bin-packing pre-check (§2.6) is not dispatched. It stays `QUEUED` with `unschedulable_count` at 0, so it does not match this query. These jobs are protected within the pre-check (§2.6.7).

If the threshold is too short, jobs currently being processed normally by Kueue may also be treated as stalled. If the threshold is too long, countermeasures are delayed. 5 minutes is a conservative value that accounts for normal cluster operation.

**Scope of stalling:** The impact of stalled jobs is limited to the same `(namespace, flavor)` unit. If a GPU flavor job stalls, dispatching of CPU flavor jobs in the same namespace is not restricted. Because resource pools are independent per flavor, resource shortage in one flavor does not affect dispatch in other flavors.

**Prerequisite:** This detection assumes stalling due to node resource shortage at the Kueue ClusterQueue level. DISPATCHED stalling due to insufficient namespace ResourceQuota is prevented by the ResourceQuota pre-check in §2.5. The operation assumes that the CPU, memory, and GPU of ResourceQuota are configured more loosely than the ClusterQueue nominalQuota, so nominalQuota normally takes effect first (see [resources.md](resources.md) §1). In contrast, `count/jobs.batch` can be stricter than the sum of the per-flavor dispatch_budget (`DISPATCH_BUDGET_PER_NAMESPACE × number of flavors`) (see [resources.md](resources.md) §2). The pre-check in §2.5 holds back the excess.

#### 2.4.3 Estimating Available Resources

When stalled jobs are detected, available capacity is estimated across two axes: time and resources.

##### Time-Based Estimation

Compute the "estimated remaining time until resources become available" from RUNNING jobs in the same `(namespace, flavor)`.

```sql
SELECT MIN(
  EXTRACT(EPOCH FROM
    (started_at + MAKE_INTERVAL(secs => time_limit_seconds)) - NOW()
  )
) AS min_remaining
FROM jobs
WHERE namespace = :namespace
  AND flavor = :flavor
  AND status = 'RUNNING'
  AND started_at IS NOT NULL
```

Subtract the current time from the latest completion time (started_at + time_limit_seconds) of all RUNNING jobs in the same `(namespace, flavor)`, and take the minimum as T. If T is negative, clamp it to 0. If no RUNNING jobs exist, return NULL (None).

T means "at least one RUNNING job in the same flavor will complete at least T seconds from now." In practice, jobs often complete before their time_limit, so T is a conservative (longer) estimate.

Reason for limiting scope to flavor level: CPU job completion does not free GPU resources, so referencing remaining time of RUNNING jobs in different flavors leads to unreasonable time estimates. For example, if a GPU flavor job stalls and only CPU jobs are RUNNING (5 minutes remaining), namespace-level estimation would yield T = 5 minutes, filtering GPU candidates based on CPU remaining time. With flavor-level estimation, T = None and the time condition is waived; only the resource condition applies.

##### Resource-Based Estimation

Estimate available resources in the ClusterQueue per flavor.

```
available[flavor] = flavor_quotas[flavor] - SUM(resource[flavor] of RUNNING jobs)
```

- Retrieve ClusterQueue nominalQuota from the `flavor_quotas` table (see [database.md](database.md) §7)
- Aggregate resources consumed by RUNNING jobs across the entire cluster by flavor
- DISPATCHED jobs are not included in the aggregation. Stalled jobs and other DISPATCHED jobs may not be admitted by Kueue, meaning they may not be consuming ClusterQueue resources
- For sweep jobs, resources are calculated as `parallelism` times
- Flavors with no rows in the `flavor_quotas` table, and flavors whose nominalQuota cannot be converted to a number (see [resources.md](resources.md) §3), are treated as having no limit

#### 2.4.4 Gap Filling Logic

For `(namespace, flavor)` pairs with stalled jobs, restrict dispatch candidates for QUEUED jobs in the same `(namespace, flavor)` based on both time and resources.

```
Dispatch cycle:
  1. Fetch candidates via the normal fetch_dispatchable_jobs()
  2. Check for stalled jobs per (namespace, flavor)
  3. (namespace, flavor) without stalling → pass candidates through as-is
  4. Estimate available ClusterQueue resources per flavor
  5. (namespace, flavor) with stalled jobs → filter candidates in the same (namespace, flavor):
     a. Compute the shortest remaining time T of RUNNING jobs in the same (namespace, flavor)
     b. T = None (no RUNNING jobs in the same (namespace, flavor)) → waive time condition (deadlock prevention)
     c. If T has a value → only jobs with time_limit_seconds ≤ T pass (time condition)
     d. Apply resource condition to jobs passing the time condition:
        - Compare with available resources for the candidate's flavor
        - Pass if CPU, memory, and GPU are all within available resources
        - Calculate sweep jobs as parallelism times
        - Deduct passed job resources from available resources (cumulative tracking)
     e. Jobs not meeting both conditions are held (re-evaluated next cycle)
```

**When no RUNNING jobs exist** (all jobs in the same `(namespace, flavor)` are waiting as DISPATCHED): T = None and the time condition is waived. The resource condition continues to apply. Dispatching when ClusterQueue has no capacity would not result in Kueue admission anyway, so maintaining the resource condition does not worsen deadlocks. If ClusterQueue has capacity, dispatch is allowed, and once a job transitions to RUNNING, T can be calculated in the next cycle and normal control resumes.

**Design decision: Limiting scope to (namespace, flavor)**

The impact of stalled jobs applies only within the same `(namespace, flavor)`, and does not restrict dispatching of other namespaces or other flavors in the same namespace. The reasons are as follows:

- Restricting other users' dispatch would allow a user submitting large jobs to block other users' execution, violating fairness
- Resource pools (ClusterQueue ResourceFlavor) are independent per flavor, so resource shortage in one flavor does not affect other flavors
- ClusterQueue-level resource management in Kueue is delegated to Kueue itself
- Within `(namespace, flavor)`, coordination is between jobs from the same user in the same resource pool, which is a reasonable control scope

**Design decision: Why filter downstream rather than modifying fetch_dispatchable_jobs**

Directly modifying the SQL query in `fetch_dispatchable_jobs` would require embedding the gap-filling logic in SQL, increasing complexity. Instead, filtering the fetched candidate list on the Python side is adopted. This provides:

- No impact on existing round-robin and budget control logic
- Gap filling can be toggled on/off via configuration
- Easier testing (the filtering function can be tested independently)

#### 2.4.5 Configuration Values

| Setting | ConfigMap Key | Default Value | Description |
|---|---|---|---|
| Stall detection threshold | `GAP_FILLING_STALL_THRESHOLD_SEC` | 300 (5 min) | Jobs in DISPATCHED state for longer than this many seconds are considered stalled. Also used as the number of seconds before a job waiting in the per-node bin-packing pre-check is protected (§2.6.7) |
| Gap filling enable/disable | `GAP_FILLING_ENABLED` | true | Set to false to skip gap-filling logic (legacy behavior). The protection in §2.6.7 is disabled as well |

#### 2.4.6 Pseudocode

```python
# This is pseudocode for conceptual explanation.

def apply_gap_filling(
    session: Session,
    candidates: list[Job],
    settings: Settings,
) -> list[Job]:
    """Filter candidates for (namespace, flavor) pairs with stalled jobs."""
    if not settings.GAP_FILLING_ENABLED:
        return candidates

    # Fetch stalled jobs per (namespace, flavor)
    stalled = fetch_stalled_jobs(session, settings.GAP_FILLING_STALL_THRESHOLD_SEC)
    stalled_keys = {(job.namespace, job.flavor) for job in stalled}

    if not stalled_keys:
        return candidates

    # Estimate available ClusterQueue resources per flavor
    available = estimate_available_cluster_resources(session, settings)

    # Pass candidates for (namespace, flavor) without stalling
    result = [c for c in candidates if (c.namespace, c.flavor) not in stalled_keys]

    # Filter candidates for (namespace, flavor) with stalling
    for ns, flv in stalled_keys:
        key_candidates = [c for c in candidates if c.namespace == ns and c.flavor == flv]
        if not key_candidates:
            continue

        # Compute shortest remaining time of RUNNING jobs in the same (namespace, flavor)
        remaining = estimate_shortest_remaining(session, ns, flv)

        for c in key_candidates:
            # Time condition: waived if remaining=None (no RUNNING in same (namespace, flavor)) for deadlock prevention
            if remaining is not None and c.time_limit_seconds > remaining:
                logger.debug(
                    "Gap filling: holding %s/%d (time_limit=%ds > remaining=%ds)",
                    ns, c.job_id, c.time_limit_seconds, remaining,
                )
                continue

            # Resource condition: does the job fit within available resources for the flavor?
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
                        "Gap filling: holding %s/%d (resource exceeds available for flavor=%s)",
                        ns, c.job_id, c.flavor,
                    )
                    continue
                # Cumulative tracking: subtract passed job resources
                flavor_avail["cpu"] -= job_cpu
                flavor_avail["mem"] -= job_mem
                flavor_avail["gpu"] -= job_gpu

            result.append(c)

    return result
```

#### 2.4.7 Constraints and Limitations

- **Time estimation accuracy**: This is a DB-based estimate and may diverge from the actual node availability as understood by Kueue/K8s Scheduler. If a job completes earlier than its time_limit, resources become available sooner than estimated, but the Dispatcher re-evaluates in the next cycle. Time estimation only references RUNNING jobs in the same `(namespace, flavor)`, so job completions in different flavors are not considered (reasonable because resource pools of different flavors are independent)
- **Resource estimation accuracy**: Since only RUNNING jobs are aggregated, resource consumption of recently DISPATCHED jobs admitted by Kueue but not yet transitioned to RUNNING is not reflected. This may result in a slight overestimate of available resources. While DRF scores add estimated consumption of DISPATCHING/DISPATCHED jobs via the in-flight CTE (see §1.2), gap-filling resource estimation is based on actual ClusterQueue consumption (RUNNING only), so a similar correction is not applied. Kueue makes the final admission decision, so there is no practical harm
- **Node placement is not considered**: Gap-filling resource estimation uses per-flavor totals and does not consider individual node availability. Cases where the total fits but a specific node has no capacity are filtered by the per-node bin-packing pre-check in §2.6
- **When time_limit_seconds significantly deviates from actual runtime**: If a user sets time_limit much longer than the actual runtime, T estimation becomes too conservative and the effectiveness of gap filling diminishes. However, this only biases control in the conservative direction (fewer dispatches) and does not worsen starvation
- **Jobs waiting because of insufficient ResourceQuota are not protected**: A job excluded by the ResourceQuota pre-check (§2.5) is neither a stalled job nor covered by the protection in §2.6.7. If small jobs in the same `(namespace, flavor)` that fit in the remaining quota keep being dispatched first, a large job may be unable to start. When Notebook or other Pods use the quota, it is impossible to predict when it will be freed, so later jobs are not held back
- **Sweeps whose remaining Pods are not placed are not covered by the detection**: Stalled job detection only covers DISPATCHED jobs and requeued jobs. A sweep in which some tasks have run becomes RUNNING (see [watcher.md](watcher.md) §4.3), so gap filling is not triggered even if its remaining Pods are waiting to be placed. Because Topology Aware Scheduling reserves the slots for the sweep's parallelism until the sweep finishes ([kueue.md](kueue.md) §1.4), a sweep normally does not wait because other jobs have taken its slots. The remaining Pods wait to be placed in the following cases
  - **An assigned node has stopped**: Kueue looks for a replacement node, but if the other nodes have no free capacity, the Pods wait until some becomes available. The Dispatcher keeps dispatching other jobs in the meantime, so if small jobs keep taking the freed capacity first, the sweep may reach its time limit without a replacement node being found
  - **An assigned node has been cordoned, or non-cjob Pods have used the slots**: The Pods can only run on their assigned node, so holding back the dispatch of other jobs does not resolve the wait

### 2.5 ResourceQuota Pre-check

The Dispatcher checks the remaining ResourceQuota for dispatch candidate namespaces and excludes jobs with insufficient resources from candidates (leaving them in QUEUED). This prevents jobs from stalling in DISPATCHED and holding quota indefinitely when User Pods such as JupyterHub are consuming ResourceQuota. Stalls that slip past the pre-check are requeued by the Watcher's DISPATCHED stall guard as a last line of defence (see [watcher.md](watcher.md) §3 Step 10).

```python
# This is pseudocode for conceptual explanation.

candidates = fetch_dispatchable_jobs(session, settings)
candidates = apply_gap_filling(session, candidates, settings)
candidates = filter_by_resource_quota(session, candidates)  # added
```

`filter_by_resource_quota()` reads ResourceQuota information for candidate namespaces from the `namespace_resource_quotas` table (see [database.md](database.md) §8) and filters candidates with the following logic:

1. Jobs from namespaces with no rows in the table pass through without restriction
2. Iterate through candidates in DRF priority order; pass candidates with remaining resources (hard - used) ≥ job resource request
3. For sweep jobs, compute as `parallelism` times the resource request
4. Accumulate resources of passed jobs within the same cycle and reflect in remaining resource calculations for subsequent jobs (prevents over-dispatch within the same cycle)
5. If `hard_count` is not NULL, verify that remaining job count (hard_count - used_count - cumulative dispatch count within cycle) is ≥ 1. Sweep jobs are also counted as 1 K8s Job (no parallelism multiplier)

**Prerequisite:** ResourceQuota usage is periodically synchronized by the Watcher, so there is a delay of `RESOURCE_QUOTA_SYNC_INTERVAL_SEC` (default 10 seconds). This check is best-effort; ResourceQuota usage may change between the check and Kueue's admission. However, this is a significant improvement compared to no check (DISPATCHED stalling → requeue by the stall guard and a backoff wait).

**Recovery from a ResourceQuota race:** Because the pre-check is best-effort, a stale cache can let a candidate through and the K8s API Server's ResourceQuota admission controller will reject it with 403. The dispatcher recovers as follows:

1. When `create_k8s_job` receives a 403, it inspects the K8s API response body (JSON) for a `message` field containing `exceeded quota`. If found, it raises the dedicated `QuotaExceededError`.
2. `dispatch_one` catches `QuotaExceededError` and reverts the job status from `DISPATCHING` back to `QUEUED` via the `defer_to_queue` helper.
3. **`retry_count` is intentionally not incremented.** A ResourceQuota race is not the job's fault — it is a consequence of the pre-check cache lag — and should not consume the retry budget (`DISPATCH_MAX_RETRIES`).
4. `retry_after = NOW() + RESOURCE_QUOTA_SYNC_INTERVAL_SEC × 2` is set so the dispatcher waits until the next Watcher sync has refreshed the cache, preventing the same job from hitting the race again in the very next cycle. The interval is doubled because the race can occur at any point after the previous sync, so with a single interval the wait may end before the next sync completes. This follows the same reasoning as requiring `WATCHER_DISPATCH_GRACE_SEC` to be at least twice the cycle interval ([watcher.md](watcher.md) §3): race protection is uniformly set to twice the period. Because the Watcher's sync period is never shorter than its main loop interval, this margin holds only if `RESOURCE_QUOTA_SYNC_INTERVAL_SEC` is set to at least `DISPATCH_BUDGET_CHECK_INTERVAL_SEC` (both default to 10 seconds).
5. A `job_events` row with `event_type='DEFERRED'` is recorded for observability.

Other 403s (RBAC denial, PodSecurityPolicy, etc. — true permanent errors) still raise `PermanentK8sError` and transition the job to FAILED. The distinction is made by checking whether the body `message` contains `exceeded quota`.

**Relationship with per-flavor budget separation:** Separating budget per `(namespace, flavor)` theoretically increases the maximum active jobs per namespace to `DISPATCH_BUDGET_PER_NAMESPACE × flavor count`. The `count/jobs.batch` pre-check (step 5) allows the Dispatcher to suppress dispatch before receiving K8s API errors when the total flavor-aware budget exceeds `count/jobs.batch`. If CPU/memory/GPU ResourceQuota was sized assuming a single budget, it may become relatively tight and more jobs may be rejected by ResourceQuota. This is conservative (fewer dispatches) and does not result in over-dispatch.

### 2.6 Per-node Bin-packing Pre-check

The Dispatcher checks per-node remaining capacity against dispatch candidates and excludes jobs that cannot be placed on any node (leaving them in QUEUED). This prevents the situation where "jobs that fit in the total but cannot be placed on individual nodes stall in DISPATCHED."

Kueue does not admit jobs that do not fit on the nodes either, because of Topology Aware Scheduling (TAS, [kueue.md](kueue.md) §1.4). The pre-check is used together with TAS to keep such jobs in QUEUED instead of passing them to Kueue. Passing them to Kueue would make the following two points worse.

- Up to `DISPATCH_BUDGET_PER_NAMESPACE` jobs that do not fit are passed to Kueue per `(namespace, flavor)`, and among them, jobs are processed in creation order instead of DRF priority order
- The stall guard requeues jobs that have waited in Kueue for `WATCHER_DISPATCH_TIMEOUT_SEC` or longer, and they cannot start during the backoff even if capacity becomes free

This pre-check lowers the probability of a stall; stalls that slip through because of the limits in §2.6.5 are requeued by the Watcher's DISPATCHED stall guard (see [watcher.md](watcher.md) §3 Step 10). The two are complementary.

```python
# This is pseudocode for conceptual explanation.

candidates = fetch_dispatchable_jobs(session, settings)
candidates = apply_gap_filling(session, candidates, settings)
candidates = filter_by_resource_quota(session, candidates)
candidates = filter_by_node_capacity(session, candidates, settings, node_waits)
```

#### 2.6.1 Computing Remaining Capacity

`filter_by_node_capacity()` starts from the effective allocatable of each node in the `node_resources` table (see [database.md](database.md) §6) and computes per-node remaining capacity per flavor.

1. **Use node_resources effective allocatable** as the base, and build a node list per flavor
2. **Subtract RUNNING job consumption:**
   - Normal jobs (`completions IS NULL`): subtract `cpu_millicores` / `memory_mib` / `gpu` from the single node specified by `node_name`
   - Sweep jobs (`completions IS NOT NULL`): `node_name` is a cumulative record (all nodes the Watcher has observed pods placed on), and the current pod count per node is unknown. Treat `parallelism` pods as **evenly distributed** across the listed nodes, and subtract `floor(parallelism / N) × per_pod_resource` from each node (N is the number of nodes in the list). The remainder pods from `parallelism mod N` are assigned 1 extra pod each, starting from the front of the list
3. **Subtract DISPATCHING/DISPATCHED job consumption via least-loaded provisional placement:**
   - These jobs have `node_name` not yet determined (the Watcher records it on transition to RUNNING), so the node whose capacity they consume is decided provisionally
   - For each job's per-pod resource request, select **the node with the largest remaining capacity among those that can fit** (least-loaded), and subtract 1 pod's worth from that node
   - For sweep jobs, each of `parallelism` pods is placed sequentially using least-loaded. If a pod cannot be placed midway, treat remaining capacity as exhausted and stop at that point

If the `node_resources` table is empty (Watcher not yet started), this check is skipped and all candidates pass through.

#### 2.6.2 Candidate Decision and Intra-cycle Accumulation

For each candidate job, attempt bin-packing against the node remaining capacities.

1. For the candidate's per-pod resource request (1 pod for normal jobs, `parallelism` pods for sweep jobs), attempt **whether all pods can be placed using least-loaded**
2. **Normal jobs**: pass if there is a node that can fit 1 pod, otherwise exclude (held in QUEUED)
3. **Sweep jobs**: pass only if all `parallelism` pods can be placed; exclude if even one cannot be placed. TAS also admits only sweeps whose Pods all fit, so the same condition is used
4. The resources consumed by passed candidates are subtracted from the selected node's remaining capacity and reflected in subsequent candidate decisions (intra-cycle cumulative tracking prevents over-dispatch)
5. If no node corresponding to the candidate's `flavor` exists in `node_resources`, pass through without restriction (e.g., immediately after flavor configuration changes)
6. If a candidate that has waited for a certain time does not fit, restrict the later candidates of the same `(namespace, flavor)` (§2.6.7)

#### 2.6.3 Design Decisions

- **Choice of least-loaded strategy**: Provisional placement subtracts consumption starting from the nodes with the most free capacity. The actual assignment is made by Kueue, which prefers nodes with less free capacity ([kueue.md](kueue.md) §1.4), so it does not match the provisional placement. The choice of strategy only affects the subtraction for jobs whose node is not yet determined and the intra-cycle cumulative subtraction. All Pods of one candidate have the same size, so whether the candidate fits does not depend on the strategy. See §2.6.5 for the effect of the difference
- **Least-loaded provisional placement for DISPATCHING/DISPATCHED**: An optimistic evaluation that subtracts only RUNNING dispatches too many jobs against the same remaining capacity when multiple jobs are submitted during the few to tens of seconds before the Watcher records `node_name`. By pseudo-assigning in-flight jobs to nodes via least-loaded provisional placement, per-node remaining capacity can be evaluated consistently, including races between cycles
- **Even distribution for sweep RUNNING jobs**: Because the `node_name` recorded by the Watcher is a cumulative record, the currently running pod count cannot be accurately mapped per node. Even distribution is an approximation, but cluster-wide total consumption is accurate, and it provides a reasonable per-node estimate in typical cases. State updates in the next cycle naturally correct it
- **Requiring all pods to fit for new sweep dispatch**: TAS admits only sweeps whose Pods all fit. Dispatching a sweep of which only some Pods fit just makes it wait in Kueue. TAS protects the slots of already-running sweeps, so this pre-check does not need to protect them. As a tradeoff, large sweeps may experience delayed startup, so once the waiting time exceeds the threshold, small jobs in the same `(namespace, flavor)` are stopped from overtaking them (§2.6.7)
- **Relationship with existing gap filling (§2.4)**: Gap filling activates only when stalled jobs exist in the same `(namespace, flavor)` and judges based on per-flavor total available resources. This pre-check operates in every dispatch cycle and judges based on per-node remaining capacity. A job waiting in this pre-check does not become a stalled job, so this pre-check itself stops small jobs from overtaking it (§2.6.7)
- **K8s API is not queried**: per-node remaining capacity is computed solely from the DB's `node_resources` table. This prevents K8s API failures from propagating to the Dispatcher. Synchronization delay of `node_resources` (`NODE_RESOURCE_SYNC_INTERVAL_SEC`, default 300 seconds) manifests as a detection delay for node additions/removals, but in-flight job least-loaded provisional placement and RUNNING job subtraction are performed on real-time DB state, so per-node remaining capacity changes from job inflow are reflected immediately

#### 2.6.4 Configuration Values

| Setting | ConfigMap Key | Default Value | Description |
|---|---|---|---|
| Per-node bin-packing pre-check enable/disable | `NODE_BIN_PACKING_ENABLED` | true | Set to false to skip this pre-check. Jobs that do not fit on any node are also dispatched and wait in Kueue |

#### 2.6.5 Constraints and Limitations

- **Does not match the nodes assigned by Kueue**: Provisional placement subtracts from nodes with more free capacity, whereas Kueue prefers nodes with less free capacity. While there are jobs whose node is not yet determined, the decision can therefore be wrong in one of the following two ways. In neither case are jobs lost or too many Pods placed on a node
  - A candidate that would actually fit is excluded. For example, right after two 4-CPU jobs are dispatched to two nodes with 10 free CPUs each, the remaining capacity is estimated at 6 CPUs per node, and an 8-CPU candidate is excluded. If Kueue assigns both jobs to the same node, the other node has 10 free CPUs. The candidate is dispatched in the next cycle after `node_name` is recorded
  - A candidate that does not actually fit passes. A job that has passed waits in Kueue until capacity becomes free
- **Other jobs wait near the end of a sweep**: Even when the number of remaining tasks falls below the parallelism, the amount for `parallelism` Pods is subtracted until the sweep finishes. TAS also reserves the same number of slots until the end ([kueue.md](kueue.md) §1.4), so even if the subtraction were reduced to match the remaining tasks, the jobs that pass would wait in Kueue. They would not start any earlier, and gap filling and the stall guard would be triggered unnecessarily, so the subtraction is not reduced
- **Per-node estimation error for sweep RUNNING jobs**: Even distribution is an approximation, and errors occur when actual pod placement is skewed. The error cancels out cluster-wide, but the judgment for specific nodes may become looser or stricter. The impact of the error is small, and state updates in the next cycle naturally correct it
- **node_resources synchronization delay**: Because the Watcher synchronizes only every 300 seconds, there is up to 5 minutes of delay in detecting node additions/removals. When new nodes are added, judgment uses old information so candidates may be wrongly excluded, but it is corrected after 5 minutes
- **RUNNING jobs with no node_name recorded in the DB**: When the Watcher fails to fetch Pods, a job becomes RUNNING with `node_name` still NULL. Because its actual node is unknown, it is subtracted with the same least-loaded provisional placement as DISPATCHING/DISPATCHED jobs. While the provisional node differs from the actual node, the remaining capacity of the actual node is overestimated. This is normally temporary, because the Watcher records `node_name` in the next cycle in which the fetch succeeds (see [watcher.md](watcher.md) §4.3.1)
- **Cleaning up stalls that slip through**: Because of the limits above, cases remain where a candidate passes but is not admitted. Such a stall is requeued to `QUEUED` by the Watcher's DISPATCHED stall guard after `WATCHER_DISPATCH_TIMEOUT_SEC`, with an exponential backoff (see [watcher.md](watcher.md) §3 Step 10). In structural cases where the pre-check keeps judging nodes as free (occupation by non-cjob Pods, etc.) this becomes a dispatch → requeue loop, but the backoff decays the waste

#### 2.6.6 Pseudocode

```python
# This is pseudocode for conceptual explanation.

def filter_by_node_capacity(
    session: Session,
    candidates: list[Job],
    settings: Settings,
    node_waits: NodeWaitTracker,
) -> list[Job]:
    """Filter dispatch candidates based on per-node remaining capacity."""
    if not settings.NODE_BIN_PACKING_ENABLED:
        return candidates
    if not candidates:
        return candidates

    # Build node remaining capacity as flavor → [{node_name, cpu, mem, gpu}, ...]
    residuals = _build_node_residuals(session)
    if not residuals:
        # node_resources is empty (Watcher not yet started) → no restriction
        return candidates
    # Values before subtraction. Used to decide whether a job fits on empty nodes (§2.6.7)
    capacity = copy(residuals)

    # Subtract RUNNING job consumption (normal: from node_name, sweep: even distribution)
    _subtract_running_consumption(session, residuals)

    # Subtract DISPATCHING/DISPATCHED via least-loaded provisional placement
    _subtract_in_flight_least_loaded(session, residuals)

    result = []
    # (namespace, flavor) whose overtaking is restricted (§2.6.7)
    held: set[tuple[str, str]] = set()
    # (namespace, flavor) → estimated time T until the next slots are freed. Infinity if there is none
    next_release: dict[tuple[str, str], float] = defaultdict(lambda: math.inf)
    for job in candidates:
        key = (job.namespace, job.flavor)
        if key in held and job.time_limit_seconds > next_release[key]:
            node_waits.record(job)
            continue

        nodes = residuals.get(job.flavor)
        if nodes is None:
            # No nodes corresponding to flavor → no restriction
            result.append(job)
            continue

        is_sweep = job.completions is not None
        num_pods = job.parallelism if is_sweep else 1
        cpu, mem, gpu = job.cpu_millicores, job.memory_mib, job.gpu

        # Use a trial copy to attempt placement of all pods
        trial = [dict(n) for n in nodes]
        placements: list[int] | None = []
        for _ in range(num_pods):
            idx = _find_least_loaded(trial, cpu, mem, gpu)
            if idx is None:
                placements = None   # Cannot place all pods
                break
            trial[idx]["cpu"] -= cpu
            trial[idx]["mem"] -= mem
            trial[idx]["gpu"] -= gpu
            placements.append(idx)

        if placements is None:
            logger.debug("Node bin-packing: skipping %s/%d", job.namespace, job.job_id)
            waited = node_waits.record(job)   # Seconds since the job was first excluded
            if (settings.GAP_FILLING_ENABLED
                    and key not in held
                    and waited >= settings.GAP_FILLING_STALL_THRESHOLD_SEC
                    and count_placeable_pods(capacity[job.flavor], cpu, mem, gpu) >= num_pods):
                held.add(key)
                # stalled: the result of fetch_stalled_jobs() (§2.4.2), fetched at most once per cycle
                next_release[key] = min(next_release[key], _estimate_next_release(session, *key, stalled))
            continue

        # All pods can be placed → admit and definitively subtract from selected nodes
        result.append(job)
        next_release[key] = min(next_release[key], job.time_limit_seconds)
        for idx in placements:
            nodes[idx]["cpu"] -= cpu
            nodes[idx]["mem"] -= mem
            nodes[idx]["gpu"] -= gpu

    return result


def _find_least_loaded(nodes, cpu, mem, gpu):
    """Return the node with the largest current CPU remaining (least-loaded) among nodes that can fit the requested resources."""
    best_idx, best_remaining = None, None
    for i, n in enumerate(nodes):
        if n["cpu"] >= cpu and n["mem"] >= mem and n["gpu"] >= gpu:
            if best_remaining is None or n["cpu"] > best_remaining:
                best_idx, best_remaining = i, n["cpu"]
    return best_idx
```

#### 2.6.7 Protecting Waiting Jobs

A job excluded by this pre-check waits in `QUEUED`. If later small jobs keep being dispatched, they use the freed slots and a large job cannot start. To prevent this, when a job has waited for a certain time, the later candidates of the same `(namespace, flavor)` are restricted. The purpose is the same as gap filling (§2.4), and the gap-filling settings (§2.4.5) also control whether it is enabled and its threshold.

**Recording the waiting time:**

- When a candidate is excluded, the time at which it was first excluded is recorded in the Dispatcher's memory. An existing record is not changed. The time is recorded not only when the candidate does not fit on the nodes but also when it is excluded by the restriction described below. Otherwise, a large job that waited during a restriction would not be protected for the length of the threshold after the restriction ends
- The record is removed when the job is no longer `QUEUED`. This is checked at the start of each cycle
- The record is not removed in the following cases, because the waiting time would be counted from the beginning again
  - The job was not among the candidates of this pre-check, because of insufficient budget, the ResourceQuota pre-check, and so on
  - The job passed this pre-check but was cut when the candidates were trimmed to `DISPATCH_BATCH_SIZE`, or was requeued because of a transient K8s API error or a ResourceQuota race

**Conditions for the restriction:** Within a `(namespace, flavor)`, candidates are evaluated in submission order (§1.2). If a candidate meets all of the following conditions, the later candidates of the same `(namespace, flavor)` are restricted in that cycle.

1. It still does not fit in this cycle
2. At least `GAP_FILLING_STALL_THRESHOLD_SEC` has passed since it was first excluded
3. All of its Pods could be placed if every node were empty

**What is restricted:** The time T until the next slots are freed is estimated, and candidates whose `time_limit_seconds` exceeds T are excluded. Candidates within T finish before the next slots are freed and are unlikely to delay the start of the waiting job, so they are evaluated as usual. T is the minimum of the following values for the jobs of the same `(namespace, flavor)`.

- The shortest remaining time of the `RUNNING` jobs (§2.4.3)
- The `time_limit_seconds` of the jobs that will soon be `RUNNING`. Without them, T would be longer (or the restriction would be lifted) only until these jobs become `RUNNING`, and jobs with long time limits would enter all at once. The following jobs qualify
  - `DISPATCHING` jobs
  - Jobs for which `GAP_FILLING_STALL_THRESHOLD_SEC` has not yet passed since they became `DISPATCHED`. After that they are stalled jobs (§2.4.2), and it is unknown when they will start. Including them would keep holding back later jobs even though none of the user's jobs is running
  - Candidates that have passed this pre-check so far in the same cycle. They are still `QUEUED` in the DB. T is also updated when a candidate behind the waiting job passes

If there are none, T cannot be determined and nothing is restricted. This also applies when there are only stalled jobs, for the same reason that §2.4.4 exempts jobs from the time condition. Even then, once one later candidate passes, the candidates after it are restricted.

The resource condition based on the free capacity of the ClusterQueue (§2.4.3) is not applied.

**Design Decisions:**

- **Why the decision is made in the pre-check instead of treating these jobs as stalled jobs (§2.4.2)**: While the nodes are full, not only the large job but also the later small jobs are excluded, and all of them become "waiting jobs" once the threshold has passed. Filtering candidates by waiting time alone, before checking whether they fit, leads to one of the following
  - If all waiting jobs are exempt from the restriction, small jobs take the freed slots first and the large job is not protected
  - If only the oldest job is exempt, jobs of the same size are dispatched only one per cycle even when many slots are freed at once

  Checking whether jobs fit in submission order, and restricting from the first job found not to fit, avoids both
- **Why the record is kept in memory**: The Dispatcher runs as a single Pod, so no DB column is needed. A restart counts the waiting time from the beginning again, which delays the start of the protection by at most the threshold
- **Why jobs that cannot be placed do not cause a restriction**: If nodes are removed after a job is accepted, a job that cannot be placed no matter how long it waits may remain. Holding back later jobs for it would not enable it to start. The Submit API rejects such jobs at submission and modification (see [api.md](api.md) §2, §2.1, and §11)

**Constraints and Limitations:**

- **Small jobs wait longer**: A job whose time limit exceeds T waits even if slots are free. When a job with a short time limit passes, T becomes shorter as well, and jobs with longer time limits wait until the next slots are freed. Even when the waiting job is not large, later and even smaller jobs are restricted in the same way
- **The start is not guaranteed**: Jobs in other namespaces are not restricted (for the same reason as in §2.4.4). Under congestion, other users' jobs may use the freed slots and the job may keep waiting
- **Nothing is restricted if none of the user's jobs is running or will soon be running**: If the same `(namespace, flavor)` has neither `RUNNING` jobs nor jobs that will soon be `RUNNING`, and jobs in other namespaces are using the nodes, later jobs are dispatched first. With a restriction, none of this user's jobs might run for as long as other users' jobs continue
- **Candidates with short time limits may not be evaluated**: For each `(namespace, flavor)`, the number of jobs fetched as candidates, in submission order, is at most `DISPATCH_BUDGET_PER_NAMESPACE` minus the number of active jobs (§1.2). Restricted jobs stay `QUEUED` and count toward this number, so jobs behind them are not dispatched even if they would finish within T
- **The protection may start later by the length of the threshold**: In the following cases, the waiting time of a waiting large job is counted from the beginning
  - The stall guard requeued the job from `DISPATCHED` (see [watcher.md](watcher.md) §3 Step 10). The record is removed when the job is no longer `QUEUED`, so the time is counted again after `retry_after` has passed
  - Gap filling (§2.4) had excluded the job from the candidates. This pre-check does not evaluate the job, so nothing is recorded, and the time is counted once the stalled job is gone
- **Lowering nominalQuota may let a job that cannot start hold back later jobs**: Whether a job can be placed is decided from the node capacity only. If nominalQuota is lowered below the requested amount after the job was accepted, later jobs are restricted for a job that Kueue cannot admit. Canceling or holding the job resolves this
- **Nothing is restricted in cycles where the job is excluded because of insufficient ResourceQuota**: If the waiting job is excluded in §2.5, this pre-check does not evaluate it (see §2.4.7)

### 2.7 Startup Initialization

Upon Dispatcher restart, jobs stuck in `DISPATCHING` are reverted to `QUEUED`.

```python
def on_startup():
    db.reset_stale_dispatching_jobs()
    # UPDATE jobs SET status = 'QUEUED', retry_after = NULL WHERE status = 'DISPATCHING'
```

## 3. Sweep Job Dispatch

### 3.1 dispatch_budget Consumption Unit

1 sweep = 1 budget consumed. Regardless of `parallelism`, 1 row in the `jobs` table corresponds to 1 budget unit.

### 3.2 Building K8s Indexed Jobs

For sweep jobs (`jobs.completions IS NOT NULL`), `build_k8s_job` generates a K8s Job manifest with the following additional fields.

```yaml
spec:
  completionMode: Indexed
  completions: <completions>
  parallelism: <parallelism>
  backoffLimitPerIndex: 0
```

With `backoffLimitPerIndex: 0`, a task that fails once is immediately added to `failedIndexes` without retry. In sweep jobs, retrying failed tasks occupies parallelism slots and prevents other tasks from running, so the slot must be immediately freed.

`backoffLimit` is not set for sweep jobs. `backoffLimit` is the limit on the number of failures of the whole Job, and it also applies when `backoffLimitPerIndex` is set. With 0, the first task failure forcibly terminates all running Pods, and the remaining tasks are never run. When it is omitted from a Job with `backoffLimitPerIndex`, K8s sets a practically unlimited value (2147483647).

The remaining tasks continue even if some tasks fail, because a failure with a parameter-specific cause (divergence, running out of memory at a particular size, etc.) does not affect the other tasks, and aborting the Job would lose computations that are running normally. When tasks fail for a cause common to all of them, the user stops the job with `cjob cancel`.

For normal jobs, `backoffLimit: 0` is explicitly set so that failures result in immediate FAILED without retry. In research computation, jobs that error typically produce the same result on retry, and the disadvantage of increased Error Pods from retries (up to 7 by default) outweighs the benefit.

### 3.3 Command Wrapper

The sweep job command wrapper uses `CJOB_INDEX` export and indexed log directories. `{log_dir}` is the value of `jobs.log_dir`, which the Submit API sets to `<LOG_BASE_DIR>/<job_id>` at submission.

```bash
export CJOB_INDEX=$JOB_COMPLETION_INDEX
LOG_DIR={log_dir}/$CJOB_INDEX
mkdir -p "$LOG_DIR"
exec > >(tee "$LOG_DIR/stdout.log") 2> >(tee "$LOG_DIR/stderr.log" >&2)
{user_command}
EXIT_CODE=$?
exec >&- 2>&-
wait
exit $EXIT_CODE
```

The only differences from the normal job wrapper are the addition of the `export CJOB_INDEX=$JOB_COMPLETION_INDEX` line and the index being included in `LOG_DIR`.

### 3.3.1 `_INDEX_` Placeholder

Replacement of `_INDEX_` with `$CJOB_INDEX` in user commands is performed on the CLI client side before sending to the Submit API (see [cli.md](cli.md) §3). The Dispatcher receives the already-replaced command string and embeds it directly in the command wrapper. This allows users to reference indices without being aware of shell variables, e.g., `cjob sweep -- python main.py --trial _INDEX_`. Within script files, the `$CJOB_INDEX` environment variable can also be referenced directly (since file contents are not subject to expansion by the user's shell).

### 3.4 Relationship with Gap Filling

The gap-filling logic operates as-is. The `time_limit_seconds` of a sweep job is the time limit for the entire sweep and is used in gap-filling estimation.

## 4. Job Scheduling Based on ResourceFlavor

Node assignment based on job flavor follows the same flow for both normal and sweep jobs.

1. The user specifies a flavor with `--flavor` (defaults to `DEFAULT_FLAVOR` if omitted)
2. The Submit API records it in `jobs.flavor`
3. The Dispatcher references `jobs.flavor` to create a K8s Job and submits it to Kueue's LocalQueue. For GPU jobs, the corresponding `gpu_resource_name` is added to the resource request (see §4.1). For all jobs, the flavor's `label_selector` (defined in the `RESOURCE_FLAVORS` setting) is set as the `nodeSelector` of the K8s Job
4. Kueue selects the flavor with `nodeLabels` matching the `nodeSelector` from the ClusterQueue's flavor list and schedules the job on a node

### 4.1 GPU Resource Configuration

When `job.gpu > 0`, `build_k8s_job` searches for the flavor definition matching `job.flavor` in the `RESOURCE_FLAVORS` setting and adds its `gpu_resource_name` (e.g., `nvidia.com/gpu`, `amd.com/gpu`) to the container's `resources.requests` and `resources.limits`. When `job.gpu == 0`, only CPU and memory are configured.

For ResourceFlavor definitions and configuration values, see [resources.md](resources.md) §ResourceFlavor and [kueue.md](kueue.md) §1.

### 4.2 CPU Limit Buffer

When `CPU_LIMIT_BUFFER_MULTIPLIER` (default `1.0`) is greater than `1.0`, `build_k8s_job` applies the multiplier to the CPU **limit only**. The request is not changed.

```yaml
# CPU_LIMIT_BUFFER_MULTIPLIER=1.05, --cpu 2
resources:
  requests:
    cpu: "2"       # unchanged (Kueue quota is calculated based on this)
  limits:
    cpu: "2100m"   # 2000m × 1.05 = 2100m
```

System processes inside the container (PID 1, bash, log output, etc.) consume a small amount of CPU, which may cause CFS throttling even when the user program uses only the requested amount. Adding a buffer to the limit mitigates this.

Since the request is not changed, there is no impact on Kueue quota consumption or DRF scheduling. When the multiplier is `1.0`, request == limit, which is the same as the conventional behavior (Guaranteed QoS). When the multiplier exceeds `1.0`, the QoS class changes to Burstable, but the practical impact is small for batch jobs managed by Kueue.
