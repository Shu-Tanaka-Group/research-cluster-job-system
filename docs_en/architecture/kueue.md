> *This document was auto-translated from the [Japanese original](../../docs/architecture/kueue.md) by Claude and may contain errors. Refer to the original for the authoritative content.*

# Kueue Design

## 1. ResourceFlavor

### 1.1 Naming Convention

The `metadata.name` of a ResourceFlavor must match the value of the `node_resources.flavor` / `jobs.flavor` columns in the DB and the `name` field of the ConfigMap `RESOURCE_FLAVORS` setting. This eliminates the need for name conversion between the Kueue API and DB queries.

### 1.2 ResourceFlavor Definition

Each ResourceFlavor identifies the target node group using node label selectors. To add a flavor, follow these steps:

1. Assign a label with the common key `cjob.io/flavor` to the target nodes (e.g., `cjob.io/flavor=gpu-a100`)
2. Create the Kueue ResourceFlavor object (always set `topologyName`; see §1.4)
3. Add it to the `resourceGroups[0].flavors` list in ClusterQueue
4. Add the flavor definition to the ConfigMap `RESOURCE_FLAVORS`

**ResourceFlavor template:**

```yaml
apiVersion: kueue.x-k8s.io/v1beta2
kind: ResourceFlavor
metadata:
  name: <flavor-name>        # Must match the flavor value in DB
spec:
  nodeLabels:
    cjob.io/flavor: "<flavor-name>"    # Label to identify target nodes (value must match flavor name)
  topologyName: cjob-topology       # Required for every flavor (§1.4)
  nodeTaints:               # Must match JOB_NODE_TAINT
    - key: "role"
      value: "computing"
      effect: "NoSchedule"
  tolerations:
    - key: "role"
      operator: "Equal"
      value: "computing"
      effect: "NoSchedule"
```

**Note:** The values of `nodeTaints` and `tolerations` must match the ConfigMap `cjob-config` setting `JOB_NODE_TAINT` (default: `role=computing:NoSchedule`) and the taints assigned to nodes. If these three locations are inconsistent, Job Pods will not be scheduled. If `JOB_NODE_TAINT` is set to an empty string, omit `nodeTaints` and `tolerations` from the ResourceFlavor. The taint can be omitted only if another method guarantees that no non-cjob Pods are placed on compute nodes (see [deployment.md](../deployment.md) §16).

### 1.3 Configuration Examples

#### ResourceFlavor for CPU Nodes

```yaml
apiVersion: kueue.x-k8s.io/v1beta2
kind: ResourceFlavor
metadata:
  name: cpu
spec:
  nodeLabels:
    cjob.io/flavor: "cpu"
  topologyName: cjob-topology
  nodeTaints:
    - key: "role"
      value: "computing"
      effect: "NoSchedule"
  tolerations:
    - key: "role"
      operator: "Equal"
      value: "computing"
      effect: "NoSchedule"
```

#### ResourceFlavor for GPU Nodes (e.g., A100)

```yaml
apiVersion: kueue.x-k8s.io/v1beta2
kind: ResourceFlavor
metadata:
  name: gpu-a100
spec:
  nodeLabels:
    cjob.io/flavor: "gpu-a100"
  topologyName: cjob-topology
  nodeTaints:
    - key: "role"
      value: "computing"
      effect: "NoSchedule"
  tolerations:
    - key: "role"
      operator: "Equal"
      value: "computing"
      effect: "NoSchedule"
```

GPU nodes are assigned the same taint as CPU nodes (`role=computing:NoSchedule`). No additional taints are needed. The toleration configuration on the Dispatcher side does not need to be changed; node assignment is handled by the Kueue ResourceFlavor `nodeLabels`. Since all flavors use the common key `cjob.io/flavor`, Kueue can detect conflicts where the same key has different values and prevent cross-flavor admission.

### 1.4 Topology Aware Scheduling

Kueue's Topology Aware Scheduling (TAS) is enabled for all flavors.

