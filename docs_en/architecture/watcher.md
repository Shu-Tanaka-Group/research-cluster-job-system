> *This document was auto-translated from the [Japanese original](../../docs/architecture/watcher.md) by Claude and may contain errors. Refer to the original for the authoritative content.*

# Watcher / Reconciler Design

## 1. Role

The Watcher / Reconciler reflects the execution state on the Kubernetes side into the DB.

- Monitoring Job status
- Monitoring Pod status
- Transitioning to `RUNNING` / `SUCCEEDED` / `FAILED`
- Enforcing the time limit (`time_limit_seconds`)
- Requeueing jobs stalled in `DISPATCHED` back to `QUEUED` (guard for unschedulable jobs). Jobs whose containers keep failing to start transition to `FAILED`
- Transitioning jobs whose container image cannot be pulled to `FAILED` (image pull failure detection)
- Deleting K8s Jobs for `CANCELLED` jobs
- Deleting K8s Jobs, deleting DB records, and resetting counters for `DELETING` jobs
- Detecting orphan Jobs
- Correcting discrepancies between DB and Kubernetes
- Providing Prometheus counter metrics (`cjob_jobs_completed_total` / `cjob_jobs_unschedulable_requeued_total`) via the `/metrics` endpoint on `WATCHER_METRICS_PORT`

The Watcher touches the `/tmp/liveness` file before the main loop starts and upon completion of each scan cycle. It is also touched before the loop starts because the first cycle takes longer when recovering with work that accumulated during downtime. With only the touch upon cycle completion, the file would not exist until the first cycle finishes, so the probe would keep failing and the Watcher could restart repeatedly. Kubernetes' Liveness probe checks the last modification time of this file to detect loop stoppage and trigger a restart (see [deployment.md](../deployment.md) §13.5).

The Watcher retrieves the namespace directly from the `cjob.io/namespace` label on K8s Jobs, so it does not depend on namespace naming conventions (the Watcher only reads existing labels and does not construct namespace names).

## 1.1 Node Resource Synchronization

The Watcher periodically fetches `allocatable` resources from K8s API nodes and writes them to the `node_resources` table in the DB (see [database.md](database.md) §6).

- The fetch interval is controlled by `NODE_RESOURCE_SYNC_INTERVAL_SEC` (default 300 seconds). It runs once every N cycles of the main loop (which runs at `DISPATCH_BUDGET_CHECK_INTERVAL_SEC` intervals).
- It iterates through each flavor definition in the `RESOURCE_FLAVORS` setting (see [resources.md](resources.md)) and fetches nodes from the K8s API using `label_selector`. Each node is recorded with that flavor definition's `name` as the flavor value.
- The number of GPU resources is retrieved from `status.allocatable` using the `gpu_resource_name` in the flavor definition. Flavors without `gpu_resource_name` set are recorded with 0 GPU count.
- Fetch results from each flavor are merged with deduplication by node name. For nodes matching the labels of multiple flavors, the flavor defined earlier in `RESOURCE_FLAVORS` takes precedence.
- The CPU and memory recorded in the DB are the effective allocatable after subtracting DaemonSet Pod requests (only CPU and memory are subtracted; GPU is not). `list_pod_for_all_namespaces()` is paginated with `WATCHER_K8S_LIST_PAGE_SIZE` (see §5.2), and for each page, Pods whose `metadata.ownerReferences` contain `kind: DaemonSet`, have `spec.nodeName` set, and whose `status.phase` is `Pending` / `Running` are aggregated per node (raw Pod objects are discarded once each page has been processed). The `spec.containers[].resources.requests` for each Pod are summed and subtracted from `allocatable` (initContainers are excluded). Containers without requests set are treated as 0, and if the subtraction result is negative it is clamped to 0.
- The first run executes immediately after Watcher startup, and repeats at the configured interval thereafter.
- Nodes that exist in the DB but are no longer present in the node list retrieved from the K8s API (removed or label-stripped) are DELETEd.
- If a K8s API call fails, a log is output and the cycle is skipped; the next cycle will retry (existing DB data is preserved). Even if fetching nodes for a specific flavor fails, node synchronization for other flavors continues. If the DaemonSet Pod fetch API call fails, the entire node synchronization for that cycle is skipped (to avoid writing inaccurate effective allocatable to the DB).

## 1.2 nominalQuota Synchronization

The Watcher periodically fetches the nominalQuota from the ClusterQueue via the K8s API and writes it to the `flavor_quotas` table in the DB (see [database.md](database.md) §7).

- Runs on the same cycle as node resource synchronization (§1.1).
- Fetches the ClusterQueue (`CLUSTER_QUEUE_NAME`, default `cjob-cluster-queue`) using `CustomObjectsApi.get_cluster_custom_object()`.
- For each flavor in `spec.resourceGroups[0].flavors[]`, reads nominalQuota from `resources[]`. Maps resource name `cpu` → cpu column, `memory` → memory column, others → gpu column.
- If a K8s API call fails, a log is output and the cycle is skipped; the next cycle will retry (existing DB data is preserved).

## 1.3 ResourceQuota Synchronization

The Watcher periodically fetches the ResourceQuota usage status of each user namespace from the K8s API and writes it to the `namespace_resource_quotas` table in the DB (see [database.md](database.md) §8).

- Runs at intervals of `RESOURCE_QUOTA_SYNC_INTERVAL_SEC` (default 10 seconds). Operates on a cycle independent from node resource synchronization (§1.1) and nominalQuota synchronization (§1.2).
- Fetches all user namespaces using `CoreV1Api.list_namespace(label_selector=USER_NAMESPACE_LABEL)`. All user namespaces are tracked regardless of whether they have jobs (to capture resource consumption by User Pods such as JupyterHub before job submission).
- Fetches ResourceQuotas for all namespaces in a single API call using `CoreV1Api.list_resource_quota_for_all_namespaces(field_selector="metadata.name=RESOURCE_QUOTA_NAME")`.
- Only entries corresponding to user namespaces are processed from the fetch results. From `spec.hard` and `status.used`, it retrieves `requests.cpu`, `requests.memory`, GPU resources (using `gpu_resource_name` from `RESOURCE_FLAVORS` settings), and `count/jobs.batch`. CPU, memory, and GPU / Job counts are parsed using `parse_cpu_millicores()`, `parse_memory_mib()`, and `parse_count()`, respectively (see [resources.md](resources.md) §3). `count/jobs.batch` is retrieved as an integer only if present in `spec.hard`; otherwise, it is UPSERTed as `NULL`.
- If a user namespace's ResourceQuota is not included in the fetch results, the corresponding DB row is DELETEd. The Dispatcher treats that namespace as having no limit.
- On K8s API error, a log is output and processing is skipped; existing DB data is preserved.
- For a namespace with a value that cannot be converted to a number (see [resources.md](resources.md) §3) or does not fit in the DB's `INTEGER` (such as CPU over about 2.14 million cores, or memory of 2 PiB or more), an error log is output, the update is skipped, and its DB row keeps the previous values. Sync continues for the other namespaces. The row is not deleted because the Dispatcher would then treat the namespace as having no limits. A namespace that has never been synced has no row and is treated as having no limits, but the ResourceQuota on the Kubernetes side is still in effect.
- Rows for namespaces that are no longer user namespaces (label stripped) are DELETEd.

## 2. Necessity

Even though the Dispatcher creates a Job via a DB scan, the subsequent execution state (RUNNING / SUCCEEDED / FAILED) is only finalized on the Kubernetes side.
The Dispatcher alone cannot detect K8s Job completion / failure, so the Watcher is necessary.

## 3. Minimum Algorithm

