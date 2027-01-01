> *This document was auto-translated from the [Japanese original](../../docs/architecture/database.md) by Claude and may contain errors. Refer to the original for the authoritative content.*

# PostgreSQL Design

## 1. `jobs` Table

job_id is a sequential number starting from 1 per user (namespace).
Global uniqueness is guaranteed by the composite primary key `(namespace, job_id)`.

```sql
CREATE TABLE jobs (
    job_id        INTEGER NOT NULL,
    "user"        TEXT NOT NULL,
    namespace     TEXT NOT NULL,
    image         TEXT NOT NULL,           -- Resolved image determined by the Submit API (--image > flavor default > submitting Pod)
    command       TEXT NOT NULL,
    cwd           TEXT NOT NULL,
    env_json      JSONB NOT NULL DEFAULT '{}',
    cpu           TEXT NOT NULL,
    memory        TEXT NOT NULL,
    gpu           INTEGER NOT NULL DEFAULT 0,
    flavor        TEXT NOT NULL DEFAULT 'cpu', -- ResourceFlavor name for job execution destination (e.g., 'cpu', 'gpu-a100')
    time_limit_seconds INTEGER NOT NULL,   -- Execution time limit (seconds). Enforced by the Watcher from started_at
    status        TEXT NOT NULL,
    retry_count   INTEGER NOT NULL DEFAULT 0,
    retry_after   TIMESTAMPTZ,              -- Next dispatch unlock time (NULL = eligible immediately)
    unschedulable_count INTEGER NOT NULL DEFAULT 0,  -- Requeue count from the DISPATCHED stall guard (recorded by the Watcher)
    k8s_job_name  TEXT,
    log_dir       TEXT,          -- /home/jovyan/.cjob/logs/<job_id>
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    dispatched_at TIMESTAMPTZ,
    started_at    TIMESTAMPTZ,             -- Time when Watcher updated the job to RUNNING. For a job that ran but was cancelled before RUNNING was observed, the time when usage was added
    finished_at   TIMESTAMPTZ,             -- Set on every transition to SUCCEEDED / FAILED. Not set on the transition to CANCELLED
    last_error    TEXT,
    completions       INTEGER,       -- Total task count for sweep. NULL = regular job
    parallelism       INTEGER,       -- Concurrent execution count for sweep
    completed_indexes TEXT,          -- Successful indexes (K8s compressed notation, e.g., "0-49,51-99")
    failed_indexes    TEXT,          -- Failed indexes (K8s compressed notation, e.g., "50")
    succeeded_count   INTEGER,       -- Number of succeeded tasks
    failed_count      INTEGER,       -- Number of failed tasks
    node_name         TEXT,          -- Job execution node name (comma-separated list). Watcher cumulatively records at RUNNING transition and when sweep succeeded_count/failed_count changes. Fetched at completion transition if RUNNING is skipped. If not recorded, fetched again while the K8s Job exists. Single node name for regular jobs; all used node names for sweep jobs
    cpu_millicores    INTEGER,       -- Parsed numeric value of cpu string (millicores). "500m" → 500, "2" → 2000. Used in Dispatcher in-flight CTE
    memory_mib        INTEGER,       -- Parsed numeric value of memory string (MiB). "4Gi" → 4096, "500Mi" → 500. Used in Dispatcher in-flight CTE
    PRIMARY KEY (namespace, job_id)
);

-- Index for fast lookup by k8s_job_name (used for orphan Job detection, API responses, etc.)
-- Note: Watcher uses the cjob.io/job-id label for job identification (not k8s_job_name matching)
CREATE INDEX idx_jobs_k8s_job_name ON jobs (k8s_job_name);

-- Index to optimize Dispatcher dispatch budget calculation
CREATE INDEX idx_jobs_namespace_status ON jobs (namespace, status);
```

`completions IS NULL` distinguishes regular jobs from sweep jobs. For sweep jobs, `completed_indexes` / `failed_indexes` are written by the Watcher from K8s API `status.completedIndexes` / `status.failedIndexes` (compressed notation strings). `succeeded_count` / `failed_count` are cache columns for referencing aggregate values without parsing `completed_indexes`.

`retry_after` is "the earliest time this job may be dispatched again", read by the Dispatcher's candidate query as `retry_after IS NULL OR retry_after <= NOW()` (see [dispatcher.md](dispatcher.md) §1.2). Three paths set it.

| Path | Set by | Interval | `retry_count` | `unschedulable_count` |
|---|---|---|---|---|
| Retry after a transient K8s API error (`RETRY`) | Dispatcher | `DISPATCH_RETRY_INTERVAL_SEC` | +1 | unchanged |
| Rollback on a ResourceQuota race (`DEFERRED`) | Dispatcher | `RESOURCE_QUOTA_SYNC_INTERVAL_SEC × 2` (see [dispatcher.md](dispatcher.md) §2.5 for the rationale) | unchanged | unchanged |
| Requeue by the DISPATCHED stall guard (`UNSCHEDULABLE`) | Watcher | `min(WATCHER_DISPATCH_TIMEOUT_SEC × 2^(n-1), WATCHER_DISPATCH_BACKOFF_MAX_SEC)` | unchanged | +1 |

