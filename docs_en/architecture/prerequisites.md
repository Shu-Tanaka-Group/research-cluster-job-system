> *This document was auto-translated from the [Japanese original](../../docs/architecture/prerequisites.md) by Claude and may contain errors. Refer to the original for the authoritative content.*

# Environment Prerequisites

## 1. Infrastructure Prerequisites

This system is built on the following assumptions.

- A Kubernetes cluster exists (v1.29 or later). The required version is determined by the following features
  - `backoffLimitPerIndex`, which is set on the K8s Jobs of sweeps, is enabled by default since v1.29. On a cluster where it is disabled, failed tasks are retried, and the whole sweep is aborted after repeated failures (see [dispatcher.md](dispatcher.md) §3.2)
  - The `status.ready` field that the Watcher uses for Job state determination is stably available since v1.26, when the `JobReadyPods` feature reached GA (see [watcher.md](watcher.md) §3)
- Namespaces are isolated per user (created manually or automated via scripts)
- A working PVC exists per user namespace. JupyterHub creates the PVC; cjob does not (see [deployment.md](../deployment.md) §4.2 for the requirements)
- The PVC mount path in Job Pods defaults to `/home/jovyan` and can be changed via the `WORKSPACE_MOUNT_PATH` key in ConfigMap. It must match the PVC mount path in User Pods (see [deployment.md](../deployment.md) §6.1 for the reason)
- Kueue is deployed to the Kubernetes cluster
- PostgreSQL is used for state management (new deployment)
- A ReadWriteMany-capable StorageClass is installed (e.g., NFS subdir external provisioner)
- Compute nodes are dedicated to cjob. No Pods other than cjob jobs and DaemonSets are placed on them, because Kueue's Topology Aware Scheduling cannot prevent non-cjob Pods that are placed later from using the node slots assigned to jobs (see [kueue.md](kueue.md) §1.4)
- Compute nodes are labeled `cjob.io/flavor=<flavor-name>` and tainted with `role=computing:NoSchedule`. The taint can be omitted only if another method guarantees that no non-cjob Pods are placed on them (see [deployment.md](../deployment.md) §16)
- Expected scale: currently 10 users and 2 nodes. The operation model adds nodes proportionally to users, and the estimated limit for long-running job-centric workloads is 150-200 users for CPU-only workloads and 100-130 users for mixed CPU and GPU workloads (see [performance.md](performance.md) §6.3 for details)

## 2. Execution Environment Prerequisites

- **By default, the Pod that executes jobs uses the same image as the Pod that submits them.** When the flavor has a default image set, or when the user specifies one explicitly with `cjob add --image`, that takes precedence (see §2.1)
- The submitting Pod's image is automatically obtained from the User Pod's environment variable `CJOB_IMAGE`, falling back to `JUPYTER_IMAGE` if it is not set (for backward compatibility with JupyterHub environments). Even when both are unset, jobs can be submitted as long as the image can be resolved from the flavor default image or `--image`
- JupyterHub User Pods have `JUPYTER_IMAGE` set to the current container image name
- The `cjob` CLI is implemented in Rust and distributed as a single binary. Users obtain it from GitHub Releases the first time, and afterwards update it from the Submit API with `cjob update` (see [deployment.md](../deployment.md) §7.4)
- Users place the CLI binary in their own home directory (e.g., `/home/jovyan/.local/bin/`)
- The CLI is not included in the image
- The base OS is arbitrary (`/bin/bash` must be available; e.g., Ubuntu 24.04)
- The PVC name matches the username
- The execution shell defaults to `/bin/bash -lc`
- The working directory is restricted to under `${WORKSPACE_MOUNT_PATH}`
- Only exported environment variables are reproduced (including `PATH` / `VIRTUAL_ENV` for virtual environments, excluding variables specified in the user's `env.exclude` configuration)
- Shell functions, aliases, and shell options are not reproduced
- Users create and manage Python virtual environments under `${WORKSPACE_MOUNT_PATH}`
- As long as the Job Pod and User Pod use the same image, compatibility of C extension libraries inside venv is maintained. When a different image is used, the prerequisites in §2.1 must be satisfied

### 2.1 Prerequisites When the Job Pod and Submitting Pod Use Different Images

Using a flavor default image (`RESOURCE_FLAVORS` in [resources.md](resources.md)) or `cjob add --image` can make the Job Pod's image differ from the submitting Pod's. In that case, only images satisfying the following condition may be used.

- **The image must derive from the same base as the submitting Pod's image, with a matching Python version and installation path**

The venv on the PVC is built in the submitting User Pod, and the `VIRTUAL_ENV` / `PATH` collected at submit time are reproduced in the Job Pod. The venv's `pyvenv.cfg` points to the system Python path via `home`, so unless that path is valid in both images, the venv breaks on the Job Pod side. ABI compatibility of C extension libraries likewise depends on the bases matching.

Typical cases that break this premise are setting a flavor default image whose base OS or distribution differs (e.g., an Alpine-based execution image against an Ubuntu-based submitting Pod), or whose Python minor version differs. An image that merely adds libraries on top of the same base, such as one with or without the CUDA runtime, satisfies this condition.

For the operational procedure when setting a flavor default image, see [operations.md](../operations.md) §8.

## 3. Scheduling Prerequisites

- Kubernetes Jobs are the unit of execution
- Kueue handles admission, queueing, and fairness
- ResourceQuota is used as a safety net to prevent unintended unlimited consumption due to bugs per namespace (fairness is handled by Kueue's BestEffortFIFO)
- The Dispatcher controls the number of Jobs submitted to Kueue