1. Periodically monitor the Kubernetes Job list using `WATCHER_K8S_LIST_PAGE_SIZE` (§5.5) for pagination, converting each page to lightweight dataclasses (§5.1). **If an API call fails for any page, the entire reconcile cycle is skipped** (Steps 2–9 and DELETING Phase 2 assume the K8s Job list is complete; continuing with an incomplete list would cause Step 8 to wrongly transition healthy jobs to FAILED and DELETING Phase 2 to clean up DB records while K8s Jobs still exist).
2. Interpret the Job's `status.conditions` according to the following rules:

   | K8s Job's `status.conditions` | DB status | Notes |
   |---|---|---|
   | `type: Complete, status: True` | `SUCCEEDED` | |
   | `type: Failed, status: True, reason: DeadlineExceeded` | `FAILED` | Set `last_error` to `"time limit exceeded"`. cjob does not set `activeDeadlineSeconds` on K8s Jobs (the time limit is enforced in §3 Step 9), so this condition only appears for Jobs created before this change or Jobs given an `activeDeadlineSeconds` manually |
   | `type: Failed, status: True` | `FAILED` | Includes Pod exit code non-zero / startup failures. If no container started, the reason is set in `last_error` (see "Recording the reason for a startup failure" below) |
   | No conditions, `status.active > 0` and `status.ready > 0` | `RUNNING` | On first RUNNING transition, record `started_at`, retrieve `node_name` from all Pods' `spec.nodeName` and record it, and add cumulative consumption to `namespace_daily_usage` (see [database.md](database.md) §5.2) |
   | No conditions, a sweep that has finished tasks and meets the "has-run check" (described below) | `RUNNING` | Same processing as above. See §4.3 for details of the decision |

   **Handling Pending Pods:** A K8s Job's `status.active` is the count of "pending and running pods which are not terminating", so a Job whose Pod stays Pending due to insufficient node resources still reports `active > 0`. To avoid misclassifying a Pending Pod as RUNNING, combine the check with `status.ready` (Pods whose `Ready` condition is True, provided by the `JobReadyPods` feature that reached GA in K8s 1.26) to confirm that at least one Pod actually has its containers running. cjob jobs do not define readiness probes, so the kubelet's default behavior sets Pod Ready to True once all containers are Running; thus `ready > 0` is equivalent to "at least one Pod's containers are Running". `status.ready` is already included in the `list_job_for_all_namespaces()` response, so no additional K8s API / etcd load is incurred (for the minimum K8s version requirement, see [prerequisites.md](prerequisites.md) §1).

   **Completion fallback (usage recording):** Jobs that complete within one scan cycle cannot be observed in RUNNING state by the Watcher, and transition directly from DISPATCHED to SUCCEEDED / FAILED. In this case `started_at` remains NULL, so on completion transition, if `started_at` is NULL, `_record_resource_usage` is called to add usage to `namespace_daily_usage`. `started_at` is kept NULL (since RUNNING was never actually observed). The same fallback applies to sweep jobs. However, usage is not added when a job transitioning to `FAILED` meets the "never-started check" below.

   **Never-started check:** A job that meets all of the following conditions is treated as confirmed to have never started any container. This covers cases where the node rejected the Pod (`UnexpectedAdmissionError` / `OutOfcpu`, etc.) and where the image has no `/bin/bash` (`StartError`).

   - `status.succeeded` of the K8s Job is 0 (including unset) and `status.failed` is 1 or more
   - The number of Pods confirmed as never started is at least `status.failed`. If Pods have been deleted and the number falls short, the job is treated as unconfirmed
   - There is no Pod that may have run. If even one Pod matches either of the following, the job is treated as unconfirmed
     - It shows evidence of a started container (`state.running`, or `state.terminated` with `startedAt` after the Unix epoch). This applies regardless of `status.phase`. The kubelet does not update `status.phase` until the Pod has fully stopped, even after its containers exit, so the phase alone would miss such Pods
     - It has finished (`status.phase` is `Succeeded` or `Failed`) but is not confirmed as never started

   The third condition is needed when the job has not finished yet (the transition of a sweep to `RUNNING`, and Step 11). Pods are fetched after the K8s Job list, so they may include never-started Pods not yet counted in `status.failed`. Comparing the numbers alone could misjudge a sweep whose tasks have run as never started.

   A Pod confirmed as never started is one that has `status.phase` of `Failed` and matches either of the following.

   | `status.containerStatuses` of the Pod | Situation |
   |---|---|
   | Empty (including unset) | The node rejected the Pod. The kubelet sets only `phase` / `reason` / `message` |
   | Every container is in `state.terminated` with `startedAt` at or before the Unix epoch (`1970-01-01T00:00:00Z`) | The container was created but failed to start. containerd does not record a start time, so it becomes the epoch |

   When no Pod exists, when fetching Pods fails, or when `startedAt` is unset, the check cannot confirm anything, so usage is added. `startedAt` is unset when the kubelet could not obtain the container's state (`ContainerStatusUnknown`), which can also happen after the container has run. The Pod information comes from the cache in §5.4. Only Pods of the current K8s Job are considered; Pods of an earlier K8s Job with the same name are not included.

   Expected constraints:

   - When a node fails before startup, the Pod is deleted or becomes `ContainerStatusUnknown`, so usage may be added even though the job never ran
   - If the kubelet restarts right after startup and then rejects the Pod, `containerStatuses` can become empty even though the job ran. Usage is not added only if this happens before `RUNNING` is observed
   - In Step 11, if the Pod of a task that ran has already been deleted and another Pod fails to start after the K8s Job list is fetched, the number of such Pods can satisfy `status.failed`, and usage is not added even though the sweep ran. This is accepted because it must also coincide with an image pull failure and is rare
   - When the container runtime is cri-dockerd, `startedAt` of a container that failed to start is set to its creation time, so startup failures cannot be detected and usage is added

   **Recording the reason for a startup failure:** a job whose container failed to start leaves no log, so the cause cannot be investigated from logs. Therefore, when a job that becomes `FAILED` without `RUNNING` being observed meets the "never-started check" and has a Pod that failed to start (the second row of the table above), the reason, message, and image name of one such Pod are set in `last_error`.

   - Format: `"container failed to start: <reason>: <message> (image: <image name>)"`. The message is omitted if there is none
   - Example: `"container failed to start: StartError: failed to create containerd task: ... exec: \"/bin/bash\": stat /bin/bash: no such file or directory (image: docker.io/library/busybox:1.37.0)"`
   - Pods being deleted (with `metadata.deletionTimestamp` set) are not used, because the failure of a Pod deleted while starting does not necessarily indicate a problem with the image or the command
   - It is not set for a sweep that has tasks that ran, because the startup failure is not necessarily the cause of the whole failure, and the failed tasks can be investigated through `failed_indexes` and the logs
   - `"time limit exceeded"` set for `DeadlineExceeded` is not overwritten

   The same format is used for jobs that the stall guard (Step 10) transitions to `FAILED`.

   **Has-run check:** tasks may already have run even though the status is `DISPATCHED`. There is a delay between the start of execution and its observation by the Watcher, and short tasks can finish before `RUNNING` is observed. Therefore, a job that meets any of the following conditions is treated as having run.

   - `status.ready` or `status.succeeded` of the K8s Job is 1 or more
   - There is a Pod that may have run (same criteria as the third condition of the "never-started check")
   - `status.failed` is 1 or more, and the job does not meet the "never-started check"

   The result is used as follows.

   - **Status sync of sweeps (Step 4)**: a sweep that has finished tasks and meets the check becomes `RUNNING` (§4.3)
   - **Deletion of the K8s Job (Steps 5, 6, and 11)**: usage is added for a job that meets the check, via the same calculation as the completion fallback
   - **Stall guard (Step 10)**: a job that meets the check is not requeued

   Pods are inspected in addition to the K8s Job values to catch starts and exits that are not yet reflected in those values. When fetching Pods fails, only the K8s Job values are used. If they are all 0, the job is considered not to have run. This is an exception to the principle that usage is also added when whether the job ran cannot be confirmed ([database.md](database.md) §5.2), so that the full amount for the time limit is not added to jobs that were only waiting for placement or an image pull.

   Expected constraint: tasks that start between the Pod fetch and the K8s Job deletion cannot be detected. This is accepted because they can run only for a very short time.

