> *This document was auto-translated from the [Japanese original](../docs/operations.md) by Claude and may contain errors. Refer to the original for the authoritative content.*

# Operations Guide

Administrative operations are performed using the `cjobctl` CLI. For setup, see [Build Instructions](build.md).

## 1. Checking DB State

### 1.1 Connecting to PostgreSQL

For ad-hoc queries, you can connect directly to PostgreSQL.

```bash
kubectl exec -it -n cjob-system postgres-0 -- psql -U cjob -d cjob
```

You can also execute directly using the `-c` option.

```bash
kubectl exec -it -n cjob-system postgres-0 -- psql -U cjob -d cjob -c "<SQL>"
```

### 1.2 Checking Job List

```bash
# Overview of all jobs
cjobctl jobs list

# Filter by namespace
cjobctl jobs list --namespace user-alice

# Filter by status
cjobctl jobs list --status RUNNING

# Detailed display of individual job
cjobctl jobs status --namespace user-alice --job-id 42

# Job count by namespace × status (pivot table)
cjobctl jobs summary
```

### 1.3 Checking Cumulative Resource Consumption

Displays daily consumption, 7-day window aggregation, and DRF dominant share all at once.

```bash
cjobctl usage list
```

### 1.4 Checking Job Counters

```bash
cjobctl jobs counters
```

### 1.5 Checking Stalled Jobs

Check jobs that have been in DISPATCHED state for an extended period (targets for gap filling).

```bash
cjobctl jobs stalled
```

A job that stays DISPATCHED beyond `WATCHER_DISPATCH_TIMEOUT_SEC` (default 1800 seconds = 30 minutes) is requeued to `QUEUED` by the Watcher's stall guard, which deletes its K8s Job first (see [watcher.md](architecture/watcher.md) §3 Step 10). Requeued jobs are no longer `status = 'DISPATCHED'`, so they do not appear in this command. Jobs waiting in the per-node bin-packing pre-check do not appear either, because they stay `QUEUED` (see [dispatcher.md](architecture/dispatcher.md) §2.6.7). Use the following to inspect stalled jobs that are waiting out their backoff.