`unschedulable_count` is the cumulative number of times the DISPATCHED stall guard (see [watcher.md](watcher.md) §3 Step 10) has requeued the job to `QUEUED`. It serves two purposes.

- As the exponent (`n` in the table above) used to compute `retry_after`
- To let the Dispatcher's stall detection identify jobs that were requeued and are waiting out their backoff (`status = 'QUEUED'` and `unschedulable_count > 0` and `retry_after > NOW()`, see [dispatcher.md](dispatcher.md) §2.4.2)

It is kept separate from `retry_count` because a stall stems from a lack of free capacity on the cluster side rather than a failure of the job itself, and so must not consume the `DISPATCH_MAX_RETRIES` retry budget. The value is not reset when the job starts running (transitions to `RUNNING`): it is retained as the requeue history and matches the number of `UNSCHEDULABLE` entries in `job_events`.

`cpu_millicores` / `memory_mib` are denormalized numeric representations of the `cpu` / `memory` string columns, set by the Submit API at job creation using `parse_cpu_millicores()` / `parse_memory_mib()`. Used in the Dispatcher DRF query to aggregate predicted consumption of DISPATCHING/DISPATCHED jobs within SQL (see [dispatcher.md](dispatcher.md) §1.2).

## 2. `user_job_counters` Table

Per-user job_id assignment counter. Resets to 1 on reset.

```sql
CREATE TABLE user_job_counters (
    namespace   TEXT PRIMARY KEY,
    next_id     INTEGER NOT NULL DEFAULT 1
);
```

Assignment is performed atomically by the Submit API.

```sql
-- Assignment query (uses RETURNING to atomically assign and increment to prevent conflicts)
INSERT INTO user_job_counters (namespace, next_id)
VALUES (:namespace, 2)
ON CONFLICT (namespace) DO UPDATE
    SET next_id = user_job_counters.next_id + 1
RETURNING next_id - 1;   -- The issued job_id
```

### Namespace Lock

The row lock of this table is also used as a lock that serializes submission, reset, and the Watcher's reset cleanup per namespace (for its use, see [api.md](api.md) §14 and [watcher.md](watcher.md) §3 Step 6). The lock is taken with an UPSERT that does not change the value, and is held until commit or rollback.

```sql
INSERT INTO user_job_counters (namespace, next_id)
VALUES (:namespace, 1)
ON CONFLICT (namespace) DO UPDATE
    SET next_id = user_job_counters.next_id;
```

- **Why an UPSERT is used**: `SELECT ... FOR UPDATE` cannot lock a namespace that has no row yet. An UPSERT creates the row and locks it. `next_id = 1` in the created row is the same state as after a reset completes
- **The lock is taken before the check**: Under `READ COMMITTED` (the PostgreSQL default), each statement reads the latest committed data, so whatever the other side committed during the lock wait is reflected in the checks that follow
- **Scope of the lock**: Submissions to the same namespace are also serialized from taking the lock until commit. Other namespaces are not affected
- **Lock order**: Operations that use this lock take it before changing rows in `jobs`. Taking them in the reverse order could cause a deadlock

## 3. `job_events` Table

```sql
CREATE TABLE job_events (
    id           BIGSERIAL PRIMARY KEY,
    namespace    TEXT NOT NULL,
    job_id       INTEGER NOT NULL,
    event_type   TEXT NOT NULL,
    payload_json JSONB NOT NULL DEFAULT '{}',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    FOREIGN KEY (namespace, job_id) REFERENCES jobs(namespace, job_id)
        ON DELETE CASCADE   -- job_events are also deleted when the jobs record is deleted
);
```

### 3.1 Canonical `event_type` List

The following values are treated as canonical for `event_type`. When adding a new kind, update this section and the implementation together.