3. Identify the corresponding `job_id` from the `cjob.io/job-id` and `cjob.io/namespace` labels (matching by `k8s_job_name` is not used).
4. Update the DB state. However, jobs with DB status `CANCELLED` or `DELETING` are not overwritten (the intentional DB state is preserved even if the K8s side has completed / failed). Note that `HELD` jobs are not targeted by this step because their K8s Job has not been created. Changes made in the middle of a cycle, such as a cancel, are not overwritten either, according to the rules in "Conflicts between job updates and cancels" (at the end of this section).
5. If a K8s Job exists for a DB job with status `CANCELLED`, delete it (the DB status remains `CANCELLED` even after K8s Job deletion).

   **Recording usage before deletion:** so that jobs cancelled before `RUNNING` is observed do not escape the addition, usage is added before the K8s Job is deleted for jobs whose `started_at` and `finished_at` are both NULL and that meet the "has-run check" in Step 2. Phase 1 of Step 6 does the same.

   - **Recording `started_at`**: `started_at` is set to the current time in the same transaction as the addition, marking the usage as added. Even if the K8s Job deletion fails and the job is processed again in the next cycle, usage is not added twice. The value may be later than the actual start
   - **Why `finished_at` is checked**: for a job that finished without `RUNNING` being observed, whether to add usage was already decided when it finished, while `started_at` stays NULL. `finished_at` identifies such jobs so that usage is not added again when `cjob reset` changes them to `DELETING`. The transition to `CANCELLED` does not set `finished_at`
   - **Processing order**: unlike Step 9, the DB is updated before the deletion. If the deletion came first and the Watcher crashed before the commit, the K8s Job needed for the check would be lost and usage could not be added. Because the status is not changed, a K8s Job left behind by a failed deletion does not cause the inconsistency described in Step 9
   - **When no row was updated**: the status changed after it was read (e.g. `CANCELLED` → `DELETING`). The K8s Job is not deleted, and the check is repeated in the next cycle

   Expected constraint: if a job is deleted with `cjob delete` right after `cjob cancel`, its DB row is gone, so Step 7 deletes the K8s Job as an orphan Job and usage is not added. The computation that escapes the addition is limited to one scan cycle (about 10 seconds) × parallelism each time, and every attempt has to wait for dispatch and Pod startup, so this is accepted, including the possibility of deliberate repetition.
6. Process DB jobs with status `DELETING` in two phases:

   **Phase 1 (deletion request):**
   If a corresponding K8s Job exists, add usage if necessary as in Step 5, then delete it (`propagation_policy="Background"` also deletes Pods as a side effect).

   **Phase 2 (completion confirmation and cleanup):**
   In subsequent scan cycles, verify that no corresponding K8s Jobs exist on K8s for all `DELETING` jobs in the namespace. If all K8s Jobs have disappeared, execute the following in a **single transaction** per namespace:

   1. Take the namespace lock (see [database.md](database.md) §2).
   2. Delete the `DELETING` records for the namespace from the `jobs` table (`job_events` are deleted transitively via `ON DELETE CASCADE`).
   3. If no jobs remain in the namespace, reset `user_job_counters.next_id` to 1.

   (If the transaction crashes midway, everything is rolled back and retried in the next cycle.)

   **Conditions that keep submitted jobs from being deleted:** Submissions are rejected while there are `DELETING` jobs (see [api.md](api.md) §14), so normally there are no jobs in other states. However, if another Watcher finishes the cleanup after this Watcher has read the `DELETING` jobs, submissions are accepted and new jobs may exist. The Watcher is fixed at Replica 1, but the old and new Pods temporarily overlap during a deployment. For this reason, the Watcher does not rely on what it read earlier, and applies the following two conditions after taking the lock.

   - **Only `DELETING` jobs are deleted**: New jobs are not deleted
   - **`next_id` is not reset if any jobs remain**: This avoids job_id collisions with the remaining jobs. A warning is logged in this case

   (Since `propagation_policy="Background"` deletion completes asynchronously, Phase 2 must not be executed in the same cycle as Phase 1.)

7. Delete K8s Jobs whose `cjob.io/job-id` label has no corresponding DB record (orphan Jobs). Usage is not added because the information needed for it is not in the DB (see the constraint in Step 5).
8. Transition jobs that are DISPATCHED / RUNNING in the DB but whose corresponding K8s Job no longer exists to FAILED (set `last_error` to `"K8s Job not found (TTL expired or manually deleted)"` and `finished_at` to the current time). This provides automatic recovery when DB and K8s state diverge due to automatic K8s Job deletion via `ttlSecondsAfterFinished` or manual deletion.

   **Dispatcher grace period:** DISPATCHED jobs whose `dispatched_at` is newer than "cycle start time − `WATCHER_DISPATCH_GRACE_SEC`" are excluded from this check. The cycle start time (right after the K8s Job list is fetched) is used instead of the time this step runs, so that slow API calls in between do not shorten the grace period. When the Dispatcher creates a job immediately after the Watcher snapshots the K8s Job list at the start of a reconcile cycle, that cycle's list will not yet contain the newly-created Job; without this guard, freshly dispatched jobs would be incorrectly recorded as FAILED. The grace period is not applied to RUNNING jobs (once observed, their K8s Job will remain visible in subsequent cycles, so disappearance indicates a real deletion).

9. Terminate jobs whose execution time exceeded the time limit (time limit enforcement)

   The K8s Job's `activeDeadlineSeconds` is not used; instead the Watcher enforces the time limit measured from `started_at`. K8s measures from `.status.startTime`, which is fixed at the moment Kueue unsuspends the Job, so the time the Pod subsequently spends Pending while kube-scheduler waits for a node to free up would be counted against the time limit. To avoid this, the time at which execution actually began (`started_at`) is used as the origin.

   **Targets:** jobs with `status = 'RUNNING'` and `started_at IS NOT NULL` and `started_at + time_limit_seconds < NOW()`

   **Order of operations:** delete the K8s Job with `propagation_policy="Background"` (Pods are deleted along with it and terminate after SIGTERM plus the grace period), and update the DB **only after the deletion succeeds (including 404)**. Set `status` to `FAILED`, `last_error` to `"time limit exceeded"`, and `finished_at` to the current time; append `FAILED` to `job_events`; and increment `cjob_jobs_completed_total{status="failed"}`. Usage (`namespace_daily_usage`) is not added, because it was already recorded on the RUNNING transition.

   A failed deletion is handled according to its cause:

   - **API error (except 404)**: it may be specific to one Job, so only that job is left to the next cycle and processing continues
   - **Connection error**: the cycle ends there. The updates made so far are already committed and are not rolled back. The remaining processing is done in the next cycle

   The remaining processing is not continued because trying deletions one by one against an unreachable API server could exceed the liveness probe threshold, and because the DB must not be updated from a K8s Job list that became stale while waiting.

   The connect timeout for a deletion is 3 seconds. The client retries up to 3 times, so the cycle ends in about 12 seconds when the API server is unreachable. No read timeout is set. If a deletion were treated as failed just because the response is slow, even though the API server accepted it, Step 8 of the next cycle would mark the job `FAILED` as "K8s Job not found".

   This handling applies to every step that deletes a K8s Job.

   Deletion comes first because in the reverse order a failed deletion would leave the K8s Job alive, and if that job then ran to completion Step 4 would overwrite the DB with `SUCCEEDED` (the terminal-state regression guard only blocks transitions to RUNNING). With deletion first, a job whose deletion failed stays RUNNING and is retried on the next cycle.

   If the Watcher crashes after a successful deletion but before the DB commit, the next cycle's Step 8 picks the job up and `last_error` becomes `"K8s Job not found (TTL expired or manually deleted)"`. The window is only the short time between receiving the deletion response and the commit that immediately follows, and the final state (FAILED) is correct, so this is acceptable.

   **Execution position:** run after all of Step 4's status synchronization is complete, and before Step 8's disappearance check. Running it after Step 4 avoids deleting jobs that naturally transitioned to SUCCEEDED / FAILED in the same cycle. Running it before Step 8 keeps the jobs it just marked FAILED from being picked up twice.

   **Expected constraints:**

   - Detection granularity equals the scan cycle interval (`DISPATCH_BUDGET_CHECK_INTERVAL_SEC`, default 10 seconds). This is a negligible error relative to a 24-hour time limit
   - If the Watcher is stopped for a long period, jobs past their time limit keep running. The liveness probe automatically recovers a stalled loop, but a crash loop is not recovered. The impact is limited to resource occupation; no data loss occurs
   - If the deletion of a particular K8s Job results in a connection error every time, the cycle ends there and the processing after it does not progress
   - If the API server stays reachable but does not respond, or responds very slowly, the liveness probe restarts the Watcher in the middle of the cycle. The updates made so far are already committed, but the remaining processing does not progress. If the K8s Job whose deletion response was being awaited has been deleted, Step 8 of the next cycle marks its job `FAILED`
   - `started_at` is the time the Watcher observed RUNNING, which lags the container's actual start time by at most one scan cycle. For a sweep whose first task could not be observed while running, it is the time the end of the task was observed, so it lags further by the time until that end is reflected in the K8s Job. Both work in the user's favor, so they are acceptable
   - K8s Jobs created before this change keep running with their `activeDeadlineSeconds`, so jobs already running at rollout time retain the old behavior (see [migration](../migration.md))