- **Cluster-wide count**: the "Awaiting Placement (Backoff)" panel on the Grafana dashboard ([monitoring.md](architecture/monitoring.md) §3.2 Row 3)
- **Rate of requeues**: the Prometheus counter `cjob_jobs_unschedulable_requeued_total` (Watcher's `/metrics`)
- **Reason for an individual job**: `cjob status <job_id>` records `UNSCHEDULABLE` in `events` and shows the re-dispatch unlock time in `retry_after`

If "Awaiting Placement (Backoff)" is persistently non-zero, suspect a structural reason the per-node bin-packing pre-check keeps judging nodes as free (nodes occupied by non-cjob Pods, PVC node affinity, etc.; see [dispatcher.md](architecture/dispatcher.md) §2.6.5).

Jobs whose containers keep failing to start (e.g. a sweep whose image has no `/bin/bash`) are not requeued; the Watcher transitions them to FAILED when `WATCHER_DISPATCH_TIMEOUT_SEC` is reached (see [watcher.md](architecture/watcher.md) §3 Step 10). If all tasks finish failing before that, or for a regular job, the job becomes FAILED at that point. In every case, the cause can be checked in `last_error` of `cjob status <job_id>`.

Jobs whose image cannot be pulled are not requeued; the Watcher transitions them to FAILED (see [watcher.md](architecture/watcher.md) §3 Step 11). The cause can be checked in `last_error` of `cjob status <job_id>`. To avoid many jobs becoming FAILED during a registry failure, extend `WATCHER_IMAGE_PULL_TIMEOUT_SEC` (default 600 seconds = 10 minutes).

### 1.6 Remaining Time for RUNNING Jobs

```bash
cjobctl jobs remaining
```

### 1.7 Checking Cluster Resource Totals

Check resource information automatically obtained from K8s nodes by the Watcher.

```bash
cjobctl cluster resources
```

The following 4 sections are displayed:

- **Node Resources**: Per-node allocatable (CPU / Memory / GPU) and last update time
- **Cluster Totals**: Total across all nodes (reference value). The Dispatcher's DRF normalization uses per-flavor capacity, so it does not use this value
- **Per-Flavor Totals**: Totals and DRF Weight per flavor. These are the values used by the validation of `cjobctl cluster set-quota` (§1.9); CPU is summed after flooring each node to integer cores
- **Per-Flavor Max Node Allocatable**: Maximum node allocatable value per flavor. For Submit API resource excess rejection, the effective upper limit is `min(max node allocatable, nominalQuota)` combined with nominalQuota

Node additions and removals are automatically reflected by the Watcher at `NODE_RESOURCE_SYNC_INTERVAL_SEC` (default 300 seconds) intervals. No manual updates are needed.

If the table is empty, it indicates the Watcher has not started or no target nodes exist. Verify that compute nodes have the `cjob.io/flavor=<flavor-name>` label (see [deployment.md](deployment.md) §16).

### 1.8 Checking ClusterQueue nominalQuota

Displays the current nominalQuota set on the Kueue ClusterQueue per ResourceFlavor.

```bash
cjobctl cluster show-quota
```

### 1.9 Updating ClusterQueue nominalQuota

Specify the target ResourceFlavor with `--flavor` (required). Specify resources to update with `--cpu`, `--memory`, `--gpu` (at least one required).

```bash
# Update CPU and memory for cpu
cjobctl cluster set-quota --flavor cpu --cpu 256 --memory 1000Gi

# Update only CPU for cpu (memory retains current value)
cjobctl cluster set-quota --flavor cpu --cpu 128

# Update GPU for gpu
cjobctl cluster set-quota --flavor gpu --gpu 4

# Update CPU, memory, and GPU for gpu at once
cjobctl cluster set-quota --flavor gpu --cpu 64 --memory 500Gi --gpu 4

# Remove GPU quota for cpu
cjobctl cluster set-quota --flavor cpu --gpu 0
```

Specified values are validated against the allocatable total from the `node_resources` table.

- **Exceeds allocatable** → Aborts with error. Specifying `--force` allows application with a warning (e.g., when pre-setting quota just before adding nodes)
- **Extremely small value** (less than 10% of allocatable) → Displays a warning but application is allowed

Post-update verification can also be done with:

```bash
kubectl get clusterqueue cjob-cluster-queue -o jsonpath='{range .spec.resourceGroups[*].flavors[*].resources[*]}name={.name} nominalQuota={.nominalQuota}{"\n"}{end}'
```

## 2. Checking Component Status

### 2.1 Pod Status

```bash
cjobctl system status
```

### 2.2 Checking Logs

```bash
# Dispatcher (default: last 50 lines)
cjobctl system logs dispatcher

# Specify number of lines
cjobctl system logs watcher --tail 100

# Submit API
cjobctl system logs submit-api
```

### 2.3 Checking and Modifying ConfigMap

```bash
# List current settings
cjobctl config show

# Change a setting
cjobctl config set DISPATCH_BATCH_SIZE 100

# Change a JSON value (read from file)
cjobctl config set RESOURCE_FLAVORS --from-file flavors.json

# Backup current ConfigMap as YAML
cjobctl config dump > cjob-config-backup.yaml

# Restore from backup
kubectl apply -f cjob-config-backup.yaml
```

`config set` displays a confirmation prompt (`[y/N]`) before making changes. Can be skipped with `--yes`. After update, the restart commands for affected components are displayed; follow them to execute `cjobctl system restart`.

## 3. Namespace Weight Management

Manage the fair sharing weight for each namespace. Namespaces with higher weight receive more resources fairly.

Namespaces without rows in the table are treated as having default weight = 1.

```bash
# Current weight list
cjobctl weight list

# Set weight for a specific namespace
cjobctl weight set user-alice 2

# Reset weight to default (1)
cjobctl weight reset user-alice
```

### Granting Exclusive Cluster Access to a Specific User

Based on K8s namespace labels (`cjob.io/user-namespace=true`), sets weight = 0 (dispatch prohibited) for all namespaces except the designated one.

```bash
# Grant exclusive access to user-alice
cjobctl weight exclusive user-alice

# Release exclusive access (reset all weights to default)
cjobctl weight reset --all
```

If a new namespace is created during exclusive access, re-run the exclusive command to set weight = 0 for the additions.

## 3.1 Flavor DRF Weight Management

Manage the DRF contribution weight (drf_weight) per flavor. Set larger values for precious resources like GPU and smaller values for lower-spec flavors.

Default is 1.0 (uniform across all flavors). If the `flavor_quotas` table has no rows, wait until the Watcher syncs from the ClusterQueue.

```bash
# Check current DRF weights (DRF Weight column in Per-Flavor Totals)
cjobctl cluster resources

# Set GPU flavor weight to 2.0
cjobctl cluster set-drf-weight gpu-a100 2.0

# Set lower-spec flavor weight to 0.5
cjobctl cluster set-drf-weight cpu-slow 0.5

# Reset to default (1.0)
cjobctl cluster set-drf-weight gpu-a100 1.0
```

## 4. Manual Reset of Cumulative Resource Consumption

```bash
# Reset for a specific namespace
cjobctl usage reset --namespace user-alice

# Reset for all namespaces
cjobctl usage reset --all
```

## 5. User Access Control

Job submission is controlled by the value of the namespace label `cjob.io/user-namespace`. This label is referenced by NetworkPolicy, and communication to the Submit API is blocked from namespaces where the label value is not `"true"`.

### 5.1 Checking User List

```bash
# List all user namespaces
cjobctl user list

# Show only enabled users
cjobctl user list --enabled

# Show only disabled users
cjobctl user list --disabled
```

### 5.2 Suspending User Access

```bash
# Disable a single namespace
cjobctl user disable --namespace user-bob

# Disable multiple namespaces at once
cjobctl user disable --namespace user-alice user-bob

# Cancel running jobs if necessary
cjobctl jobs cancel --namespace <namespace> --all
```

Even after disabling, jobs already in QUEUED / DISPATCHED / RUNNING state continue to run. HELD jobs do not run while the user is disabled, but they run if the user releases them after access is resumed. To completely stop them, cancel all active jobs in the namespace, including HELD jobs, with `cjobctl jobs cancel --namespace <namespace> --all`.

### 5.3 Resuming User Access

```bash
# Enable a single namespace
cjobctl user enable --namespace user-charlie

# Enable multiple namespaces at once
cjobctl user enable --namespace user-alice user-bob
```

## 6. Updating DB Schema

When adding new tables or columns during version upgrades. Can be executed idempotently using `CREATE TABLE IF NOT EXISTS` / `ADD COLUMN IF NOT EXISTS`.

```bash
cjobctl db migrate
```

## 7. Adding Compute Nodes to an Existing Flavor

### 7.1 Applying Labels and Taints to Nodes

Apply the following labels and taints to new nodes. The taint value must match `JOB_NODE_TAINT` in ConfigMap `cjob-config` (default: `role=computing:NoSchedule`).

```bash
kubectl label node <node-name> cjob.io/flavor=<flavor-name>
kubectl taint node <node-name> role=computing:NoSchedule
```

The label must match the `label_selector` of the corresponding flavor defined in `RESOURCE_FLAVORS` in ConfigMap `cjob-config`. All flavors use the common key `cjob.io/flavor` with the flavor name as the value.

```bash
# Check current settings (RESOURCE_FLAVORS, JOB_NODE_TAINT)
cjobctl config show
```

This label is referenced in the following 2 places:

| Reference | Purpose |
|---|---|
| Kueue ResourceFlavor (`nodeLabels`) | Schedule Job Pods only to labeled nodes |
| Watcher (`label_selector` in `RESOURCE_FLAVORS`) | Sync allocatable resources of labeled nodes to DB |

Taints prevent non-job Pods from being scheduled on compute nodes. The ConfigMap `JOB_NODE_TAINT`, Kueue ResourceFlavor `nodeTaints`, and node Taint must all have the same value. If `JOB_NODE_TAINT` is an empty string, no taint is applied. Even then, another method must guarantee that no Pods other than jobs and DaemonSets are placed on compute nodes (see [deployment.md](deployment.md) §16).

### 7.2 Verifying Resource Information Sync

The Watcher automatically detects nodes and updates the `node_resources` table at `NODE_RESOURCE_SYNC_INTERVAL_SEC` (default 300 seconds) intervals.

```bash
# Verify the node has been recognized
cjobctl cluster resources
```

### 7.3 Updating ClusterQueue nominalQuota

When cluster total resources increase due to node addition, update the ClusterQueue nominalQuota.

```bash
# Check current quota
cjobctl cluster show-quota

# Update to match new totals (specify flavor)
cjobctl cluster set-quota --flavor cpu --cpu <new-total> --memory <new-total>
```

Use `--force` if you want to set the quota before the Watcher sync completes.

```bash
cjobctl cluster set-quota --flavor cpu --cpu <new-total> --memory <new-total> --force
```

### 7.4 Stopping a Compute Node for Maintenance

Cordon the node to be maintained so that no new jobs are assigned to it.

```bash
kubectl cordon <node-name>
```

**Cordoning does not move already assigned sweeps to other nodes.** The Pods of subsequent tasks stay assigned to the cordoned node and wait to be placed (see [kueue.md](architecture/kueue.md) §1.4). The sweep may stay `RUNNING` and reach its time limit without its remaining tasks being run. Therefore, either confirm that the node is not running a sweep before cordoning it, or handle the sweep after cordoning in one of the following ways.

- Stop the node. After the node has been NotReady for 30 seconds or longer, Kueue looks for a replacement node and reassigns the subsequent Pods. Tasks that were running when the node stopped fail
- If the maintenance is short, restore the node with `kubectl uncordon <node-name>`. The Pods waiting to be placed then start

The following command shows the job Pods running on a node.

```bash
kubectl get pods -A -l kueue.x-k8s.io/podset --field-selector spec.nodeName=<node-name>,status.phase=Running
```

## 8. Adding a New Flavor

When adding nodes that don't belong to an existing flavor (different CPU architecture, different GPU model, etc.), a new flavor must be created.

### 8.1 Apply Labels and Taints to Nodes

```bash
kubectl label node <node-name> cjob.io/flavor=<flavor-name>
kubectl taint node <node-name> role=computing:NoSchedule
```

Compute nodes are dedicated to cjob and are not shared with other workloads. The taint can be omitted only when `JOB_NODE_TAINT` is an empty string (see [deployment.md](deployment.md) §16 for the conditions).

### 8.2 Create Kueue ResourceFlavor

```yaml
apiVersion: kueue.x-k8s.io/v1beta2
kind: ResourceFlavor
metadata:
  name: <flavor-name>         # Must match the flavor value in DB
spec:
  nodeLabels:
    cjob.io/flavor: "<flavor-name>"    # Must match the label applied in §8.1
  topologyName: cjob-topology       # Required (use the same Topology as the existing flavors)
  nodeTaints:               # Omit if JOB_NODE_TAINT is an empty string
    - key: "role"
      value: "computing"
      effect: "NoSchedule"
  tolerations:              # Omit if JOB_NODE_TAINT is an empty string
    - key: "role"
      operator: "Equal"
      value: "computing"
      effect: "NoSchedule"
```

When using taints, the ConfigMap `JOB_NODE_TAINT`, ResourceFlavor `nodeTaints`, and node taint must all have the same value.

Save the above YAML to a file and apply it.

```bash
kubectl apply -f <flavor-name>-resourceflavor.yaml
```

**If you proceed to §8.3 without setting `topologyName`, no jobs of the existing flavors are admitted either** (see [kueue.md](architecture/kueue.md) §1.4). Before §8.3, confirm that `TOPOLOGYNAME` has a value for every flavor.

```bash
kubectl get resourceflavors -o custom-columns=NAME:.metadata.name,TOPOLOGYNAME:.spec.topologyName
```

### 8.3 Add Flavor to ClusterQueue

```bash
kubectl edit clusterqueue cjob-cluster-queue
```

Add a new flavor entry to `spec.resourceGroups[0].flavors`. For flavors without GPU resources, set the `nvidia.com/gpu` nominalQuota to `"0"`.

### 8.4 Add Definition to ConfigMap `RESOURCE_FLAVORS`

```bash
cjobctl config set RESOURCE_FLAVORS --from-file flavors.json
```

Add the new flavor definition to the `RESOURCE_FLAVORS` JSON array. For flavors with GPU, specify `gpu_resource_name`. To run that flavor's jobs with an image different from the submitting Pod's, specify `image` (see section 8.4.1).

```json
[
  {"name": "cpu", "label_selector": "cjob.io/flavor=cpu"},
  {"name": "gpu", "label_selector": "cjob.io/flavor=gpu", "gpu_resource_name": "nvidia.com/gpu", "image": "your-registry/cjob-cuda:2.1.0"},
  {"name": "<new-flavor-name>", "label_selector": "cjob.io/flavor=<new-flavor-name>"}
]
```

`cjobctl config set` performs a structural check (required fields, unknown fields, duplicate `name`, `label_selector` form, consistency with `DEFAULT_FLAVOR`), so typos are detected before they are applied. For the list of checks, see "Schema Constraints for `RESOURCE_FLAVORS`" in [resources.md](architecture/resources.md).

#### 8.4.1 Checks When Setting a Flavor Default Image

For a flavor with `image` omitted, jobs run with the same image as the submitting User Pod (the existing behavior). When `image` is specified, jobs submitted to that flavor run with the specified image (except when the user specifies one explicitly with `cjob add --image`; see [api.md](architecture/api.md) section 2.2).

Before setting or changing `image`, always verify the following two points. **Neither can be detected by the structural check in `cjobctl config set`.**

1. **It matches the Kyverno allowed pattern** ([deployment.md](deployment.md) section 14)

   ```bash
   # Check the current allowed pattern
   kubectl get clusterpolicy restrict-job-image -o jsonpath='{.spec.rules[0].validate.pattern.spec.template.spec.containers[0].image}'
   ```

   Setting an image outside the allowed pattern means job submission to that flavor succeeds, but the job is rejected by admission at dispatch time and becomes FAILED. Since the administrator cannot notice this until a user reports it, verification before setting is important.

2. **It derives from the same base as the submitting Pod's image, with a matching Python version and installation path** ([prerequisites.md](architecture/prerequisites.md) section 2.1)

   The venv on the PVC is built in the submitting User Pod, and the `VIRTUAL_ENV` / `PATH` from submit time are reproduced in the Job Pod. If the bases differ, the venv breaks on the Job Pod side.

After setting, perform the restart in section 8.5 and confirm that the change is reflected in the IMAGE column of `cjob flavor list` and that jobs actually start.

### 8.5 Restart Components

```bash
cjobctl system restart submit-api
cjobctl system restart dispatcher
cjobctl system restart watcher
```

### 8.6 Verification

```bash
# Verify node sync (reflected in the next sync cycle)
cjobctl cluster resources

# Verify nominalQuota
cjobctl cluster show-quota

# Verify job submission
cjob add --flavor <flavor-name> -- echo hello
```

### 8.7 Recreating ResourceFlavors

The `spec` of a ResourceFlavor with `topologyName` cannot be changed. Recreate the ResourceFlavors of all flavors to make the following changes.

- **Changing the taint**: `JOB_NODE_TAINT` is shared by all flavors, so the ResourceFlavors and nodes of all flavors are changed together
- **Disabling Topology Aware Scheduling**: if some flavors lack `topologyName`, jobs of the remaining flavors are not admitted, so it is removed from all flavors

Node labels must match the flavor name (§8.1), so they are not changed in this procedure. To change a flavor name, add it as a new flavor.

During the work, no new jobs are admitted for any flavor. Running jobs continue.

1. Stop the Dispatcher and stop admission by Kueue

   ```bash
   kubectl scale deployment dispatcher -n cjob-system --replicas=0
   kubectl patch clusterqueue cjob-cluster-queue --type=merge -p '{"spec":{"stopPolicy":"Hold"}}'
   ```

   If only the Dispatcher is stopped, jobs that are already dispatched and waiting for admission by Kueue are admitted in the middle of the work. Do not specify `HoldAndDrain`, because it evicts running jobs

2. **Only when changing the taint**, wait until there are no running jobs

   ```bash
   cjobctl jobs list --status RUNNING
   ```

   Subsequent Pods of a running sweep only have the toleration for the old taint. If the node taint is changed first, those Pods are not placed and the sweep reaches its time limit

3. Save the flavor settings of the ClusterQueue

   ```bash
   kubectl get clusterqueue cjob-cluster-queue -o jsonpath='{.spec.resourceGroups}' > resource-groups.json
   cat resource-groups.json
   ```

   **Confirm that the `nominalQuota` of every flavor is shown before proceeding to step 4.** Running this step after step 4 overwrites the saved settings with empty content. When resuming interrupted work, use the file that is already saved

4. Remove all flavor references from the ClusterQueue

   ```bash
   kubectl patch clusterqueue cjob-cluster-queue --type=merge -p '{"spec":{"resourceGroups":[]}}'
   ```

   Deletion of a ResourceFlavor does not complete while a ClusterQueue references it. If only some flavors are removed, the Watcher deletes their rows from `flavor_quotas`, and the configured `drf_weight` (§3.1) is lost. If all flavors are removed, the Watcher skips the sync and logs a warning

5. Delete the ResourceFlavors of all flavors and create them with the new definition

   ```bash
   kubectl delete resourceflavor <flavor-name>
   kubectl apply -f <flavor-name>-resourceflavor.yaml
   ```

   When changing the taint, change both `nodeTaints` and `tolerations`. Then change the taint of the nodes of all flavors and `JOB_NODE_TAINT` to the same value. `JOB_NODE_TAINT` takes effect when the Dispatcher is started in step 9

   ```bash
   kubectl taint node <node-name> <new-taint>
   kubectl taint node <node-name> <old-taint>-
   cjobctl config set JOB_NODE_TAINT <new-taint>
   ```

6. Restore the flavors of the ClusterQueue

   ```bash
   kubectl patch clusterqueue cjob-cluster-queue --type=merge -p "{\"spec\":{\"resourceGroups\":$(cat resource-groups.json)}}"
   ```

7. Restart kueue-controller-manager

   ```bash
   kubectl rollout restart deployment kueue-controller-manager -n kueue-system
   kubectl rollout status deployment kueue-controller-manager -n kueue-system
   ```

   When a ResourceFlavor is recreated, Kueue forgets the node slots assigned to running jobs (see [kueue.md](architecture/kueue.md) §1.4). If you proceed to step 8 without restarting, other jobs are admitted into the slots of running sweeps

8. Resume admission by Kueue and wait until the ClusterQueue becomes Active. Right after the restart, this may take several tens of seconds

   ```bash
   kubectl patch clusterqueue cjob-cluster-queue --type=merge -p '{"spec":{"stopPolicy":"None"}}'
   kubectl wait --for=condition=Active clusterqueue/cjob-cluster-queue --timeout=120s
   ```

9. Start the Dispatcher and verify with the method in §8.6

   ```bash
   kubectl scale deployment dispatcher -n cjob-system --replicas=1
   ```

## 9. CLI Binary Management

Procedure for building and deploying a new version of the `cjob` CLI binary to PVC. After deployment, users can self-update with `cjob update`.

### 9.1 Checking Registered Versions

```bash
cjobctl cli list
```

Output example:

```
VERSION            LATEST
1.3.0-beta.1
1.3.0              ← latest
1.2.0
1.1.0
```

### 9.2 Deploying a Stable Release

```bash
# 1. Build CLI binary (see build.md §3 for build environment setup)
cargo build --release --target x86_64-unknown-linux-musl --manifest-path cli/Cargo.toml

# 2. Deploy binary to PVC (latest is not updated)
cjobctl cli deploy --binary ./cli/target/x86_64-unknown-linux-musl/release/cjob --version <version>

# 3. Update latest to publish to users
cjobctl cli deploy --binary ./cli/target/x86_64-unknown-linux-musl/release/cjob --version <version> --release
```

Without `--release`, the binary is placed on PVC but `latest` is not updated. After verification, either redeploy with `--release` or change latest with `cjobctl cli set-latest`.

### 9.3 Deploying a Beta Version

Beta versions (those containing `-` in the version string) cannot use `--release`. Since latest is not changed, users running `cjob update` will remain on the stable version.

```bash
cjobctl cli deploy --binary ./cjob --version 1.3.1-beta.1
```

### 9.4 Changing the Latest Version

Changes latest for an already-deployed version. Used when latest was accidentally updated or when rolling back from a problematic version.

```bash
# Change latest to 1.2.0 (rollback)
cjobctl cli set-latest 1.2.0
```

Pre-release versions cannot be set as latest.

### 9.5 Post-Deployment Verification

```bash
# Verify the latest version is returned by Submit API's /v1/cli/version endpoint
kubectl exec -it -n cjob-system deploy/submit-api -- curl -s http://localhost:8080/v1/cli/version
```

### 9.6 Removing Old Versions

```bash
# Remove a single version
cjobctl cli remove 1.1.0

# Remove multiple versions at once
cjobctl cli remove 1.0.0 1.1.0
```

The version designated as `latest` cannot be removed. A confirmation prompt is displayed before removal.

### 9.7 Internal Processing Details

`cjobctl cli deploy` automatically performs the following (see [cjobctl.md](architecture/cjobctl.md) §5.6):

1. Start a temporary Pod (busybox) with `kubectl run` mounting the `cli-binary` PVC
2. Copy the binary to `/cli-binary/<version>/cjob` with `kubectl cp`
3. Execute `chmod +x` inside the temporary Pod
4. Update the latest file only when `--release` is specified
5. Delete the temporary Pod

## 10. System Shutdown and Startup

Safely shut down the CJob system before maintenance or K8s cluster shutdown. PostgreSQL is not stopped (for data preservation).

### 10.1 System Shutdown

```bash
cjobctl system stop
```

The following processes are executed in order:

1. Scale down Submit API to replicas=0 (block new job submissions)
2. Scale down Dispatcher to replicas=0 (prevent re-dispatch)
3. Scale down Watcher to replicas=0 (prevent DB state overwrites)
4. Update job states in DB:
   - DISPATCHING / DISPATCHED → Revert to QUEUED
   - RUNNING → FAILED (`last_error: system shutdown`)
   - QUEUED → No change (automatically re-dispatched after startup. Jobs whose `retry_after` is in the future, for example because the stall guard requeued them, wait until that time)
   - HELD → No change (remains held until user runs `cjob release`)
5. Delete K8s Jobs in all user namespaces

The user's `cjob.io/user-namespace` label is not changed. Access permissions are preserved across shutdown.

To skip the confirmation prompt:

```bash
cjobctl system stop --yes
```

### 10.2 System Startup

```bash
cjobctl system start
```

Scales up Dispatcher (1), Watcher (1), and Submit API (2). Jobs that remained in QUEUED state are automatically re-dispatched by the Dispatcher (for jobs whose `retry_after` is in the future, after that time).

To change Submit API replicas:

```bash
cjobctl system start --submit-api-replicas 3
```

Post-startup verification:

```bash
cjobctl system status
```

### 10.3 When K8s Cluster Shutdown Is Involved

1. Stop CJob with `cjobctl system stop`
2. Shut down the K8s cluster
3. Start the K8s cluster
4. Wait for the PostgreSQL Pod to become Ready
5. Start CJob with `cjobctl system start`

### 10.4 Component Rolling Restart

Used to apply component image updates or configuration changes (after `cjobctl config set`).

```bash
# Restart a single component
cjobctl system restart dispatcher
cjobctl system restart watcher
cjobctl system restart submit-api
```

Executes processing equivalent to `kubectl rollout restart`. Pods are replaced sequentially, so for Submit API (replicas >= 2), updates can be applied without downtime.

## 11. Parameter Tuning

Key parameters for adjusting system behavior are managed via ConfigMap (see §2.3). After changes, affected components must be restarted.

### 11.1 Parameter List and Design Rationale

For the complete parameter list, relationships between layers, and design rationale, see [Resource Design](architecture/resources.md) §2.

### 11.2 Scheduling Adjustments

For details and tuning guidelines on Dispatcher job dispatch order, frequency, and fairness parameters, see [Dispatcher Design](architecture/dispatcher.md) §1. Key parameters:

| Parameter | Tuning Purpose |
|---|---|
| `DISPATCH_BUDGET_PER_NAMESPACE` | Upper limit on concurrent active jobs per namespace |
| `DISPATCH_BATCH_SIZE` | Upper limit on total dispatches per cycle |
| `DISPATCH_FETCH_MULTIPLIER` | SQL candidate fetch multiplier (fetches `DISPATCH_BATCH_SIZE × multiplier`, then narrows down to `DISPATCH_BATCH_SIZE` after filtering) |
| `DISPATCH_ROUND_SIZE` | Balance control between round-robin and DRF (consumption-based fairness) |
| `FAIR_SHARE_WINDOW_DAYS` | Number of days in the DRF consumption aggregation window (set to 1 or higher) |
| `USAGE_RETENTION_DAYS` | Retention days for `namespace_daily_usage` (set to a value that is both `FAIR_SHARE_WINDOW_DAYS` or higher and 1 or higher) |

### 11.3 Resource Limit Adjustments

For cluster resource limit settings (ResourceQuota, ClusterQueue nominalQuota, etc.) and adjustment methods, see [Resource Design](architecture/resources.md) §1. For ClusterQueue nominalQuota update procedures, see §7.3 of this guide.

## Appendix: Source Code Reference

For details on SQL queries executed by each command, refer to the source code under `ctl/src/cmd/`.

| Source File | Corresponding Command |
|---|---|
| `ctl/src/cmd/jobs.rs` | `cjobctl jobs` subcommands |
| `ctl/src/cmd/usage.rs` | `cjobctl usage list / reset` |
| `ctl/src/cmd/weight.rs` | `cjobctl weight` subcommands |
| `ctl/src/cmd/cluster.rs` | `cjobctl cluster` subcommands |
| `ctl/src/cmd/cli/deploy.rs` | `cjobctl cli deploy` |
| `ctl/src/cmd/cli/list.rs` | `cjobctl cli list` |
| `ctl/src/cmd/cli/remove.rs` | `cjobctl cli remove` |
| `ctl/src/cmd/cli/set_latest.rs` | `cjobctl cli set-latest` |
| `ctl/src/cmd/config/show.rs` | `cjobctl config show` |
| `ctl/src/cmd/config/set.rs` | `cjobctl config set` |
| `ctl/src/cmd/config/dump.rs` | `cjobctl config dump` |
| `ctl/src/cmd/user.rs` | `cjobctl user` subcommands |
| `ctl/src/cmd/system/stop.rs` | `cjobctl system stop` |
| `ctl/src/cmd/system/start.rs` | `cjobctl system start` |
| `ctl/src/cmd/system/restart.rs` | `cjobctl system restart` |
| `ctl/src/cmd/system/status.rs` | `cjobctl system status` |
| `ctl/src/cmd/system/logs.rs` | `cjobctl system logs` |
| `ctl/src/cmd/db_migrate.rs` | `cjobctl db migrate` |