**Purpose:** If admission were decided only by the total quota per flavor, Pods would also be created for jobs that do not fit on any node, and those Pods would wait to be placed. The Pod for the next task of a sweep is created after the previous Pod finishes, so a waiting Pod can take the slot in between, and the sweep may reach its time limit without its remaining Pods being placed. With TAS enabled, Kueue calculates the free capacity of each node and admits only jobs whose Pods all fit. The slots for a sweep's parallelism are reserved on the assigned nodes until the sweep finishes.

#### Topology

All flavors share one Topology.

```yaml
apiVersion: kueue.x-k8s.io/v1beta2
kind: Topology
metadata:
  name: cjob-topology
spec:
  levels:
    - nodeLabel: "kubernetes.io/hostname"
```

`kubernetes.io/hostname` is the only level for the following reasons.

- cjob only needs to determine free capacity per node, and has no requirement to place Pods together per rack or similar unit
- Kueue considers node taints when choosing the nodes to assign only if the lowest level is `kubernetes.io/hostname`

The kubelet adds `kubernetes.io/hostname` to every node, so no labels need to be added. `levels` cannot be changed after creation.

#### ResourceFlavor Configuration

**Set `topologyName` on the ResourceFlavor of every flavor in the ClusterQueue.** If it is set for all flavors, TAS applies even to Jobs without TAS annotations. If even one flavor lacks it, Jobs without the annotations are not treated as TAS jobs, and no new jobs are admitted for the flavors that have `topologyName`. Forgetting the setting when adding a flavor therefore also stops the jobs of the existing flavors.

The `spec` of a ResourceFlavor with `topologyName` cannot be changed. Changing the taint or disabling TAS requires recreating the ResourceFlavor (see [operations.md](../operations.md) §8.7). `topologyName` can be added to a ResourceFlavor that does not have it.

#### How Nodes Are Assigned

- The free capacity of each node is the allocatable of a node that is Ready and schedulable, minus the amount assigned to admitted jobs and the requests of Pods not managed by TAS (such as DaemonSet Pods)
- Kueue, not kube-scheduler, chooses the nodes to assign. Kueue sets the node name (`kubernetes.io/hostname`) in the Pod's `nodeSelector` before letting the Pod start. For jobs without TAS annotations, it chooses the node with the least free capacity among the nodes on which all Pods fit. If they do not fit on one node, it assigns them to nodes in order from the least free capacity
- Subsequent Pods of a sweep are assigned to whichever of the already assigned nodes has a freed slot

#### Feature Gates for Node Failures

The following two feature gates are disabled (see [deployment.md](../deployment.md) §15 for how to set them). Both are enabled by default in Kueue v0.16.4, and the official documentation also recommends enabling them. They are disabled nevertheless to give priority to the policy of not forcefully terminating running jobs (§2).

| Feature gate | Behavior when enabled | Reason for disabling |
|---|---|---|
| `TASFailedNodeReplacementFailFast` | Looks for a replacement for the stopped node only once, and evicts the whole job if none is found | Tasks running on healthy nodes are also stopped |
| `TASReplaceNodeOnPodTermination` | When a node stops and its Pods start terminating, looks for a replacement without waiting 30 seconds. Kueue marks the Pods left on the unassigned node as failed | If there is no replacement node, subsequent Pods assigned to the stopped node are marked as failed. Sweeps do not retry (`backoffLimitPerIndex: 0`), so all remaining tasks fail without being run |

With both disabled, Kueue looks for a replacement node when a node has been NotReady for 30 seconds or longer or has been deleted, and keeps looking until it finds one. Only the tasks that were running on the stopped node fail. Tasks on healthy nodes continue, and subsequent Pods wait until a replacement node is found.

However, if multiple nodes assigned to one job stop at the same time, the whole job is evicted even with this configuration.

#### Expected Constraints