10. Requeue jobs stalled in `DISPATCHED` back to `QUEUED` (guard for unschedulable jobs). Jobs whose containers keep failing to start are transitioned to `FAILED` instead of being requeued

    cjob does not set `activeDeadlineSeconds` on K8s Jobs (Step 9), so there is no mechanism to terminate a job pinned in `DISPATCHED` because it cannot be placed on any node. Left alone, such a job occupies ClusterQueue quota and namespace ResourceQuota indefinitely, blocking admission of other users' jobs. The Dispatcher's per-node bin-packing pre-check ([dispatcher.md](dispatcher.md) §2.6) lowers the probability of a stall, but stalls remain possible because the provisional placement differs from the nodes assigned by Kueue and because `node_resources` is synced with a delay (§2.6.5). This step is the last line of defence.

    **Targets:** jobs satisfying all of the following

    - `status = 'DISPATCHED'`
    - `dispatched_at IS NOT NULL` and `dispatched_at + WATCHER_DISPATCH_TIMEOUT_SEC < NOW()`
    - a corresponding K8s Job exists in the K8s Job list fetched this cycle
    - not excluded by image pull failure detection (Step 11)
    - has not started running (see "Excluding jobs that have started running" below)

    Restricting to jobs whose K8s Job exists is required because a job whose K8s Job has disappeared falls under Step 8 (FAILED transition); requeueing it here would disable that self-healing path.

    **The decision that a job is unschedulable is based purely on elapsed time.** Pod `status.conditions` (`PodScheduled=False` / reason `Unschedulable`) is not inspected. Pod state is used only to exclude jobs that are failing to pull their image (that information is received from Step 11), to exclude jobs that have started running, and to identify jobs whose containers keep failing to start. The decision is based purely on elapsed time for the following reasons.

    - Stalls where Kueue has not admitted the job (no Pod exists yet) are rescued through the same path. For a last line of defence, catching stalls regardless of cause is more robust
    - A requeue is a harmless operation that never loses the job, so the accuracy requirement on the decision is low. Setting the threshold long enough avoids catching legitimate startup delays such as slow image pulls or PVC attach waits

    **Excluding jobs that have started running:** if a job starts after the Watcher fetches the K8s Job list, its DB status is still `DISPATCHED`. Requeueing it would delete a job that is running or has just finished, run it again from the beginning, and add usage twice. Therefore, Pods are checked before the deletion, and a job that meets the "has-run check" in Step 2 is not requeued in this cycle. It is reflected in the DB as `RUNNING` or finished in a later cycle.

    A sweep in which only some tasks have finished and the remaining Pods are not placed is not requeued either. Such a sweep becomes `RUNNING` in Step 4 and waits for the remaining Pods to be placed until its time limit (Step 9) (§4.3).

    Expected constraint: a job whose Pod has run and remains on a stopped node may stay `DISPATCHED` until the Pod is deleted. It can be cancelled with `cjob cancel`.

    **Jobs whose containers keep failing to start:** when the image has no `/bin/bash`, for example, the container fails to start in every task. A sweep with many tasks can reach the threshold before all its tasks finish failing. Requeueing does not resolve this and only starts the sweep over from the beginning, including the tasks that already failed, so a job that satisfies all of the following is transitioned to `FAILED` instead of being requeued.

    - There is at least one Pod that failed to start (the second row of the table of Pods confirmed as never started in Step 2). As in "Recording the reason for a startup failure" in Step 2, Pods being deleted are not counted
    - There is no Pod rejected by its node (the first row of the same table). A retry may resolve a rejection, so the job is requeued if there is even one

    Jobs with a Pod that may have run have already been excluded before this decision by "Excluding jobs that have started running" above. In a job that satisfies both conditions, therefore, every finished Pod failed to start. The job becomes `FAILED` even if some Pods are still waiting for placement.

    A startup failure can also be caused by a temporary node problem. The job still becomes `FAILED` because a regular job also becomes `FAILED` after a single startup failure. The decision is not made before the threshold because, once all tasks finish failing, Step 4 transitions the job to `FAILED`.

    The processing for the transition to `FAILED` is as follows. The order of the K8s Job deletion and the DB update is the same as for a requeue.

    - Set `status` to `FAILED` and `finished_at` to the current time, append `FAILED` to `job_events`, and increment `cjob_jobs_completed_total{status="failed"}`
    - Set `last_error` to the reason for the startup failure (see "Recording the reason for a startup failure" in Step 2)
    - Leave `unschedulable_count` and `retry_after` unchanged

    **Deferral on cycles where fetching Pods failed:** for a job whose Pods could not be fetched in Step 11, it is unknown whether the job is failing to pull its image or has not been placed. To avoid requeueing the former because of a temporary API error, the requeue is deferred until the time elapsed since `dispatched_at` reaches `WATCHER_DISPATCH_TIMEOUT_SEC + WATCHER_IMAGE_PULL_TIMEOUT_SEC` (default 40 minutes). A job placed within `WATCHER_DISPATCH_TIMEOUT_SEC` reaches the Step 11 threshold by this time at the latest. The limit exists so that this step still works when fetching keeps failing (e.g. a 403 caused by an RBAC misconfiguration). A job whose `status.active` is 0 is known to have no Pod, so its requeue is not deferred.

    **Processing order:** as in Step 9, the K8s Job is deleted with `propagation_policy="Background"` and the DB is updated **only after the deletion is confirmed to have succeeded (404 included)**. A job whose deletion fails stays `DISPATCHED` and is retried on the next cycle. The reverse order would let a surviving K8s Job transition to `RUNNING` / `SUCCEEDED` afterwards, so a job that was supposed to be back in `QUEUED` would run twice.

    **DB update content for a requeue:**

    - Roll `status` back to `QUEUED`
    - Increment `unschedulable_count` by 1 (see [database.md](database.md) §1)
    - Set `retry_after` to `NOW() + min(WATCHER_DISPATCH_TIMEOUT_SEC × 2^(unschedulable_count - 1), WATCHER_DISPATCH_BACKOFF_MAX_SEC)` (exponential backoff)
    - Append `UNSCHEDULABLE` to `job_events` (with the wait time and requeue count in `payload_json`, see [database.md](database.md) §3.1)
    - Increment `cjob_jobs_unschedulable_requeued_total`

    `retry_count` is not incremented. A stall stems from a lack of free capacity on the cluster side rather than a failure of the job itself, so it must not consume the `DISPATCH_MAX_RETRIES` retry budget (the same reasoning as `DEFERRED` for ResourceQuota races, see [dispatcher.md](dispatcher.md) §2.5). `k8s_job_name` / `dispatched_at` are left as they are (the Dispatcher overwrites them on re-dispatch).

    **Usage:** usage (`namespace_daily_usage`) is not added for either a requeue or a transition to `FAILED`, because a job judged to have run is not targeted.

    **Suppressing infinite loops:** a requeued job becomes a target of the Dispatcher's candidate query on the next cycle, but `retry_after` excludes it from the candidates while the backoff is in effect ([dispatcher.md](dispatcher.md) §1.2). In structural cases where the per-node bin-packing pre-check keeps judging nodes as free (occupation by non-cjob Pods, PVC node affinity, max-pods, etc.), the job enters a dispatch → timeout → requeue loop, but because the backoff grows exponentially the waste of cycles and resources decays, converging on "wait until the cluster frees up" behavior. The job lives on as `QUEUED`, so it is never abandoned and lost.

    **Why no new state is added:** a dedicated state (e.g. `BLOCKED`) or a transition to `HELD` are alternatives, but both move in the direction of "stopping the job", which is out of proportion with the cause residing on the cluster side. `QUEUED` + `retry_after` has no ripple effect on the Dispatcher / CLI / cjobctl / Grafana and requires no follow-up in every layer that enumerates statuses. If operations reveal that jobs waiting in backoff actually accumulate and need dedicated visualization, this can be reconsidered then.

    **Execution position:** run after Step 9 and before Step 8's disappearance check. Running before Step 8 keeps the jobs this step moved to `QUEUED` out of Step 8's `DISPATCHED` reconciliation.

    **Expected constraints:**

    - Detection granularity is the scan cycle interval (`DISPATCH_BUDGET_CHECK_INTERVAL_SEC`, default 10 seconds), a negligible error against a 30-minute threshold
    - Jobs whose image pull (slow, not failing) or PVC attach takes longer than the threshold are requeued. A requeue never loses the job, and the image layer cache remains on the node, so re-dispatch is fast. The backoff wait is still incurred
    - `WATCHER_DISPATCH_TIMEOUT_SEC` must be set well above the gap filling stall threshold (`GAP_FILLING_STALL_THRESHOLD_SEC`, default 300 seconds), so gap filling has time to attempt its own rescue (starting a large job through time-direction gap filling) before this last line of defence fires
    - If a sweep starts right before the threshold is reached, its first task fails to start because of a temporary node problem, and the threshold is reached before another task starts, the sweep becomes `FAILED` even though it is healthy. The sweep becomes `RUNNING` once even one task starts, so this window is very short. It is accepted because a minimum number of failed tasks would not distinguish this case either: failures continue on a faulty node