| event_type   | When recorded | Recorded by | Typical `payload_json` |
|---|---|---|---|
| `SUBMITTED`  | Immediately after Submit API creates the job | Submit API | `{}` |
| `DISPATCHED` | Immediately after the Dispatcher creates the K8s Job and transitions `DISPATCHING` → `DISPATCHED` | Dispatcher | `{}` |
| `RETRY`      | When the Dispatcher rolls `DISPATCHING` → `QUEUED` due to a transient K8s API error (`retry_count` is incremented) | Dispatcher | `{}` |
| `DEFERRED`   | When the Dispatcher rolls `DISPATCHING` → `QUEUED` due to a ResourceQuota race (`retry_count` is left unchanged, see [dispatcher.md](dispatcher.md) §2.5) | Dispatcher | `{}` |
| `UNSCHEDULABLE` | When the Watcher rolls `DISPATCHED` → `QUEUED` via the DISPATCHED stall guard (`retry_count` is left unchanged and `unschedulable_count` is incremented, see [watcher.md](watcher.md) §3 Step 10) | Watcher | `{"waited_sec": 1834, "attempt": 1, "backoff_sec": 1800}` |
| `RUNNING`    | When the Watcher detects a running Pod (for a sweep, also the end of a task that ran) and updates the DB status to `RUNNING` | Watcher | `{}` |
| `SUCCEEDED`  | When the Watcher detects K8s Job completion | Watcher | `{}` |
| `FAILED`     | When the Watcher / Dispatcher transitions the job to FAILED (permanent error, retry limit exceeded, K8s Job disappeared, time limit exceeded, image pull failure, etc.) | Dispatcher / Watcher | `{"error": "..."}` (via Dispatcher's mark_failed) |
| `CANCELLED`  | When the API accepts a cancel request | API | `{}` |
| `HELD`       | When the API accepts a hold operation | API | `{}` |
| `RELEASED`   | When the API accepts a release operation | API | `{}` |
| `SET`        | When the API changes parameters via a set operation | API | Change content (e.g., `{"cpu": {"old": "1", "new": "2"}}`). Also includes `image` when the image was re-resolved due to a flavor change (see [api.md](api.md) section 11.1) |

The `events` field of the `GET /v1/jobs/{job_id}` response returns these in chronological order, up to 10 entries (see [api.md](api.md) §4). Since the CLI displays the same strings as-is, new event types should use short uppercase tokens, and renaming existing event types must be avoided (it would break CLI backward compatibility).

## 4. `namespace_weights` Table

Manages fair sharing weights per namespace. Namespaces with larger weights have smaller DRF dominant shares for the same cumulative consumption, resulting in higher dispatch priority.

```sql
CREATE TABLE namespace_weights (
    namespace TEXT PRIMARY KEY,
    weight    REAL NOT NULL DEFAULT 1.0
);
```

In the Dispatcher DRF sort, sorting is done by `dominant_share / weight`. Namespaces without rows in the table are treated as weight = 1 (`COALESCE(w.weight, 1)`).

- **weight = 0**: Excluded from dispatch targets (usage prohibited). Jobs remain QUEUED; dispatch resumes when weight is set back to a value greater than 0. Administrators can use this to prevent a specific user from monopolizing the entire cluster by setting other users' weights to 0.
- **weight > 0**: Namespaces with larger weights have smaller dominant shares for the same cumulative consumption, resulting in higher dispatch priority. For example, a namespace with weight = 2 is dispatched preferentially over a namespace with weight = 1 until it consumes more resources. Decimal values (e.g., 1.5) can be specified.

## 5. `namespace_daily_usage` Table

Records per-namespace daily resource consumption. Used for Dispatcher fair sharing (dispatch priority adjustment). Calculates the total for the most recent `FAIR_SHARE_WINDOW_DAYS` days using a sliding window to determine the DRF dominant share.

Independent from the `jobs` table and unaffected by jobs record deletion via `cjob reset`.

```sql
CREATE TABLE namespace_daily_usage (
    namespace              TEXT NOT NULL,
    usage_date             DATE NOT NULL,
    flavor                 TEXT NOT NULL DEFAULT 'cpu',
    cpu_millicores_seconds BIGINT NOT NULL DEFAULT 0,
    memory_mib_seconds     BIGINT NOT NULL DEFAULT 0,
    gpu_seconds            BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (namespace, usage_date, flavor)
);
```

### 5.1 Column Descriptions

| Column | Type | Description |
|---|---|---|
| `namespace` | TEXT | User's namespace |
| `usage_date` | DATE | Date consumption was recorded (UTC) |
| `flavor` | TEXT | ResourceFlavor name. Recorded to apply `flavor_quotas.drf_weight` during DRF calculation |
| `cpu_millicores_seconds` | BIGINT | Daily total of `time_limit_seconds × cpu (in millicores)`. "2" → 2000, "0.5" → 500 |
| `memory_mib_seconds` | BIGINT | Daily total of `time_limit_seconds × memory (in MiB)`. "4Gi" → 4096, "500Mi" → 500 |
| `gpu_seconds` | BIGINT | Daily total of `time_limit_seconds × gpu (count)` |

### 5.2 Addition Processing

**Principle of addition:** consumption is added for jobs that ran. It is also added when whether the job ran cannot be confirmed. Otherwise, jobs that did run could escape the addition.

| Course of the job | Added | Reason |
|---|---|---|
| Became RUNNING | Yes | A running Pod was observed, or a task of the sweep that ran has finished ([watcher.md](watcher.md) §4.3) |
| Became SUCCEEDED without RUNNING being observed | Yes | It completed, so it ran |
| Became FAILED without RUNNING being observed | No only when confirmed as never started | The job may have failed quickly, or its containers may never have started |
| Cancelled before RUNNING was observed (including a later reset) | Only when judged to have run | Even after the job starts running, its status stays DISPATCHED until the Watcher observes it |
| Became FAILED due to an image pull failure | Only when judged to have run | The Pods that failed to pull never ran, but other tasks of the sweep may have |
| Requeued to QUEUED, or became FAILED, by the stall guard | No | A job judged to have run is not targeted ([watcher.md](watcher.md) §3 Step 10) |
| Became FAILED because the K8s Job disappeared while DISPATCHED | No (exception to the principle) | Whether it ran cannot be confirmed, but this is rare ([watcher.md](watcher.md) §3 Step 8) |
| Cancelled before RUNNING was observed, then immediately deleted with `cjob delete` | No (exception to the principle) | The information needed for the addition does not remain in the DB. This is accepted because each such run is short ([watcher.md](watcher.md) §3 Step 5) |

For the conditions, see "Never-started check" and "Has-run check" in [watcher.md](watcher.md) §3 Step 2. When fetching Pods fails, the has-run check uses only the values of the K8s Job (exception to the principle). The checks look at whether a container started rather than at the kind of error, because a list of kinds would miss unforeseen startup failures.

When the Watcher transitions a job to RUNNING, it adds the current day's consumption in the same transaction as recording `started_at`.

Addition calculation: `time_limit_seconds × resource amount` (Method C: reservation only, no return). For sweep jobs: `time_limit_seconds × resource amount × parallelism` (reflecting the maximum amount of simultaneously used resources). No return even if the job completes earlier than `time_limit_seconds`. This creates an incentive for users to accurately estimate `time_limit_seconds` and improves gap filling estimation accuracy.

For jobs cancelled after RUNNING was observed, consumption has already been added and is not returned.

For jobs that finished, or were cancelled without RUNNING being observed, consumption is added via the same calculation according to the table above (see the completion fallback in [watcher.md](watcher.md) §3 Step 2, and Steps 5, 6, and 11).

```sql
INSERT INTO namespace_daily_usage (namespace, usage_date, flavor, cpu_millicores_seconds, memory_mib_seconds, gpu_seconds)
VALUES (:namespace, CURRENT_DATE, :flavor, :delta_cpu, :delta_mem, :delta_gpu)
ON CONFLICT (namespace, usage_date, flavor) DO UPDATE SET
    cpu_millicores_seconds = namespace_daily_usage.cpu_millicores_seconds + EXCLUDED.cpu_millicores_seconds,
    memory_mib_seconds     = namespace_daily_usage.memory_mib_seconds + EXCLUDED.memory_mib_seconds,
    gpu_seconds            = namespace_daily_usage.gpu_seconds + EXCLUDED.gpu_seconds;
```

Atomic UPSERT: INSERT on the first occurrence of the day, then addition thereafter.

### 5.3 Window Aggregation

When the Dispatcher calculates the DRF dominant share in `fetch_dispatchable_jobs()`, it aggregates consumption for the most recent `FAIR_SHARE_WINDOW_DAYS` days.

```sql
-- For window_days=7: rows after CURRENT_DATE - 7 = 7 days covering 6 days ago through today
-- (Rows exactly 7 days ago are deleted in §5.4 and also excluded by this condition)
-- Aggregated per (namespace, flavor) unit (drf_weight is applied by Dispatcher after GREATEST calculation)
SELECT u.namespace, u.flavor,
       SUM(u.cpu_millicores_seconds) AS cpu_millicores_seconds,
       SUM(u.memory_mib_seconds) AS memory_mib_seconds,
       SUM(u.gpu_seconds) AS gpu_seconds
FROM namespace_daily_usage u
WHERE u.usage_date > CURRENT_DATE - :window_days
GROUP BY u.namespace, u.flavor
```

Old days outside the window naturally fall out of the aggregation. Each day, the oldest day drops out, preventing a sudden cliff reset.

### 5.4 Deletion of Old Rows

Immediately before the Dispatcher executes `fetch_dispatchable_jobs()`, it deletes old rows outside the retention period. The retention period is controlled by `USAGE_RETENTION_DAYS` (default 7). It is configured with a separate key from the DRF calculation window (`FAIR_SHARE_WINDOW_DAYS`), allowing longer retention of consumption data for future use cases beyond DRF (e.g., usage statistics).

`USAGE_RETENTION_DAYS >= FAIR_SHARE_WINDOW_DAYS` is required (equality is allowed). If this is violated, data within the DRF window is deleted first and the scores are underestimated. In addition, both keys must be 1 or higher (see [resources.md](resources.md) §2).

```sql
DELETE FROM namespace_daily_usage
WHERE usage_date <= CURRENT_DATE - :retention_days;
```

### 5.5 Design Decisions

- **Independence from jobs table**: No FK, so unaffected by `cjob reset`'s `DELETE FROM jobs`
- **Daily partitioning**: The sliding window eliminates the sudden cliff of a bulk reset (the problem where everyone's consumption becomes 0 immediately after a reset). Each day, the oldest day naturally drops out, smoothing consumption changes
- **Separate columns per resource type**: CPU, memory, and GPU have different consumption patterns, so they are separated to allow the Dispatcher to set weights flexibly
- **BIGINT sufficiency**: Even `time_limit_seconds` (max 604800) × `cpu_millicores` (max 360000) gives at most approximately 2.2 × 10^11 per day. BIGINT (max 9.2 × 10^18) is sufficient
- **flavor column**: DRF calculation independently computes dominant share per flavor, so consumption is recorded separately per flavor. `drf_weight` is applied at calculation time rather than at recording time, so weight changes immediately reflect in existing historical data
- **Separate retention period**: Making `USAGE_RETENTION_DAYS` a separate key from `FAIR_SHARE_WINDOW_DAYS` allows longer retention of consumption data for use cases beyond DRF (usage statistics, etc.). However, `USAGE_RETENTION_DAYS >= FAIR_SHARE_WINDOW_DAYS` must be satisfied (see §5.4)
- **Row count estimate**: namespace count × window days × flavor count. Approximately 20 namespaces × 7 days × 3 flavors = ~420 rows, making aggregation query cost negligible

## 6. `node_resources` Table

Records effective allocatable resources per compute node in the cluster (the value obtained by subtracting DaemonSet Pod requests from `allocatable`). The Watcher periodically fetches node information from the K8s API (`NODE_RESOURCE_SYNC_INTERVAL_SEC`, default 300 seconds) and updates via UPSERT.

```sql
CREATE TABLE node_resources (
    node_name           TEXT PRIMARY KEY,
    cpu_millicores      INTEGER NOT NULL,    -- Effective allocatable CPU (millicores, after subtracting DaemonSet Pod requests)
    memory_mib          INTEGER NOT NULL,    -- Effective allocatable memory (MiB, after subtracting DaemonSet Pod requests)
    gpu                 INTEGER NOT NULL DEFAULT 0,  -- Allocatable GPU (nvidia.com/gpu)
    flavor              TEXT NOT NULL DEFAULT 'cpu', -- ResourceFlavor name (matches name in RESOURCE_FLAVORS config)
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

CPU and memory store the effective allocatable after subtracting DaemonSet Pod (calico-node, kube-proxy, etc.) requests. This ensures that the Submit API reject validation, Dispatcher DRF normalization, and cjobctl `set-quota` validation all operate on "the amount actually available for jobs." GPU subtraction is not performed since DaemonSet-originated consumption is not expected.

The `flavor` column is set by the Watcher based on the source selector used to fetch nodes. For nodes fetched by the `label_selector` of each flavor definition in the `RESOURCE_FLAVORS` config (see [resources.md](resources.md)), that flavor's `name` is set. `DEFAULT 'cpu'` ensures backward compatibility with existing data.

### 6.1 Sync Processing

The Watcher fetches `status.allocatable` for nodes matching the `label_selector` of each flavor definition in the `RESOURCE_FLAVORS` config (see [resources.md](resources.md)), calculates effective allocatable by subtracting DaemonSet Pod CPU/memory requests obtained via `list_pod_for_all_namespaces()`, and UPSERTs per node. Nodes that exist in the DB but have disappeared from K8s (decommissioned, label removed) are DELETEd. See [watcher.md](watcher.md) §1.1 for details.

```sql
-- UPSERT (per node)
INSERT INTO node_resources (node_name, cpu_millicores, memory_mib, gpu, flavor, updated_at)
VALUES (:name, :cpu, :mem, :gpu, :flavor, NOW())
ON CONFLICT (node_name) DO UPDATE SET
    cpu_millicores = :cpu,
    memory_mib = :mem,
    gpu = :gpu,
    flavor = :flavor,
    updated_at = NOW();

-- Delete nodes that have disappeared from K8s
DELETE FROM node_resources WHERE node_name != ALL(:current_node_names);
```

### 6.2 Access Patterns

**Submit API (resource over-limit reject validation)**: Fetches all rows of the nodes of the specified flavor and determines the maximum value of each resource. Combined with the nominalQuota from the `flavor_quotas` table, determines the effective upper limit as `min(max node allocatable, nominalQuota)`. Rejects with 400 if requested resources exceed the effective upper limit, or if no node satisfies all requests at the same time. For a sweep, the total allocatable and the sum of the number of Pods that fit on each node are also validated (see [api.md](api.md) §2 and §2.1).

```sql
SELECT cpu_millicores, memory_mib, gpu
FROM node_resources
WHERE flavor = :flavor;
```

**Dispatcher (DRF normalization)**: Fetches the total allocatable per flavor, compares it with the nominalQuota from the `flavor_quotas` table (§7), and uses `MIN(allocatable, nominalQuota)` as the capacity of that flavor. Capacities are not summed across flavors. This normalizes by the actually usable resource amount when nominalQuota is smaller than allocatable. A flavor not in `flavor_quotas` is treated as having no quota constraint, and its allocatable total is used as its capacity as-is (when `flavor_quotas` is empty, this applies to all flavors).

```sql
-- Total allocatable per flavor
SELECT flavor,
       COALESCE(SUM(cpu_millicores), 0) AS total_cpu,
       COALESCE(SUM(memory_mib), 0) AS total_memory,
       COALESCE(SUM(gpu), 0) AS total_gpu
FROM node_resources
GROUP BY flavor;

-- nominalQuota (same query as §7.2)
SELECT flavor, cpu, memory, gpu FROM flavor_quotas;
```

On the Python side, `MIN(allocatable, nominalQuota)` is calculated per flavor and maintained as per-flavor capacity along with `drf_weight` (via the `_fetch_flavor_caps()` function). TEXT values for nominalQuota are parsed using `parse_cpu_millicores()` / `parse_memory_mib()` / `parse_count()`. If they cannot be converted, allocatable is used as the capacity as-is (see [resources.md](resources.md) §3).

**cjobctl (total allocatable per flavor)**: In `set-quota` validation, fetches the total allocatable for the node group corresponding to the specified flavor. Since the flavor name is unified with the Kueue ResourceFlavor name, it can be used directly in queries without conversion.

CPU is summed after rounding down to integer core units per node, reflecting bin-packing constraints. Fractional cores per node (e.g., the 0.633 core surplus after subtracting DaemonSet Pod requests) cannot be consumed by integer-core jobs, and allowing nominalQuota up to the total including fractions would result in "jobs that have capacity in the cluster-wide quota but cannot be placed on any node and remain waiting as DISPATCHED." Memory and GPU are summed directly (memory is already granular enough in MiB units, GPU is already integer).

```sql
SELECT COALESCE(SUM((cpu_millicores / 1000) * 1000), 0) AS total_cpu,
       COALESCE(SUM(memory_mib), 0) AS total_memory,
       COALESCE(SUM(gpu), 0) AS total_gpu
FROM node_resources
WHERE flavor = :flavor;
```

### 6.3 Design Decisions

- **Per-node rows**: Submit API reject validation requires deciding "which node the request fits on"; cluster totals alone are insufficient. Maintaining per-node data enables both per-node reject validation and SUM()-based DRF normalization from a single table
- **updated_at**: Used in cjobctl to check the freshness of node information. Enables detection of stale data when the Watcher stops
- **Row count estimate**: Same as the number of compute nodes. Approximately 10-50 nodes are assumed, making query cost negligible
- **Fallback when table is empty**: When Watcher is not running, `node_resources` is empty. The Submit API skips validation, and the Dispatcher disables DRF sorting and falls back to namespace name order. This allows the system to operate before the Watcher starts
- **Unified flavor naming**: Values of `node_resources.flavor` and `jobs.flavor` must match Kueue ResourceFlavor `metadata.name`. This eliminates the need for name conversion between DB queries and the Kueue API
- **Reason for subtracting DaemonSet Pod requests**: `status.allocatable` includes DaemonSet Pod (calico-node, kube-proxy, etc.) requests and thus exceeds "the amount actually available for jobs." Subtracting them in the Watcher and recording the effective allocatable ensures that Submit API resource upper limit validation (max allocatable of a single node) and cjobctl `set-quota` validation (total allocatable per flavor) reflect reality. This prevents the situation where "the limit display shows it should be submittable, but the Kubernetes scheduler cannot place it on any node"

## 7. `flavor_quotas` Table

Records the nominalQuota for each ResourceFlavor in the ClusterQueue. The Watcher periodically fetches the ClusterQueue from the K8s API (same cycle as `node_resources`) and updates via UPSERT.

```sql
CREATE TABLE IF NOT EXISTS flavor_quotas (
    flavor      TEXT PRIMARY KEY,
    cpu         TEXT NOT NULL,
    memory      TEXT NOT NULL,
    gpu         TEXT NOT NULL DEFAULT '0',
    drf_weight  REAL NOT NULL DEFAULT 1.0,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

`cpu`, `memory`, and `gpu` store nominalQuota values as K8s resource quantity strings (e.g., `"256"`, `"1000Gi"`, `"4"`). They are stored as-is for direct display in the CLI, avoiding information loss from parse→restore (e.g., 1000Gi → 1024000 MiB → unrestorable).

`drf_weight` is a weight coefficient by which this flavor's dominant share is multiplied during DRF calculation (it is not applied to consumption or capacity; see §7.2). Default 1.0. Set larger values for precious resources like GPU (e.g., 2.0), and smaller values for low-spec flavors (e.g., 0.5). The Watcher sync only updates `cpu`, `memory`, `gpu`, and `updated_at`, so `drf_weight` is not affected. Set via `cjobctl cluster set-drf-weight`.

### 7.1 Sync Processing

The Watcher fetches the ClusterQueue via `CustomObjectsApi.get_cluster_custom_object()`, reads the nominalQuota from `resources[]` for each flavor in `spec.resourceGroups[0].flavors[]`, and UPSERTs. Flavors that exist in the DB but not in the ClusterQueue are DELETEd.

```sql
-- UPSERT (per flavor)
INSERT INTO flavor_quotas (flavor, cpu, memory, gpu, updated_at)
VALUES (:flavor, :cpu, :memory, :gpu, NOW())
ON CONFLICT (flavor) DO UPDATE SET
    cpu = :cpu,
    memory = :memory,
    gpu = :gpu,
    updated_at = NOW();

-- Delete flavors that have disappeared from ClusterQueue
DELETE FROM flavor_quotas WHERE flavor != ALL(:current_flavors);
```

### 7.2 Access Patterns

**Submit API (resource over-limit reject validation)**: Fetches the nominalQuota for the specified flavor at job submission and, combined with the MAX value from `node_resources`, determines the effective upper limit as `min(max_node_allocatable, nominalQuota)`. For sweeps, determines the cluster-wide check upper limit as `min(total allocatable, nominalQuota)`.

```sql
SELECT cpu, memory, gpu
FROM flavor_quotas
WHERE flavor = :flavor;
```

**Submit API (`GET /v1/flavors`)**: Fetches the nominalQuota for each flavor and returns it to the CLI. The CLI combines it with the MAX value from `node_resources` to calculate and display the per-task resource upper limit (`min(max_node_allocatable, nominalQuota)`).

```sql
SELECT flavor, cpu, memory, gpu
FROM flavor_quotas;
```

**Dispatcher (DRF flavor weight)**: Fetches per-flavor capacity (`MIN(allocatable, nominalQuota)`) and `drf_weight` for use in per-flavor dominant share calculation. `drf_weight` is not directly applied to consumption or capacity, but applied to the per-flavor dominant share (`GREATEST(cpu_share, mem_share, gpu_share)`) before summing across all flavors.

```sql
SELECT flavor, cpu, memory, gpu, drf_weight FROM flavor_quotas;
```

**cjobctl (DRF weight setting)**: Updates `drf_weight` for the specified flavor.

```sql
UPDATE flavor_quotas SET drf_weight = :weight WHERE flavor = :flavor;
```

### 7.3 Design Decisions

- **TEXT storage**: nominalQuota is stored as K8s resource quantity strings as-is. "1000Gi" can be displayed directly in the CLI, avoiding information loss from numeric parse→restore (e.g., 1000Gi → 1024000 MiB → unrestorable). No resource quantity arithmetic in the DB is needed
- **Fallback when table is empty**: When the Watcher has not synced, `flavor_quotas` is empty. Submit API resource validation uses only `node_resources` allocatable for judgment. `GET /v1/flavors` returns `quota: null`, and the CLI displays `(Resource information is not available yet)`
- **drf_weight separation**: `drf_weight` is a value set by administrators, not fetched from Kueue, so it is excluded from Watcher sync and set individually via `cjobctl cluster set-drf-weight`. If the Watcher DELETEs a flavor, its `drf_weight` is also deleted; if INSERTed, the default 1.0 is applied
- **Row count estimate**: Same as the number of flavors. Approximately 2-5 flavors are assumed, making query cost negligible

## 8. `namespace_resource_quotas` Table

Records ResourceQuota usage status for each user namespace. The Watcher periodically fetches ResourceQuota from the K8s API and updates via UPSERT. The interval is `RESOURCE_QUOTA_SYNC_INTERVAL_SEC` (default 10 seconds), independent of the `node_resources` sync. Used by the Dispatcher to check remaining resources before dispatch and hold jobs as QUEUED when insufficient.

```sql
CREATE TABLE namespace_resource_quotas (
    namespace            TEXT PRIMARY KEY,
    hard_cpu_millicores  INTEGER NOT NULL,
    hard_memory_mib      INTEGER NOT NULL,
    hard_gpu             INTEGER NOT NULL DEFAULT 0,
    hard_count           INTEGER,              -- hard value of count/jobs.batch. NULL = no limit
    used_cpu_millicores  INTEGER NOT NULL,
    used_memory_mib      INTEGER NOT NULL,
    used_gpu             INTEGER NOT NULL DEFAULT 0,
    used_count           INTEGER,              -- used value of count/jobs.batch. NULL = no limit
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

`hard_*` stores parsed numeric values from `spec.hard`, and `used_*` stores parsed numeric values from `status.used`. CPU in millicores, memory in MiB, GPU in units. The reason for storing as numeric values (same as `node_resources`) is that the Dispatcher calculates remaining resources (hard - used) on the Python side and compares with job resource requests.

`hard_count` / `used_count` store `count/jobs.batch` ResourceQuota values. If `count/jobs.batch` is not set in ResourceQuota, both columns are `NULL`, and the Dispatcher treats the namespace as having no Job count limit. Unlike CPU/memory/GPU which store `0` when unset, `count/jobs.batch` is optional in ResourceQuota, so `NULL` explicitly indicates "not set."

### 8.1 Sync Processing

The Watcher fetches all user namespaces with the `USER_NAMESPACE_LABEL` label from the K8s API. It fetches the ResourceQuotas of all namespaces with a single list call and UPSERTs only those of user namespaces. All user namespaces are tracked regardless of whether they have jobs (to track resource consumption by JupyterHub User Pods, etc. before job submission). Rows for namespaces that are no longer user namespaces are DELETEd.

```sql
-- UPSERT (per namespace)
INSERT INTO namespace_resource_quotas
(namespace, hard_cpu_millicores, hard_memory_mib, hard_gpu, hard_count,
 used_cpu_millicores, used_memory_mib, used_gpu, used_count, updated_at)
VALUES (:ns, :h_cpu, :h_mem, :h_gpu, :h_count, :u_cpu, :u_mem, :u_gpu, :u_count, NOW())
ON CONFLICT (namespace) DO UPDATE SET
    hard_cpu_millicores = :h_cpu, hard_memory_mib = :h_mem, hard_gpu = :h_gpu,
    hard_count = :h_count,
    used_cpu_millicores = :u_cpu, used_memory_mib = :u_mem, used_gpu = :u_gpu,
    used_count = :u_count,
    updated_at = NOW();

-- Delete namespaces that are no longer active
DELETE FROM namespace_resource_quotas WHERE namespace NOT IN (:active_namespaces);
```

User namespaces for which no ResourceQuota exists (not included in the list result) have their rows DELETEd. This causes the Dispatcher to treat that namespace as having no limits. If the list of namespaces or ResourceQuotas cannot be fetched due to a K8s API error, the existing data of all namespaces is retained and the fetch is retried in the next sync. For a namespace with a value that cannot be converted to a number or does not fit in `INTEGER`, only its row is left without being updated (see [watcher.md](watcher.md) §1.3).

GPU values are fetched from ResourceQuota as `requests.{gpu_resource_name}` using the `gpu_resource_name` from each flavor definition in the `RESOURCE_FLAVORS` config (see [resources.md](resources.md)). When multiple GPU resource names are configured, the first non-zero value found is used.

`count/jobs.batch` is fetched directly from `spec.hard`. If `count/jobs.batch` is included in `spec.hard`, an integer value is stored in `hard_count` and an integer value from `status.used` in `used_count`. If not included in `spec.hard`, both columns store `NULL`.

### 8.2 Access Patterns

**Dispatcher (ResourceQuota pre-check)**: Fetches remaining resources for dispatch candidate namespaces and compares with job resource requests.

```sql
SELECT namespace, hard_cpu_millicores, hard_memory_mib, hard_gpu,
       used_cpu_millicores, used_memory_mib, used_gpu,
       hard_count, used_count
FROM namespace_resource_quotas
WHERE namespace IN (:candidate_namespaces);
```

Namespaces without rows in the table either have no ResourceQuota or the Watcher has not synced, and are dispatched as having no limits.

**Usage API (ResourceQuota display)**: Returns the self namespace's ResourceQuota usage status via `GET /v1/usage`.

```sql
SELECT hard_cpu_millicores, hard_memory_mib, hard_gpu, hard_count,
       used_cpu_millicores, used_memory_mib, used_gpu, used_count
FROM namespace_resource_quotas
WHERE namespace = :namespace;
```

If no row exists, `resource_quota` in the response is set to `null`.

**cjobctl (admin ResourceQuota list)**: Displays ResourceQuota usage status for all user namespaces via `cjobctl usage quota`. Fetches the user namespace list from the K8s API and cross-references with the DB.

```sql
SELECT namespace, hard_cpu_millicores, hard_memory_mib, hard_gpu,
       used_cpu_millicores, used_memory_mib, used_gpu, updated_at,
       hard_count, used_count
FROM namespace_resource_quotas
ORDER BY namespace;
```

Namespaces without rows in the DB are displayed as `-` indicating no ResourceQuota set.

### 8.3 Design Decisions

- **Pre-parsed numeric storage**: Same reason as `node_resources`. The Dispatcher calculates remaining resources (hard - used) on the Python side and compares with the job's `cpu_millicores` / `memory_mib` / `gpu`
- **Storing both hard/used**: Storing the original values rather than just remaining (hard - used) allows checking usage status in cjobctl display and debugging
- **No row = no limit**: When ResourceQuota does not exist for a namespace or the Watcher has not synced, the table is empty. The Dispatcher dispatches these namespaces as having no limits. Consistent with the fallback pattern of `node_resources` / `flavor_quotas`
- **Row count estimate**: Same as the number of active namespaces. Approximately 20 namespaces are assumed, making query cost negligible

## 9. State Transitions

```text
QUEUED
  ├─ HELD (user holds → Dispatcher skips. Returns to QUEUED on release)
  │    ├─ QUEUED (user releases hold)
  │    └─ CANCELLED (user cancels)
  ├─ CANCELLED (user cancels → Dispatcher skips on next scan)
  └─ DISPATCHING (when Dispatcher selects via DB scan and updates to DISPATCHING)
       ├─ CANCELLED (user cancels → skipped before CAS, Watcher deletes K8s Job after CAS)
       ├─ DISPATCHED (Kubernetes Job creation succeeded)
       │    ├─ CANCELLED (user cancels → Watcher deletes K8s Job)
       │    ├─ QUEUED (stall guard: Watcher detects the job cannot be placed, deletes the K8s Job and requeues it with a retry_after backoff)
       │    ├─ FAILED (stall guard: Watcher detects a job whose containers keep failing to start, deletes the K8s Job and transitions it)
       │    ├─ FAILED (image pull failure: Watcher detects a Pod whose image cannot be pulled and transitions the job after deleting the K8s Job)
       │    ├─ SUCCEEDED / FAILED (when the K8s Job completes or fails before RUNNING is observed)
       │    ├─ FAILED (K8s Job disappeared: the K8s Job no longer exists due to TTL expiration or manual deletion)
       │    └─ RUNNING (Watcher detects Pod running, or the end of a sweep task that ran)
       │         ├─ SUCCEEDED
       │         ├─ FAILED (job failure / time limit exceeded / K8s Job disappeared)
       │         └─ CANCELLED (user cancels → Watcher deletes K8s Job)
       ├─ QUEUED (on retry: Dispatcher restart / retry_after rollback after a K8s transient failure or a ResourceQuota race)
       └─ FAILED (validation error / max retry exceeded)
CANCELLED (user cancels at any point in QUEUED / HELD / DISPATCHING / DISPATCHED / RUNNING)
CANCELLED / SUCCEEDED / FAILED
  └─ DELETING (after POST /v1/reset, transitions in bulk from these 3 states · waiting for K8s Job deletion and DB cleanup by Watcher)
       └─ (after deletion completes, Watcher deletes DB records and resets counter)
```