- **Slots cannot be protected from non-cjob Pods**: Kueue cannot stop Pods not managed by TAS from being placed on nodes. Compute nodes must therefore be dedicated to cjob ([prerequisites.md](prerequisites.md) §1)
- **Node slots are not released near the end of a sweep**: When the number of remaining tasks falls below the parallelism, the total quota of the flavor is reduced, but the node slots stay reserved for the full parallelism until the sweep finishes. In the meantime, other jobs wait even for nodes that appear to be free. This is how Kueue works and cannot be changed by configuration. The effect is limited to the period from when the remaining tasks fall below the parallelism until the last task finishes, which is at most the execution time of the longest remaining task
- **Sweeps on a cordoned node do not move to other nodes**: Cordoning is not one of the conditions for looking for a replacement node. Subsequent Pods of an already assigned sweep stay assigned to the cordoned node and wait to be placed (see [operations.md](../operations.md) §7.4 for the maintenance procedure)
- **Recreating a ResourceFlavor loses the assignments of running jobs**: Kueue keeps the amount assigned per node in memory for each ResourceFlavor and discards it when the ResourceFlavor is deleted. Even if a ResourceFlavor is recreated with the same name, running jobs are not counted again. Restarting kueue-controller-manager makes it recalculate the amount from the assignments recorded in the Workloads (see [operations.md](../operations.md) §8.7 for the procedure)
- **An error is logged repeatedly by Kueue**: For sweeps whose completions exceed the parallelism, `failed to read rank information from pods` is logged. The nodes are assigned correctly, so no action is needed
- **Verification is required when updating Kueue**: TAS and the feature gates above are beta in v0.16.4. Before updating, confirm that the names, defaults, and behavior of the feature gates have not changed

## 2. ClusterQueue

All ResourceFlavors are placed in a single ClusterQueue. Jobs from all flavors are managed in the same queue, and Kueue automatically assigns nodes based on the ResourceFlavor `nodeLabels`.

```yaml
apiVersion: kueue.x-k8s.io/v1beta2
kind: ClusterQueue
metadata:
  name: cjob-cluster-queue
spec:
  namespaceSelector: {}
  resourceGroups:
    - coveredResources: ["cpu", "memory", "nvidia.com/gpu"]
      flavors:
        - name: cpu
          resources:
            - name: cpu
              nominalQuota: "256"
            - name: memory
              nominalQuota: "1000Gi"
            - name: nvidia.com/gpu
              nominalQuota: "0"
        - name: gpu-a100
          resources:
            - name: cpu
              nominalQuota: "64"
            - name: memory
              nominalQuota: "500Gi"
            - name: nvidia.com/gpu
              nominalQuota: "4"
  queueingStrategy: BestEffortFIFO
  preemption:
    withinClusterQueue: Never   # Prohibits forceful termination of running jobs
```

Since Kueue does not allow the same resource name to appear in multiple `resourceGroups`, cpu / memory / nvidia.com/gpu are consolidated into a single `resourceGroups` with all flavors placed there. Flavors without GPUs set the `nominalQuota` for `nvidia.com/gpu` to `"0"`.

### Adding a Flavor

To add a new flavor, add a new entry to the `resourceGroups[0].flavors` list. First confirm that `topologyName` is set on its ResourceFlavor (§1.4). Each flavor must declare the `nominalQuota` for all resources listed in `coveredResources` (set to `"0"` for resources the flavor does not have).

```yaml
# Example: Adding a flavor for H100 GPU nodes
- name: gpu-h100
  resources:
    - name: cpu
      nominalQuota: "128"
    - name: memory
      nominalQuota: "1000Gi"
    - name: nvidia.com/gpu
      nominalQuota: "8"
```

**For different GPU vendors:** If using GPUs with a different resource name such as AMD GPU (`amd.com/gpu`), that resource name must be added to `coveredResources`. In this case, all existing flavors must also have the `nominalQuota` (`"0"`) for that resource added.

### Resource Isolation Between Flavors

The Dispatcher always sets the `nodeSelector` on Job Pods to the `nodeLabels` of the user-specified flavor (`cjob.io/flavor: <flavor-name>`). Kueue matches the workload's `nodeSelector` against each ResourceFlavor's `nodeLabels` and excludes any flavor that does not match from admission candidates. As a result, a job submitted for one flavor can never consume the quota of another flavor.

Since a single ClusterQueue configuration has no borrowing or lending between cohorts, `cohortName` and `lendingLimit` are not set. If the configuration is later changed to host multiple ClusterQueues in a cohort to share resources, set `cohortName` and, as needed, `lendingLimit` at that point.

### Design Decisions

The `nominalQuota` for each flavor is set to match the allocatable resources of nodes belonging to that flavor. It can be updated with `cjobctl cluster set-quota`.