11. Transition jobs whose image cannot be pulled to `FAILED` (image pull failure detection)

    When a job specifies a nonexistent tag or a malformed image name, its Pod stays `Pending` without being able to start the container. The K8s Job gets no Complete / Failed condition, so the decision in Step 2 cannot detect this. If left to the stall guard (Step 10), a job that will never recover by waiting repeats requeue and re-dispatch. This step inspects the Pod state and settles these jobs as `FAILED` before the stall guard runs.

    **Targets:** jobs with `status = 'DISPATCHED'` whose K8s Job has `status.active > 0` and `status.ready == 0` (including unset). Jobs waiting for Kueue to admit them have `active` 0 and no Pod, so they are not targeted. `RUNNING` jobs are not targeted either and are left to time-limit enforcement (Step 9). If even one Pod is running, the image name is correct, and an image pull failure on some nodes should not stop the entire sweep. A sweep in which a task that ran has finished is not targeted either, because it becomes `RUNNING` in Step 4.

    If a Pod starts running between fetching the K8s Job list and fetching the Pods, `status.ready` in the list is still 0. Therefore, a job that has a fetched Pod whose `Ready` condition is True (excluding Pods being deleted) is removed from the targets, and is also excluded from the stall guard for this cycle. It becomes `RUNNING` in the status sync of the next cycle.

    **Decision:** fetch the Pods of the target jobs (§5.4) and inspect `status.containerStatuses[].state.waiting.reason`.

    | reason | Decision |
    |---|---|
    | `InvalidImageName` | `FAILED` as soon as it is detected. The image name is malformed, and waiting does not resolve it |
    | `ErrImagePull` / `ImagePullBackOff` / `RegistryUnavailable` / `SignatureValidationFailed` | `FAILED` if at least `WATCHER_IMAGE_PULL_TIMEOUT_SEC` (default 600 seconds) has elapsed since the Pod was placed on a node. These also occur during temporary registry failures, so failing immediately would also fail jobs that would run after a wait |

    `RegistryUnavailable` and `SignatureValidationFailed` are reasons that kubelet sets instead of `ErrImagePull` depending on the type of error the container runtime returns. While waiting for the next attempt, the reason is `ImagePullBackOff` in every case.

    - Elapsed time is measured from `lastTransitionTime` of the Pod's `PodScheduled` condition (`status: True`). The waiting reason carries no timestamp, but this time can be read directly from the Pod, so no DB column is needed to store the detection time
    - For a job with multiple Pods, such as a sweep, the entire job becomes `FAILED` as soon as any one Pod satisfies the condition. All Pods of the same sweep use the same image, so if the image name is wrong, every Pod fails
    - Pods being deleted (`metadata.deletionTimestamp` is set) are not inspected. A Pod whose deletion cannot complete, for example due to a node failure, keeps the state it had when it failed. Inspecting it could cause the whole job to be wrongly marked `FAILED` even while another task of the sweep is pulling the image normally
    - Only Pods of the current K8s Job are inspected (§5.4). Even if a Pod of an earlier K8s Job with the same name is still being deleted, it does not affect the judgment of the new job

    **Processing order:** as in Step 9, the K8s Job is deleted with `propagation_policy="Background"` and the DB is updated **only after the deletion is confirmed to have succeeded (404 included)**. A job whose deletion fails stays `DISPATCHED` and is retried on the next cycle.

    **DB update content:**

    - Set `status` to `FAILED` and `finished_at` to the current time
    - Set `last_error` to the image name and reason (e.g. `"image pull failed: ErrImagePull (image: your-registry/cjob-cuda:9.9.9)"`)
    - Append `FAILED` to `job_events`
    - Increment `cjob_jobs_completed_total{status="failed"}`

    **Usage:** usage (`namespace_daily_usage`) is not added if the job never ran. However, it is added for a sweep that meets the "has-run check" in Step 2. This is because, if this step processes the sweep before the start or end of a task is reflected in the K8s Job, its status is still `DISPATCHED` even though a task has run.

    **Relationship with the stall guard:** this step measures from the `PodScheduled` time, while the stall guard measures from `dispatched_at`. If the wait for Kueue admission and for a free node is long, the stall guard would therefore fire before this step's threshold is reached, and the elapsed time would restart from zero on every re-dispatch. To prevent this, the following jobs are excluded from the stall guard.

    - Jobs that are failing to pull their image but have not reached the threshold. They either become `RUNNING` when the pull succeeds or `FAILED` when the threshold is reached, so they never remain `DISPATCHED`. A Pod whose `PodScheduled` time cannot be obtained cannot be checked against the threshold, so it is not grounds for exclusion
    - Jobs that satisfied the condition for `FAILED` but whose K8s Job deletion failed. Without the exclusion, the stall guard could requeue them to `QUEUED` in the same cycle

    Jobs with no Pod yet and jobs whose Pod has not been placed remain targets of the stall guard. Because of this exclusion, `WATCHER_IMAGE_PULL_TIMEOUT_SEC` does not need to be shorter than `WATCHER_DISPATCH_TIMEOUT_SEC`.

    For jobs in a namespace whose Pods could not be fetched, this step does nothing and the stall guard defers the requeue (Step 10).

    **Disabling:** setting `WATCHER_IMAGE_PULL_TIMEOUT_SEC` to 0 or less disables detection for every reason except `InvalidImageName`. In that case, neither the exclusion from the stall guard nor the deferral of the requeue applies (otherwise the jobs would remain `DISPATCHED`). `InvalidImageName` always becomes `FAILED` as soon as it is detected, regardless of this setting.

    **Execution position:** run after Step 9 and before Step 10. Running after Step 4 keeps jobs that transitioned to `RUNNING` or a terminal state in this cycle out of the targets.

    **Expected constraints:**

    - What is measured is the time since placement, not how long the pull has been failing. If the pull fails after a PVC attach that took longer than the threshold, or after the pull of a large image ran longer than the threshold, the job becomes `FAILED` on a single detection even if the failure is temporary
    - If the pull failure of another Pod reaches the threshold before the end of a sweep's first task is reflected in the K8s Job, the entire sweep becomes `FAILED` even if the image name is correct. This is accepted because the window is very short
    - If the Watcher crashes or the commit fails after the K8s Job is deleted but before the DB commit, Step 8 of the next cycle marks the job `FAILED`. In that case, `last_error` does not retain the image name and reason, and usage is not added for a sweep whose tasks have run. This is accepted because it is rare (same as Step 9)

**Relationship between the stall guard and gap filling:**

When this step requeues a stalled job to `QUEUED`, the job drops out of the Dispatcher's stall detection (`status = 'DISPATCHED'` with `dispatched_at` older than the threshold). Left as is, gap filling would not fire while the backoff is in effect, and small jobs in the same `(namespace, flavor)` would keep overtaking the large job (a regression of the starvation countermeasure). To prevent this, the Dispatcher's stall detection also treats jobs requeued by this step and waiting out their backoff (`status = 'QUEUED'` and `unschedulable_count > 0` and `retry_after > NOW()`) as stalled jobs (see [dispatcher.md](dispatcher.md) §2.4.2)

**Relationship between the grace period and scan cycle interval:**

`WATCHER_DISPATCH_GRACE_SEC` must be set to at least twice the Watcher's scan cycle interval (`DISPATCH_BUDGET_CHECK_INTERVAL_SEC`). This ensures that a K8s Job created by the Dispatcher mid-cycle is guaranteed to appear in the next cycle's K8s Job list. The current settings (grace 30 seconds vs cycle interval 10 seconds) provide a 3x safety margin.

**Relationship between `ttlSecondsAfterFinished` and Watcher downtime:**

If a K8s Job that completed while the Watcher was stopped is deleted by the TTL before the first list retrieval after recovery, Step 8 records the successfully completed job as FAILED. To avoid this, the following relationship must be maintained.

```
TTL > maximum liveness detection time + Pod restart time + processing time of one cycle

maximum liveness detection time = threshold + periodSeconds × failureThreshold
```

The values under the current settings are as follows (see [deployment.md](../deployment.md) §13.5 for the probe parameters).

| Item | Value |
|---|---|
| TTL (`TTL_SECONDS_AFTER_FINISHED`) | 300 seconds |
| Maximum liveness detection time | 120 + 10 × 3 = 150 seconds |
| Pod restart time (estimate, including the 30-second termination grace period) | 60–120 seconds |
| Headroom (before subtracting the processing time of one cycle) | 300 − 150 − 60–120 = 30–90 seconds |

The processing time of one cycle (excluding the wait between cycles) is included because jobs that complete after the last cycle before the stoppage retrieved its list, but before it touched the file, are also not detected until after recovery.

When changing the TTL, the probe parameters, or `DISPATCH_BUDGET_CHECK_INTERVAL_SEC`, maintain this relationship.

**Residual risk:** If the time from the Watcher stopping until its recovery exceeds the TTL, jobs that completed in the meantime may be recorded as FAILED even though they completed successfully. This can happen when a restart takes longer than expected (node failure, slow image pull, crash loop, etc.). Extending the TTL would increase the headroom, but completed K8s Jobs would also remain longer, so the TTL is kept at 300 seconds to reduce cluster resource usage, and this risk is accepted

**Conflicts between job updates and cancels:**

Between the time the Watcher reads a job's row and the time it updates it, the Submit API or `cjobctl` may change the job to `CANCELLED` or `DELETING`, or delete the row. If the Watcher overwrote such a change, a cancelled job could keep running or be executed again. To prevent this, all updates in Steps 4–6 and 8–11, and of sweep progress (§4.1), follow these rules.

- **Conditional update**: use `UPDATE jobs ... WHERE namespace = ... AND job_id = ... AND status = <status as read>`, so that a job whose state changed after it was read is not updated
- **Accompanying records**: usage (`namespace_daily_usage`) and `job_events` are recorded in the same transaction, and only when the update took effect. Prometheus counters are incremented after the commit
- **One commit per job**: commit after every update, because a PostgreSQL `UPDATE`, even a conditional one, holds the row lock until the commit. With a single commit at the end of the cycle, `cjob cancel` for an updated job would have to wait until the remaining K8s API calls finish. Keeping several rows locked could also cause a deadlock with a bulk cancel. The commit is also done when no row was updated, because a lock may remain in that case too
- **No K8s API calls while holding a lock**: Pod fetches and K8s Job deletions are finished before the `UPDATE`

When no row was updated, the transition is aborted and the job is not handled in the later steps of that cycle either. What follows is shown below; no additional processing is needed.

| Aborted step | What follows |
|---|---|
| Step 4 | Step 5 or 6 of the next cycle deletes the K8s Job. If the row was deleted, Step 7 deletes it as an orphan Job |
| Steps 5, 6 | The K8s Job is left without being deleted. Step 5 or 6 of the next cycle repeats the check and deletes it. If the row was deleted, Step 7 deletes it as an orphan Job |
| Step 8 | The K8s Job no longer exists |
| Steps 9, 10, 11 | The K8s Job has already been deleted. Only a cancel and `cjobctl system stop` change the targeted `RUNNING` / `DISPATCHED` jobs from outside the Watcher, and both are operations that delete the K8s Job, so the state is the same. However, usage is not added for a job that Step 10 or 11 judged to have run. This is accepted because it is limited to the short time between the K8s Job deletion and the update |

Step 4 also targets `DISPATCHING` jobs, so it is aborted as well when the Dispatcher has changed the job to `DISPATCHED`. In that case, Step 4 of the next cycle synchronizes it again.

**Terminal state regression guard:**

In Step 4's DB state update, jobs whose DB status is already `SUCCEEDED` or `FAILED` are not overwritten with `RUNNING`. Terminal states should never roll back to RUNNING in the normal flow; this defense-in-depth prevents inconsistent `finished_at` / `status` pairs in case Step 8's race (or similar) produces such a condition. A warning is logged whenever the regression is blocked.

## 4. Sweep Job Monitoring

### 4.1 Index Tracking

On each polling cycle, retrieve `status.completedIndexes` / `status.failedIndexes` / `status.succeeded` / `status.failed` from the K8s API and update the corresponding DB columns.

```sql
UPDATE jobs
SET completed_indexes = :completed_indexes,
    failed_indexes = :failed_indexes,
    succeeded_count = :succeeded_count,
    failed_count = :failed_count
WHERE namespace = :namespace
  AND job_id = :job_id
  AND status = :status;   -- status as read (§3 "Conflicts between job updates and cancels")
```

If the state also transitions in the same cycle, both are combined into one `UPDATE`.

### 4.2 State Transition Determination