Reason for adopting `BestEffortFIFO`: When there are available resources, other users' idle quota can be utilized (one user can use all cores), and `StrictFIFO` could cause one user's large number of submissions to stall the entire system. Resource sharing between users within a single ClusterQueue is handled by this `queueingStrategy`.

Reason for prohibiting preemption: In research computing, forceful termination of jobs mid-run often results in lost results.

With the above configuration: `BestEffortFIFO` allows other users to utilize idle resources. `preemption.withinClusterQueue: Never` prevents running jobs from being forcefully terminated. The `nodeSelector` the Dispatcher sets on Job Pods constrains Kueue to consider only the corresponding flavor's ResourceFlavor for admission, and node assignment also follows the `nodeLabels`. Within each flavor, TAS decides the nodes to assign (§1.4).

## 3. LocalQueue

Created in each user namespace.

```yaml
apiVersion: kueue.x-k8s.io/v1beta2
kind: LocalQueue
metadata:
  name: default
  namespace: user-alice
spec:
  clusterQueue: cjob-cluster-queue
```

For ResourceQuota and resource limit configuration, see [resources.md](resources.md).

## 4. Kubernetes Job Template

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  namespace: user-alice
  name: cjob-alice-1    # Format: cjob-<username>-<job_id>
  labels:
    kueue.x-k8s.io/queue-name: default   # Dispatcher dynamically sets the value of KUEUE_LOCAL_QUEUE_NAME
    cjob.io/job-id: "1"          # job_id (dynamically set by Dispatcher)
    cjob.io/namespace: user-alice  # namespace (dynamically set by Dispatcher)
spec:
  ttlSecondsAfterFinished: 300      # Deletes Job / Pod 5 minutes after completion
  template:
    spec:
      restartPolicy: Never
      nodeSelector:                           # Dynamically set by Dispatcher from RESOURCE_FLAVORS label_selector
        cjob.io/flavor: "cpu"
      tolerations:                            # Dynamically generated by Dispatcher from JOB_NODE_TAINT value (omitted if empty)
        - key: "role"
          operator: "Equal"
          value: "computing"
          effect: "NoSchedule"
      containers:
        - name: worker
          image: your-registry/cjob-jupyter:2.1.0   # Dispatcher dynamically sets image retrieved from DB
          workingDir: /home/jovyan/project-a/exp1
          command: ["/bin/bash", "-lc"]
          args:
            - |
              # LOG_DIR is set from the value of jobs.log_dir. The following is an example with the default LOG_BASE_DIR
              # Regular job: LOG_DIR=/home/jovyan/.cjob/logs/<job_id>
              # Sweep job: LOG_DIR=/home/jovyan/.cjob/logs/<job_id>/$CJOB_INDEX
              LOG_DIR=/home/jovyan/.cjob/logs/1
              mkdir -p "${LOG_DIR}"
              exec > >(tee "${LOG_DIR}/stdout.log") \
                   2> >(tee "${LOG_DIR}/stderr.log" >&2)
              python main.py --alpha 0.1 --beta 16
              EXIT_CODE=$?
              exec >&- 2>&-
              wait
              exit $EXIT_CODE
          env:
            - name: PYTHONUNBUFFERED
              value: "1"
            - name: OMP_NUM_THREADS
              value: "4"
            - name: PYTHONPATH
              value: "/home/jovyan/project-a"
            - name: VIRTUAL_ENV
              value: "/home/jovyan/myenv"
            - name: PATH
              value: "/home/jovyan/myenv/bin:/usr/local/bin:/usr/bin"
          volumeMounts:
            - name: workspace
              mountPath: /home/jovyan
          resources:
            requests:
              cpu: "2"
              memory: "4Gi"
              # nvidia.com/gpu: "1"   # Only added dynamically by Dispatcher for GPU jobs
            limits:
              cpu: "2"
              memory: "4Gi"
              # nvidia.com/gpu: "1"   # Only added dynamically by Dispatcher for GPU jobs
      volumes:
        - name: workspace
          persistentVolumeClaim:
            claimName: alice   # Dispatcher dynamically fills in the user retrieved from DB
```