Follows the K8s Job's `status.conditions` (same logic as regular jobs). The final status is determined at the point where a `Complete` or `Failed` condition appears.

- When K8s returns `Complete`: **FAILED** if `failed_count > 0`, **SUCCEEDED** if `failed_count == 0`.
- When K8s returns `Failed`: **FAILED**. For a sweep in which some tasks failed, K8s returns `Failed` (with the reason `FailedIndexes`) after all tasks have finished.

Time limit excess is enforced by the Watcher rather than by K8s `activeDeadlineSeconds` (§3 Step 9). Sweep jobs are handled the same way as regular jobs: a single time limit applies to the whole Job, measured from `started_at` (the time the execution of the first task was observed, §4.3). It is a limit on the elapsed time from the start of the first task until all tasks finish, and includes the time the remaining tasks wait for a free node.

This ensures that sweeps with partially failed tasks are always treated as FAILED.

### 4.3 Transition to RUNNING

The DB is updated to RUNNING when either of the following is observed. `started_at` and `node_name` are recorded and usage is added, same as for regular jobs.

- **A Pod is running**: K8s Job's `status.active >= 1` and `status.ready >= 1` (same criterion as §3)
- **A task that ran has finished**: K8s Job's `status.succeeded` or `status.failed` is 1 or more, and the job meets the "has-run check" in §3 Step 2

The second condition exists for sweeps made up of very short tasks. If each task finishes before the next scan, no scan may ever observe `status.ready` at 1 or more. If the sweep stayed `DISPATCHED`, the time limit would not apply, and the stall guard (§3 Step 10) would requeue a sweep in progress and run it again from the beginning, including the tasks that already completed.

`status.failed` being 1 or more is not sufficient on its own, because it also counts failures in which no container started, such as Pods rejected by the node. The "has-run check" excludes them so that the time limit does not start and usage is not added while nothing has run. When it cannot be confirmed that the tasks never started, for example because fetching Pods failed, the sweep is treated as having run and transitions.

**When the remaining Pods are not placed:** Kueue's Topology Aware Scheduling reserves the slots for the sweep's parallelism until the sweep finishes ([kueue.md](kueue.md) §1.4). Other jobs do not take these slots, but the remaining Pods wait to be placed if an assigned node has stopped or been cordoned, or if non-cjob Pods have used the slots. Such a sweep also becomes `RUNNING` if some of its tasks have finished. It is no longer a target of the stall guard, so if the Pods are never placed, it waits until its time limit and becomes `FAILED` (`time limit exceeded`), occupying ClusterQueue quota and the namespace's ResourceQuota in the meantime. It is not requeued because the time limit is treated as a limit from the start of the first task until all tasks finish (§4.2). Requeueing would run the completed tasks again and restart the measurement.

**Expected constraints:**

- A Pod deleted before its container starts (e.g. by a node drain) is also counted in `status.failed`. It cannot be confirmed as never started, so the sweep becomes `RUNNING` even if nothing has run. If the image name is also wrong, the sweep is no longer a target of image pull failure detection (§3 Step 11) and waits until its time limit. This is accepted because it is limited to cases that coincide with a deletion before startup
- If fetching Pods fails for a sweep that has only never-started failures, the sweep becomes `RUNNING` even if the failure is temporary, and does not go back when the fetch succeeds in the next cycle. This is accepted to give priority to not letting sweeps that ran escape the addition of usage
- A `RUNNING` sweep is not treated as a stalled job for gap filling even if its remaining Pods are not placed (see [dispatcher.md](dispatcher.md) §2.4.7)

### 4.3.1 Recording node_name

`node_name` is a cumulative list of all node names used throughout the job's execution lifetime. In the DB, it is stored as comma-separated TEXT (e.g. `"node-1,node-2"`). For regular jobs, there is only one Pod, so the result is effectively a single node name, and no branching from sweep jobs is needed.

**Recording trigger conditions:**

1. **On RUNNING transition**: Fetch all Pods of the Job with `CoreV1Api().list_namespaced_pod()` and merge each Pod's `spec.nodeName` into `node_name`.
2. **On sweep `succeeded_count` / `failed_count` change**: Fetch the Pod list, and if there are new node names, add them to `node_name`. By calling the API only when the counters change, rather than every cycle, additional load on K8s API (etcd) is minimized.
3. **When `node_name` is not recorded**: For jobs whose status, after applying this cycle's state transition, is `RUNNING` / `SUCCEEDED` / `FAILED` and whose `node_name` is NULL, fetching is attempted every cycle until it is recorded, as long as the K8s Job exists. This covers jobs that transitioned directly to SUCCEEDED/FAILED without going through RUNNING, and jobs whose Pod fetch failed in an earlier cycle (Pods of finished jobs remain until `ttlSecondsAfterFinished`).

An append-only recording approach is adopted, so once recorded, node names are never removed. If a Pod starts, completes, and is deleted within a time shorter than the reconcile interval, its node name may be missed.

**When fetching Pods fails:** The state and the sweep progress are updated without recording `node_name`. If the update waited for a successful fetch, the state would stop being updated while failures continue (such as a 403 caused by an RBAC misconfiguration), and time-limit enforcement (§3 Step 9), which targets `RUNNING`, would not work either. On the other hand, the `node_name` of `RUNNING` jobs is used by the Dispatcher to calculate per-node remaining capacity (see [dispatcher.md](dispatcher.md) §2.6), so the period in which it is NULL must be kept short. For this reason, condition 3 fetches it again from the next cycle. The API calls share the cache in §5.4, so there is at most one call per namespace per cycle regardless of the number of affected jobs.

**Expected Constraints:**

- Fetching again for finished jobs is limited to the time until the K8s Job is deleted by `ttlSecondsAfterFinished`. If the fetch does not succeed by then, `node_name` remains NULL
- If only the Pods of a finished job have been deleted first, `node_name` cannot be recorded, and the fetch is repeated every cycle until the K8s Job is deleted
- If a fetch fails after some nodes of a sweep have been recorded, it is not retried because `node_name` is not NULL. The missing node names are filled in the next time `succeeded_count` / `failed_count` changes. If the fetch fails at the last change, they remain missing

### 4.4 Resource Usage Addition

On RUNNING transition, add `time_limit_seconds × resource_amount × parallelism`. This reflects the maximum concurrent resource usage, ensuring sweep jobs are appropriately weighted in DRF fairness calculations. For the conditions under which usage is added when RUNNING was not observed, see [database.md](database.md) §5.2. The calculation is the same. If only some of the tasks never started, the full amount is added without reduction.

### 4.5 Handling on CANCELLED

Processed with the same flow as regular jobs. The `completed_indexes` / `failed_indexes` for partially completed tasks remain in the DB with the values updated in the last polling cycle. Usage is also handled in the same way as for regular jobs (see §3 Step 5).

## 5. Memory Usage Control

The Watcher's reconcile cycle and node_sync cycle retain K8s API responses and DB query results in memory. Memory consumption grows in proportion to the number of jobs and Pods, so OOMKilled events become likely at larger scales. The following strategies suppress peak memory.

### 5.1 K8s Job Fetch Pagination and Lightweight Representation

`BatchV1Api.list_job_for_all_namespaces()` supports pagination via the `limit` / `continue` parameters. The Watcher fetches pages with `WATCHER_K8S_LIST_PAGE_SIZE` (default 500) and extracts only the minimum fields required by reconcile into a lightweight dataclass (`LightK8sJob`) per page. Raw `V1Job` objects are released immediately after extraction so they can be garbage-collected on a per-page basis.

Fields held by `LightK8sJob`:
- `namespace`, `job_id` (extracted from `cjob.io/namespace` / `cjob.io/job-id` labels)
- `name` (`metadata.name`), `uid` (`metadata.uid`; used to match Pods, see §5.4)
- `conditions` (`status.conditions` converted to a tuple of `(type, status, reason)`)
- `active`, `ready`, `succeeded`, `failed`, `completed_indexes`, `failed_indexes`

`V1Job` information beyond the above (Pod template, full labels, annotations, etc.) is not referenced during reconcile, so it is discarded at the moment of conversion to the lightweight representation. This reduces memory per retained object to roughly 1/10.

During the reconcile cycle, the full list of lightweight representations and `k8s_map` is retained until cycle completion, so pagination alone has limited effect on peak reduction. Combined with the lightweight form, both the peak during API response parsing and the resident memory during the reconcile cycle are suppressed.

**Handling pagination as a whole-cycle failure:** If an `ApiException` occurs mid-page (including `continue` token expiration or transient API Server errors), the entire reconcile cycle is skipped (same as §3 Step 1). Continuing with a partial Job list would risk Step 8 wrongly transitioning healthy jobs to FAILED, so per-page failures are not tolerated.

### 5.2 DaemonSet Pod Fetch Pagination and Per-Page Aggregation

`CoreV1Api.list_pod_for_all_namespaces()` (used by node resource synchronization §1.1) is also paginated. The Watcher fetches pages using the same `WATCHER_K8S_LIST_PAGE_SIZE` and aggregates DaemonSet Pod CPU / memory requests per node from each page. Only the aggregated result is retained; raw Pod objects are discarded per page.

The K8s API does not support direct filtering by ownerReference, so DaemonSet Pods cannot be selected at the API level, but per-page aggregation-and-discard dramatically reduces peak memory compared to retaining the entire Pod list.

If an API call fails mid-page, the entire node_sync cycle is skipped and existing DB data is preserved (consistent with the existing error handling policy in §1.1).

### 5.3 Lightening DB Queries

DB reads during the reconcile cycle suppress resident memory by the following strategies.

- **Fetching DB Jobs corresponding to K8s Jobs**: Restrict to the set of keys `(namespace, job_id)` from `k8s_map` (`tuple_(Job.namespace, Job.job_id).in_(...)`). Compared to the prior approach of fetching all Jobs per namespace, this avoids loading Jobs such as HELD / QUEUED / CANCELLED that reconcile does not use.
- **Fetching DELETING jobs**: A namespace-wide fetch is retained because DELETING Phase 2 requires per-namespace cleanup determination (the number of DELETING jobs is typically small, so memory impact is minor).
- **Step 8 DISPATCHED / RUNNING reconciliation**: Only `(namespace, job_id, status)` is SELECTed. These values are enough for the conditional update of Jobs not present in `k8s_map`, so full rows are not loaded.
- **Step 10 DISPATCHED stall decision**: Targets are limited to DISPATCHED jobs whose K8s Job was observed, so the `(namespace, job_id) -> Job` map already loaded above is scanned directly. No dedicated DB query is issued.
- **Step 11 image pull failure detection**: As in Step 10, the already loaded map is scanned.
- **Fetching only the needed columns**: Jobs are loaded not as ORM objects but as rows with only the columns that reconcile uses. This avoids holding `env_json` and `command`, and the per-job commits (§3) do not invalidate the loaded values and cause them to be reloaded.

### 5.4 Per-Namespace Batching of Pod Fetches

`node_name` recording during reconcile, the never-started check, recording the reason for a startup failure, and the has-run check (§3 Step 2), the identification of jobs whose containers keep failing to start (§3 Step 10), and image pull failure detection (§3 Step 11) use Pod information fetched with `CoreV1Api.list_namespaced_pod()`. Calling it per Job with `label_selector=job-name=...` would result in N+1 API calls with respect to the number of Jobs, so the calls are consolidated into a per-namespace cache.

- The first time a Pod is needed for a namespace within the reconcile cycle, `list_namespaced_pod(namespace, label_selector="job-name")` is called once and a map from the K8s Job UID to a record holding the list of node names, the list of image pull failures (reason, image name, and `PodScheduled` time), whether there is a `Ready` Pod, the number of Pods confirmed as never started, whether there is a Pod rejected by its node, the reason a container failed to start (only one, excluding Pods being deleted), and whether there is a Pod that may have run is constructed. The raw Pod objects are discarded after construction.
- Pods are matched to K8s Jobs by UID, not by name. The `uid` of the entry with `controller: true` in the Pod's `metadata.ownerReferences` is compared with `metadata.uid` of the K8s Job. K8s Job names are reused when the stall guard causes a re-dispatch, and on submissions after `cjob reset` sets the job number back to 1. Pods of an earlier K8s Job remain during their termination grace period, so matching by name would treat the node names and states of the earlier Pods as those of the new job.
- Subsequent Jobs in the same namespace are resolved from the cache.
- The cache is discarded at the end of the cycle.

As a result, the number of API calls scales only with the number of namespaces, and at most one `V1PodList` is retained at a time. When fetching Pods fails (API errors and connection errors), reconcile continues. The failure itself is also cached, and the fetch is not retried in the same cycle. The connect timeout is 3 seconds. No read timeout is set, so that a slow list in a namespace with many Pods is not treated as a failure.

When a connection error occurs, Pods of namespaces not yet fetched in that cycle are not fetched either, and are treated as failed fetches. The client retries up to 3 times, so a single fetch takes about 12 seconds when the API server is unreachable, and repeating this for each namespace could exceed the liveness probe threshold. API errors (such as 403) return immediately and may be specific to one namespace, so fetching continues for the other namespaces. As a result, if fetching for a particular namespace causes a connection error every time, `node_name` recording and image pull failure detection do not progress for the namespaces after it (the same constraint as connection errors when deleting K8s Jobs, see §3 Step 9).

When a fetch fails, `node_name` recording treats the affected Job's node name as empty and fetches it again from the next cycle onward (see §4.3.1). The never-started check treats the job as unconfirmed, and usage is added. The has-run check uses only the K8s Job values. Image pull failure detection distinguishes this from "no Pod exists", and the stall guard defers the requeue (see §3 Step 10).

### 5.5 Configuration

| Setting | Default | Purpose |
|---|---|---|
| `WATCHER_K8S_LIST_PAGE_SIZE` | 500 | Page size for `list_job_for_all_namespaces()` and `list_pod_for_all_namespaces()`. Larger values reduce the number of pages and API round-trip costs, but increase the response size per page |
| `WATCHER_DISPATCH_GRACE_SEC` | 30 | Grace period (seconds) before Step 8 marks a DISPATCHED job as FAILED due to a missing K8s Job. Until this much time has elapsed since `dispatched_at`, a missing K8s Job does not trigger the FAILED transition. Guards against the race between the Dispatcher and the Watcher's reconcile cycle. Recommended: at least 2x `DISPATCH_BUDGET_CHECK_INTERVAL_SEC` |
| `WATCHER_DISPATCH_TIMEOUT_SEC` | 1800 (30 min) | Stall tolerance (seconds) before Step 10 requeues a DISPATCHED job to QUEUED. A job that does not reach RUNNING within this much time after `dispatched_at` is treated as unschedulable. A job whose containers keep failing to start transitions to FAILED instead of being requeued. Set it well above `GAP_FILLING_STALL_THRESHOLD_SEC` (default 300 seconds) |
| `WATCHER_DISPATCH_BACKOFF_MAX_SEC` | 7200 (2 hours) | Ceiling (seconds) for Step 10's exponential backoff. However many requeues occur, `retry_after` is never set further ahead than this |
| `WATCHER_IMAGE_PULL_TIMEOUT_SEC` | 600 (10 minutes) | Seconds until Step 11 transitions a job that is failing to pull its image to FAILED. Measured from when the Pod was placed on a node. 0 or less disables detection except for `InvalidImageName` |

These settings are registered as standard keys in the `cjob-config` ConfigMap and can be updated via `cjobctl config set <key> <value>` (see [cjobctl.md](cjobctl.md) §`cjobctl config set`). After updating, apply the change with `cjobctl system restart watcher`.
