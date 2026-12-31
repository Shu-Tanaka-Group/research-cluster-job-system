> *This document was auto-translated from the [Japanese original](../docs/deployment.md) by Claude and may contain errors. Refer to the original for the authoritative content.*

# CJob Deployment Design

## 1. Overview

This design document covers the deployment and configuration management of the CJob system on Kubernetes.

### Manifest Management

K8s manifests are managed using Kustomize base / overlay structure.

```
In the repository:
  k8s/
    base/                  # Environment-independent manifests (including default values)
    overlay-example/       # Sample overlay (copy and use)
    overlay-local-verify/  # For the startup check on a local cluster (testing.md §3). Do not apply to a production environment

Outside the repository (created by administrators):
  my-overlay/
    kustomization.yaml              # Reference to base, image, StorageClass, ConfigMap patches
    configmap-cjob-config.yaml      # Tuned ConfigMap values
```

The base contains all manifests with default values, and environment-specific values are overridden by **overlays placed outside the repository**. See `k8s/overlay-example/` for a sample overlay.

The overlay's `resources` references base by Git URL. This removes the need to clone the repository on the machine that holds the overlay, and `?ref=<tag>` pins the base version.

```yaml
resources:
  - https://github.com/Shu-Tanaka-Group/research-cluster-job-system.git//k8s/base?ref=1.16.0
```

In environments that cannot reach GitHub, or when trying out local modifications to base, a relative path (`../stg-cluster-job-system/k8s/base`) works as well. In that case, align the base version with `git checkout <VERSION>`.

Deployment is done by specifying the overlay.

```bash
kubectl apply -k /path/to/my-overlay
```

Secrets (`postgres-secret`) are not managed by Kustomize and must be created manually by the administrator. See `k8s/base/secret-postgres.yaml` for a template.

The following environment-dependent values are managed in overlays:

| Setting | How to Set in Overlay |
|---|---|
| Image name/tag | `images[].newName` / `images[].newTag` |
| StorageClass | `patches[]` (JSON Patch) |
| ConfigMap `cjob-config` values | `patches[]` (overridden via `configmap-cjob-config.yaml`) |

---

## 2. Namespace Structure

```
cjob-system        : All system components (Submit API / Dispatcher / Watcher / PostgreSQL)
<user-namespace>   : Per-user execution environment (User Pod / Job Pod / LocalQueue / ResourceQuota / PVC)
```

User namespaces can use any name (e.g., `alice`, `user-alice`, `lab-physics`).
Identification is done via the label `cjob.io/user-namespace=true`, and the username is obtained from the namespace annotation `cjob.io/username`.

---

## 3. Component Placement

| Component | Kind | Replicas | Namespace |
|---|---|---|---|
| Submit API | Deployment | 2 or more recommended | cjob-system |
| Dispatcher | Deployment | 1 | cjob-system |
| Watcher / Reconciler | Deployment | 1 | cjob-system |
| PostgreSQL | StatefulSet | 1 | cjob-system |

Reason for fixing Dispatcher and Watcher at 1 replica: Multiple replicas would cause duplicate dispatching and duplicate DB updates.
Submit API is stateless, so it is safe to increase replicas. 2 or more replicas are recommended for improved availability.

---

## 4. PVC Configuration

PostgreSQL has a PVC. StorageClass uses NFS subdir external provisioner.

| PVC Name | Target | Purpose |
|---|---|---|
| `postgres-data` | PostgreSQL | Persistence of DB files |
| `cli-binary` | Submit API | Storage for CLI binary distribution |

### 4.1 `cli-binary` PVC

Stores binaries distributed by the CLI self-update feature (`cjob update`). Mounted read-only by the Submit API Pod and served via the `/v1/cli/version` and `/v1/cli/download` endpoints.

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: cli-binary
  namespace: cjob-system
spec:
  accessModes: ["ReadWriteMany"]
  storageClassName: managed-nfs-storage
  resources:
    requests:
      storage: 1Gi
```

Directory structure:

```
/cli-binary/
  latest          # Text file containing the latest version number (e.g., "1.2.0")
  1.1.0/
    cjob          # linux/amd64 binary
  1.2.0/
    cjob
```

Binary deployment is done with `cjobctl cli deploy` (see [cjobctl.md](architecture/cjobctl.md) §5.6).

```bash
# After building CLI, deploy to PVC (see build.md §3 for build instructions)
cjobctl cli deploy --binary ./cli/target/x86_64-unknown-linux-musl/release/cjob --version <version>
```

For the complete operational procedure, see [operations.md](operations.md) §8.

### 4.2 User Working PVC

The PVC that holds user files (source code, virtual environments, and job logs). User Pods and Job Pods mount the same PVC. JupyterHub is assumed to create it; neither the cjob manifests nor the namespace creation script in §11 creates it.

The following requirements must be met. See §12 for the JupyterHub configuration.

| Item | Requirement | Reason |
|---|---|---|
| Namespace | User namespace | A Job Pod can only mount PVCs in the same namespace |
| PVC name | Matches the username (the value of the namespace annotation `cjob.io/username`) | The Dispatcher sets this value as the `claimName` of Job Pods. If it does not match, Job Pods cannot start |
| Access mode | `ReadWriteMany` | The User Pod and Job Pods placed on multiple nodes mount it at the same time |
| Mount path in User Pods | Matches `WORKSPACE_MOUNT_PATH` | See §6.1 |

---

## 5. Secret Design

All created in the `cjob-system` namespace.

### 5.1 `postgres-secret`

Source: [`secret-postgres.yaml`](../k8s/base/secret-postgres.yaml)

Key design points:
- Not managed by Kustomize; the administrator creates it manually with `kubectl create secret` during initial setup
- Creation instructions are documented in comments within the template file

---

## 6. ConfigMap Design

### 6.1 `cjob-config` (Common Settings)

Referenced by Submit API, Dispatcher, and Watcher in common.

Source: [`configmap-cjob-config.yaml`](../k8s/base/configmap-cjob-config.yaml)

Key design points:
- Default values are defined in base, and environment-specific values are overridden via overlay patches (see `k8s/overlay-example/`)
- `USER_NAMESPACE_LABEL` is not injected into Submit API / Dispatcher env among server components. Watcher uses it for ResourceQuota sync ([watcher.md](architecture/watcher.md) §1.3) so it is injected into env. NetworkPolicy's `namespaceSelector` and cjobctl's `weight exclusive` command also reference it
- See [resources.md](architecture/resources.md) for the meaning and design rationale of each setting value
- The default value of `LOG_BASE_DIR` (`/home/jovyan/.cjob/logs`) is a path under `WORKSPACE_MOUNT_PATH` (default `/home/jovyan`). If you change `WORKSPACE_MOUNT_PATH`, also change `LOG_BASE_DIR` accordingly. If `LOG_BASE_DIR` points outside `WORKSPACE_MOUNT_PATH`, logs will not be written to the PVC and will be lost
- `WORKSPACE_MOUNT_PATH` is the path at which Job Pods mount the PVC, and it must match the path at which User Pods (JupyterHub) mount the same PVC (see §12). The `cwd` and environment variables (such as `PATH` and `VIRTUAL_ENV`) at submission are reproduced in the Job Pod with their User Pod paths unchanged, and the CLI reads the logs under `LOG_BASE_DIR` directly from the User Pod. If the paths differ, the working directory, virtual environments, and logs cannot be accessed

### 6.2 Injection Pattern for Each Component

A common pattern is used across all components.

```yaml
# Example env section of a Deployment
env:
  - name: POSTGRES_HOST
    valueFrom:
      configMapKeyRef:
        name: cjob-config
        key: POSTGRES_HOST
        optional: true
  - name: POSTGRES_PASSWORD
    valueFrom:
      secretKeyRef:
        name: postgres-secret
        key: POSTGRES_PASSWORD
```

**Policy for `optional`:**

| Reference | `optional: true` | Behavior when the key is missing |
|---|---|---|
| `configMapKeyRef` (other than `RESOURCE_FLAVORS`) | Set | Runs with the code default (`Settings` in `server/src/cjob/config.py`) and logs a WARNING at startup |
| `configMapKeyRef` for `RESOURCE_FLAVORS` | Not set | The Pod does not start, with `CreateContainerConfigError` |
| `secretKeyRef` (`postgres-secret`) | Not set | Same as above. The code default of `POSTGRES_PASSWORD` is an empty string, and the DB cannot be reached with it |

Only `RESOURCE_FLAVORS` is required because its code default contains only the cpu flavor and cannot represent the cluster's configuration. Starting with the default would lose the GPU flavor definitions: Submit API would reject submissions to GPU flavors, and Dispatcher would create waiting GPU jobs as K8s Jobs without a `nodeSelector`. Failing to start is safer than continuing to run with incorrect placement.

**Warning for keys that were not injected:** At startup, each component logs a single WARNING line listing the keys that should be injected from the ConfigMap but are absent from env, together with the code defaults in use. Only the keys that the Deployment injects into that component are covered. Keys that are intentionally not injected (e.g., `USER_NAMESPACE_LABEL` for Submit API) are not reported. The key lists are defined as `SUBMIT_API_CONFIG_KEYS` / `DISPATCHER_CONFIG_KEYS` / `WATCHER_CONFIG_KEYS` in `config.py`.

This warning detects cases where the key itself is absent from the ConfigMap, such as when an overlay defines `cjob-config` in full and a new key was not added to it, or when only the Deployment was applied without updating the ConfigMap. If a key name is misspelled in a strategic merge patch overlay (the approach in `k8s/overlay-example/`), no warning is logged because the correct key keeps its base value. Check the applied values with `cjobctl config show`.

**Consistency of duplicated definitions:** `server/tests/test_deployment_config.py` verifies that the following match.

- The key lists in `config.py` and the `configMapKeyRef` entries of each Deployment
- The defaults in `config.py` and the values in the base ConfigMap (except `RESOURCE_FLAVORS`)

### 6.3 Resources Referenced by Each Component

| Component | ConfigMap | Secret |
|---|---|---|
| Submit API | `cjob-config` | `postgres-secret` |
| Dispatcher | `cjob-config` | `postgres-secret` |
| Watcher | `cjob-config` | `postgres-secret` |
| PostgreSQL | - | `postgres-secret` |
| CLI (distributed via `cjob update`) | - (log path obtained from API) | - |
| cjobctl | `cjob-config` (referenced via `config show`) | - |
| NetworkPolicy | - (`USER_NAMESPACE_LABEL` / `PROMETHEUS_NAMESPACE_LABEL` values hardcoded in YAML) | - |

`USER_NAMESPACE_LABEL` is not injected into Submit API / Dispatcher env. Watcher uses it for ResourceQuota sync so it is injected into env. NetworkPolicy's `namespaceSelector` and cjobctl's `weight exclusive` command also reference it. `PROMETHEUS_NAMESPACE_LABEL` is similarly hardcoded in NetworkPolicy and overridden via overlay.

---

## 7. Runtime Image Design

### 7.1 Image Role

The image is used for two purposes. The `cjob` CLI is not included in the image; users install it individually.

| Purpose | Pod | How the image is determined | Notes |
|---|---|---|---|
| User work environment | User Pod (JupyterHub) | JupyterHub profile configuration | User installs cjob CLI separately |
| Job execution environment | Job Pod (Kubernetes Job) | `--image` > flavor default image > same as the submitting User Pod ([api.md](architecture/api.md) section 2.2) | CLI not required |

By default, Job Pods run with the same image as the submitting User Pod. Setting a flavor default image (`image` in `RESOURCE_FLAVORS`, see [resources.md](architecture/resources.md)) lets only that flavor's jobs run with a different image. This is used, for example, to run jobs requiring the CUDA runtime from a lightweight submitting Pod.

When setting a flavor default image, satisfy the following two points.

- The image must derive from the same base as the submitting Pod's image, with a matching Python version and installation path ([prerequisites.md](architecture/prerequisites.md) section 2.1)
- The image name must match the Kyverno allowed pattern in section 14

### 7.2 Image Contents

| Category | Packages / Settings | Reason |
|---|---|---|
| Base OS | Any (e.g., Ubuntu 24.04) | `/bin/bash` must be available |
| Python | python3.12 python3.12-venv python3-pip | Base for virtual environments |
| Build tools | gcc g++ make | Building C extension libraries |
| Scientific computing libraries | libopenblas-dev liblapack-dev | Dependencies for numpy, etc. |
| HPC tools | openmpi-bin | MPI job support |
| Basic tools | git curl wget vim | Utility |

Not included: `cjob` CLI (distributed via Submit API through `cjob update`), user Python packages (each user manages venvs under `/home/jovyan`), the CUDA runtime (for jobs that require it, specify an image containing the CUDA runtime via the flavor default image or `--image`; see §7.1), GPU drivers (provided by the node), Jupyter itself (managed by JupyterHub).

### 7.3 Dockerfile

```dockerfile
FROM ubuntu:24.04

RUN apt-get update && apt-get install -y \
    python3.12 \
    python3.12-venv \
    python3-pip \
    gcc \
    g++ \
    make \
    libopenblas-dev \
    liblapack-dev \
    openmpi-bin \
    git \
    curl \
    wget \
    vim \
    && rm -rf /var/lib/apt/lists/*
```

### 7.4 cjob CLI Distribution

The `cjob` CLI is a Rust single binary distributed through the following two channels.

| Channel | Purpose |
|---|---|
| GitHub Releases (`cjob-linux-x86_64`) | Initial installation. Can also be used to obtain the binary again, for example when it can no longer be updated |
| Submit API (`cjob update`) | Updates after installation |

#### Initial Installation

Obtain the latest stable version from GitHub Releases.

```bash
mkdir -p /home/jovyan/.local/bin
curl -fL https://github.com/Shu-Tanaka-Group/research-cluster-job-system/releases/latest/download/cjob-linux-x86_64 \
  -o /home/jovyan/.local/bin/cjob
chmod +x /home/jovyan/.local/bin/cjob
```

In environments where User Pods cannot connect to GitHub, obtain it from the Submit API. The administrator must have deployed the binary with `cjobctl cli deploy --release` beforehand (see §4.1).

```bash
mkdir -p /home/jovyan/.local/bin
curl -fL http://submit-api.cjob-system.svc.cluster.local:8080/v1/cli/download \
  -o /home/jovyan/.local/bin/cjob
chmod +x /home/jovyan/.local/bin/cjob
```

#### Updates

Pre-built binaries are placed on a PVC (`cli-binary`) in the `cjob-system` namespace, and the Submit API serves them through endpoints (`/v1/cli/version`, `/v1/cli/download`).
Users can self-update with the `cjob update` command.

#### CLI Environment Variables

The Submit API endpoint is configured via the `CJOB_API_URL` environment variable.
When not set, the default value (`http://submit-api.cjob-system.svc.cluster.local:8080`) is used.

No configuration is needed on the CLI side for the log directory path. Since the CLI obtains the log path from the API, changing the server-side ConfigMap (`LOG_BASE_DIR`) is automatically reflected in the CLI.

---

## 8. Submit API ServiceAccount and RBAC

Source: [`rbac-submit-api.yaml`](../k8s/base/rbac-submit-api.yaml)

Key design points:
- ClusterRole `token-reviewer` is granted so that Submit API can call the TokenReview API
- The `get` permission on namespaces is needed to obtain the username from the `cjob.io/username` annotation of user namespaces

---

## 9. Dispatcher / Watcher ServiceAccount and RBAC

Source: [`rbac-dispatcher.yaml`](../k8s/base/rbac-dispatcher.yaml)

Key design points:
- Watcher shares `dispatcher-sa` with Dispatcher for management simplicity. Watcher's Deployment specifies `serviceAccountName: dispatcher-sa`
- ClusterRole `cjob-job-controller` permits Job CRUD, Pod read, Node read, Namespace listing, ResourceQuota listing, and ClusterQueue read
- Node `get`/`list` permissions are needed for the Watcher to sync node information to the `node_resources` table
- Namespace `list` permission is needed for the Watcher to enumerate user namespaces with the `USER_NAMESPACE_LABEL` label
- ResourceQuota `list` permission is needed for the Watcher to batch-sync ResourceQuota usage for all user namespaces to the `namespace_resource_quotas` table
- ClusterQueue `get` permission (`kueue.x-k8s.io` API group) is needed for the Watcher to sync nominalQuota to the `flavor_quotas` table

---

## 10. NetworkPolicy

Sources:
- [`networkpolicy-allow-submit-api.yaml`](../k8s/base/networkpolicy-allow-submit-api.yaml)
- [`networkpolicy-allow-metrics-scrape.yaml`](../k8s/base/networkpolicy-allow-metrics-scrape.yaml)

Key design points:
- This cluster has no default-deny NetworkPolicy, so Pod-to-Pod communication within the `cjob-system` namespace (e.g., Submit API ↔ PostgreSQL) is not restricted
- `allow-submit-api`: Allows communication from user namespaces (labeled `cjob.io/user-namespace: "true"`) to Submit API (TCP 8080). Restricts access from non-user namespaces to ensure security
- `allow-metrics-scrape`: Allows metrics scraping from the Prometheus namespace to Submit API (TCP 8080). The base default is `kubernetes.io/metadata.name: monitoring`. For different namespaces, patch `namespaceSelector.matchLabels` in the overlay (see `overlay-example/kustomization.yaml`)

---

## 11. Namespace Creation Script (Complete Version)

Script to run when creating a namespace for a new user. **This script is not included in the repository.** Save the content below as `create-user-namespace.sh` anywhere you like, make it executable, and use it from there.

```bash
chmod +x create-user-namespace.sh
```

```bash
#!/bin/bash
set -euo pipefail

NS_NAME=$1
USERNAME=$2

if [ -z "${NS_NAME}" ] || [ -z "${USERNAME}" ]; then
  echo "Usage: $0 <namespace-name> <username>"
  exit 1
fi

echo "Creating namespace and resources: ns=${NS_NAME}, user=${USERNAME}"

# Create namespace
kubectl create namespace ${NS_NAME}

# Apply user namespace identification label and username annotation
kubectl label namespace ${NS_NAME} type=user
kubectl label namespace ${NS_NAME} cjob.io/user-namespace=true
kubectl annotate namespace ${NS_NAME} cjob.io/username=${USERNAME}

# Create ServiceAccount for User Pod
kubectl create serviceaccount computing-user -n ${NS_NAME}

# JupyterHub KubeSpawner configuration (config.yaml)
# Must have service_account: computing-user configured

# Create Kueue LocalQueue
# The LocalQueue name ("default" below) must match KUEUE_LOCAL_QUEUE_NAME in the ConfigMap.
# If changing KUEUE_LOCAL_QUEUE_NAME, also update the LocalQueue name in this script.
kubectl apply -f - <<EOF
apiVersion: kueue.x-k8s.io/v1beta2
kind: LocalQueue
metadata:
  name: default   # Must match the value of KUEUE_LOCAL_QUEUE_NAME
  namespace: ${NS_NAME}
spec:
  clusterQueue: cjob-cluster-queue
EOF

# Create ResourceQuota
# The values below are examples; adjust them to your cluster size and number of users.
kubectl apply -f - <<EOF
apiVersion: v1
kind: ResourceQuota
metadata:
  name: computing-quota
  namespace: ${NS_NAME}
spec:
  hard:
    count/jobs.batch: "50"
    requests.cpu: "360"
    requests.memory: "1750Gi"
    limits.cpu: "360"
    limits.memory: "1750Gi"
    requests.nvidia.com/gpu: "4"
    limits.nvidia.com/gpu: "4"
EOF

echo "Done: ns=${NS_NAME}, user=${USERNAME}"
```

---

## 12. JupyterHub Configuration

### ServiceAccount

KubeSpawner configuration to assign the `computing-user` ServiceAccount to User Pods.

```yaml
# JupyterHub config.yaml
hub:
  config:
    KubeSpawner:
      service_account: computing-user
```

### User Working PVC

Configure the PVCs created by JupyterHub so that they meet the requirements in §4.2. The following is an example for the Zero to JupyterHub Helm chart.

```yaml
# JupyterHub config.yaml
singleuser:
  storage:
    homeMountPath: /home/jovyan        # Must match WORKSPACE_MOUNT_PATH
    dynamic:
      pvcNameTemplate: "{username}"
      storageAccessModes: ["ReadWriteMany"]
      storageClass: managed-nfs-storage  # StorageClass that supports ReadWriteMany
```

- `pvcNameTemplate`: When not set, the KubeSpawner default (`claim-{user_server}`) is used and the PVC name does not match the username. `{username}` is a value converted into a form usable as a Kubernetes resource name, so it may differ from the original name for usernames that contain uppercase letters or symbols. Set `cjob.io/username` to the same value as the name of the PVC that was actually created
- `storageAccessModes`: The default is `ReadWriteOnce`, so it must be changed
- `homeMountPath`: The default is `/home/jovyan`, which matches the default value of `WORKSPACE_MOUNT_PATH`

For users whose PVC has already been created, changing these settings may have no effect. This is because KubeSpawner keeps using the previous PVC name when `remember_pvc_name` is enabled, and Kubernetes cannot change the access modes of an existing PVC. In this case, prepare a PVC that meets the requirements and migrate the data.

### Job Pod Image Environment Variable

The `cjob` CLI obtains **the submitting Pod's image name** from User Pod environment variables in the following priority order and sends it as `fallback_image` to the Submit API:

1. `CJOB_IMAGE` (preferred)
2. `JUPYTER_IMAGE` (fallback)

In JupyterHub environments, `JUPYTER_IMAGE` is automatically injected when the User Pod starts, so no additional configuration changes are needed.

When using in non-JupyterHub environments, set the `CJOB_IMAGE` environment variable on the User Pod with the image name as its value.

```
CJOB_IMAGE=my-registry/my-image:1.0
```

These environment variables exist to tell the Submit API the submitting Pod's image; they are not a means of overriding the Job Pod image. The Submit API gives `--image` (the user's explicit specification) and the flavor default image (administrator-defined) higher priority ([api.md](architecture/api.md) section 2.2). To change the image for an individual job, users use `cjob add --image`.

Even when both are unset, jobs can be submitted as long as the image can be resolved from the flavor default image or `--image`.

---

## 13. Deployment / StatefulSet YAML

### 13.1 PostgreSQL ConfigMap (Schema Definition)

Source: [`configmap-postgres-schema.yaml`](../k8s/base/configmap-postgres-schema.yaml)

Key design points:
- Schema SQL is stored in a ConfigMap and applied via the PostgreSQL official image's initdb auto-execution mechanism (`/docker-entrypoint-initdb.d/`)
- Uses `IF NOT EXISTS` for safe re-execution during redeployment (idempotency guaranteed)
- For table design details, see [database.md](architecture/database.md)

### 13.2 PostgreSQL StatefulSet

Source: [`postgres/statefulset.yaml`](../k8s/base/postgres/statefulset.yaml)

Key design points:
- Uses Headless Service (`clusterIP: None`) (required for StatefulSet DNS resolution)
- Mounts the `postgres-schema` ConfigMap to `/docker-entrypoint-initdb.d/` for automatic schema initialization
- StorageClass uses a placeholder value (`STORAGE_CLASS`) in base, overridden to match the environment via overlay
- Replica is fixed at 1 (single instance configuration)

### 13.3 Submit API Deployment

Source: [`submit-api/deployment.yaml`](../k8s/base/submit-api/deployment.yaml)

Key design points:
- Stateless, so 2 or more replicas recommended (improved availability)
- Mounts `cli-binary` PVC as ReadOnly, used by CLI binary distribution endpoints (`/v1/cli/*`)
- Liveness / Readiness probes use the `/healthz` endpoint
- Image name is overridden from overlay via Kustomize's `images[]` (base uses short name only)

### 13.4 Dispatcher Deployment

Source: [`dispatcher/deployment.yaml`](../k8s/base/dispatcher/deployment.yaml)

Key design points:
- Replica fixed at 1 (multiple replicas would cause duplicate dispatching)
- Liveness probe uses file timestamp method: the main loop touches `/tmp/liveness` after dispatching each job and upon completion of each cycle, and if neither makes progress for 120 seconds or more, the loop is considered stopped and a restart is triggered. Increasing `DISPATCH_BATCH_SIZE` does not require changing the threshold (see [dispatcher.md](architecture/dispatcher.md) §2.1)
- Uses `dispatcher-sa` (shared with Watcher, see §9)

### 13.5 Watcher Deployment

Source: [`watcher/deployment.yaml`](../k8s/base/watcher/deployment.yaml)

Key design points:
- Replica fixed at 1 (multiple replicas would cause duplicate DB updates)
- Liveness probe uses file timestamp method: `/tmp/liveness` is touched before the main loop starts and upon completion of each cycle, and if the last update remains 120 seconds or more in the past, the loop is considered stopped and a restart is triggered
- The Liveness probe uses `periodSeconds: 10` / `failureThreshold: 3`. This keeps the detection of a stoppage within 150 seconds (120 + 10 × 3) so that the Watcher can recover before the K8s Job TTL (300 seconds) expires (see "Relationship between `ttlSecondsAfterFinished` and Watcher downtime" in [watcher.md](architecture/watcher.md) §3). On the other hand, if one cycle including the wait takes longer than about 140 seconds, the Watcher is restarted even though it is working normally
- Specifies `serviceAccountName: dispatcher-sa` to share the ServiceAccount with Dispatcher (see §9)
- Resource settings: `requests.memory: 128Mi` / `limits.memory: 1Gi`. Pagination and lightweight dataclass conversion of K8s Job fetches (see [watcher.md](architecture/watcher.md) §5) keep steady-state memory usage under 256Mi, but the limit is set to 1Gi as a safety margin for bursts with thousands of concurrent Jobs

---

## 14. Image Restriction via Kyverno

Restricts images usable by Job Pods and prevents users from overriding images.
Uses Kyverno ClusterPolicy to reject images not on the allowlist for Jobs in user namespaces.

### 14.1 Kyverno Installation

```bash
helm repo add kyverno https://kyverno.github.io/kyverno/
helm repo update
helm upgrade kyverno kyverno/kyverno -n kyverno --install --create-namespace --version 3.7.1
```

### 14.2 Applying the ClusterPolicy

Only allows images starting with `your-registry/cjob-*`.
Only Jobs in user namespaces (labeled `cjob.io/user-namespace: "true"`) are targeted; system components in the `cjob-system` namespace are unaffected.

```yaml
apiVersion: kyverno.io/v1
kind: ClusterPolicy
metadata:
  name: restrict-job-image
spec:
  validationFailureAction: Enforce
  rules:
    - name: allowed-images
      match:
        resources:
          kinds: ["Job"]
          namespaceSelector:
            matchLabels:
              cjob.io/user-namespace: "true"
      validate:
        message: "Unauthorized image. Only images matching your-registry/cjob-* are allowed."
        pattern:
          spec:
            template:
              spec:
                containers:
                  - image: "your-registry/cjob-*"
```

```bash
kubectl apply -f policies/restrict-job-image.yaml
```

### 14.3 Relationship with Flavor Default Images

The Job Pod image is resolved in the order `--image` > flavor default image > submitting Pod's image ([api.md](architecture/api.md) section 2.2). The Submit API holds no list of allowed images; enforcement is consolidated into this policy.

Consequently, setting an image outside the allowed pattern in `image` of `RESOURCE_FLAVORS` means that **jobs submitted to that flavor are accepted but then rejected by admission at dispatch time and become FAILED with a `last_error`**. Since no error occurs at submission time, the administrator only finds out when a user reports it.

When adding or changing a flavor default image, always verify that the image name matches this policy's allowed pattern (for the procedure, see [operations.md](operations.md) section 8). The same applies when a user specifies an image outside the allowed pattern with `cjob add --image`: it fails after dispatch.

---

## 15. Kueue Installation

Download the manifests:

```bash
curl -L -o kueue-manifests.yaml https://github.com/kubernetes-sigs/kueue/releases/download/v0.16.4/manifests.yaml
```

Find the kueue-manager-config ConfigMap in the file and modify the integrations section of controller_manager_config.yaml. Without this change, all resources in namespaces where Kueue Queues are applied will be managed by Kueue. For example, if JupyterHub user namespaces are targeted by Kueue, Notebook Pods will also be subject to Kueue management and will fail to start.

```yaml
integrations:
  frameworks:
    - "batch/job"
    # - Pos # ← Remove Pod, Deployment, etc. from scope
```

Add the following `featureGates` at the top level of the same `controller_manager_config.yaml` (the same level as `integrations`). This prevents tasks running on healthy nodes from being evicted when a node stops (see [architecture/kueue.md](architecture/kueue.md) §1.4).

```yaml
featureGates:
  TASFailedNodeReplacementFailFast: false
  TASReplaceNodeOnPodTermination: false
```

Feature gates can also be specified with the Deployment's `--feature-gates` startup argument, but do not use it. If both are specified, kueue-controller-manager does not start.

### 15.1 Prometheus Metrics Scrape Configuration

#### CJob Application Metrics

Submit API, Watcher, and Dispatcher have `prometheus.io/scrape` annotations in their Pod templates. In Prometheus environments using annotation-based discovery, this alone enables automatic scraping.

In environments using Prometheus Operator, add the `base/prometheus-operator` directory to the overlay resources (see `overlay-example/kustomization.yaml`).

| Resource | File | Target | Port | Path |
|---|---|---|---|---|
| ServiceMonitor `submit-api` | `prometheus-operator/servicemonitor-submit-api.yaml` | Submit API Service | `http` (8080) | `/metrics` |
| PodMonitor `watcher` | `prometheus-operator/podmonitor-watcher.yaml` | Watcher Pod | `metrics` (9090) | `/metrics` |
| PodMonitor `dispatcher` | `prometheus-operator/podmonitor-dispatcher.yaml` | Dispatcher Pod | `metrics` (9090) | `/metrics` |

Verify that Prometheus Operator's `serviceMonitorNamespaceSelector` / `podMonitorNamespaceSelector` includes the `cjob-system` namespace in its monitoring targets.

After applying, search for `cjob_jobs_submitted_total` in Grafana's Explore view to verify that metrics are displayed.

#### Kueue Metrics

Create a ServiceMonitor for collecting Kueue metrics with Prometheus. Without this, Kueue-related panels in the Grafana dashboard will not be displayed.

```bash
kubectl apply --server-side -f https://github.com/kubernetes-sigs/kueue/releases/download/v0.16.4/prometheus.yaml
```

After applying, search for `kueue_pending_workloads` in Grafana's Explore view to verify that metrics are displayed.

### 15.2 Enabling ClusterQueue Resource Metrics

Enable ClusterQueue resource metrics to display CPU/GPU usage gauges in the Grafana dashboard. This setting exposes `kueue_cluster_queue_resource_usage` / `kueue_cluster_queue_nominal_quota` metrics to Prometheus.

```bash
kubectl edit configmap kueue-manager-config -n kueue-system
```

Add `enableClusterQueueResources: true` to the `metrics` section of `controller_manager_config.yaml`:

```yaml
metrics:
  enableClusterQueueResources: true
```

After the change, restart kueue-controller-manager:

```bash
kubectl rollout restart deployment kueue-controller-manager -n kueue-system
```

Verify enablement by searching for `kueue_cluster_queue_resource_usage` in Grafana's Explore view and confirming that metrics are displayed.

### 15.3 Creating Kueue Resources

The Topology, ResourceFlavor, and ClusterQueue YAML files are intentionally not shipped with this repository. Values such as `nominalQuota`, `nodeLabels`, `nodeTaints`, and flavor names depend on each cluster's node topology, and shipping defaults would risk operators applying them blindly and running with misconfigured quotas. Administrators are expected to author these manifests per environment.

Refer to [architecture/kueue.md](architecture/kueue.md) for templates and worked examples:

- §1 ResourceFlavor — naming rules, templates, and worked examples for CPU / GPU nodes, and Topology (§1.4)
- §2 ClusterQueue — template, how to set `nominalQuota` per flavor, and the design rationale for `queueingStrategy` / `preemption`

LocalQueue is created per user namespace and is covered by the namespace setup script in §11 (not discussed here).

Apply the manifests you wrote:

```bash
# Replace with the paths to the files you authored
kubectl apply -f <path-to-topology.yaml>
kubectl apply -f <path-to-resource-flavor.yaml>
kubectl apply -f <path-to-cluster-queue.yaml>
```

Create the referenced resources first (the ClusterQueue references the ResourceFlavors, and the ResourceFlavors reference the Topology). Set `topologyName` on the ResourceFlavor of every flavor included in the ClusterQueue. If even one lacks it, no jobs are admitted for the flavors that have `topologyName` (see [architecture/kueue.md](architecture/kueue.md) §1.4). After applying, run `cjobctl cluster show-quota` and confirm that the ClusterQueue nominalQuota matches your intent. See §16.3 for the procedure to add a flavor later.

---

## 16. Preparing Compute Nodes

Apply the common key `cjob.io/flavor` label to compute nodes with the flavor name as the value. This label must match the Kueue ResourceFlavor's `nodeLabels` and the `label_selector` in ConfigMap `RESOURCE_FLAVORS`. Using the same key across all flavors allows Kueue to detect cross-flavor conflicts and prevent scheduling to the wrong flavor. The taint value is configured via `JOB_NODE_TAINT` in ConfigMap `cjob-config` (default: `role=computing:NoSchedule`).

**Important:** The ConfigMap `JOB_NODE_TAINT`, Kueue ResourceFlavor `nodeTaints`, and node Taint must all have the same value. Mismatches will prevent Job Pods from being scheduled.

**Compute nodes are dedicated to cjob:** Do not place Pods other than cjob jobs and DaemonSets on compute nodes (see [architecture/prerequisites.md](architecture/prerequisites.md) §1). Sharing nodes with non-cjob workloads is not supported. The taint can be omitted only if another method (such as restrictions by an admission policy) guarantees that no non-cjob Pods are placed on them. To omit it, set `JOB_NODE_TAINT` to an empty string, omit `nodeTaints` and `tolerations` from the Kueue ResourceFlavor, and do not apply taints to nodes.

### maxPods Adjustment

The kubelet default `maxPods` is 110, and this limit may be reached when launching many Job Pods simultaneously. Adjust the kubelet configuration on each compute node as needed.

1. **Edit the kubelet configuration file** (usually `/var/lib/kubelet/config.yaml`)

   ```yaml
   maxPods: 135
   ```

2. **Restart kubelet**

   ```bash
   sudo systemctl restart kubelet
   ```

3. **Verify the change**

   ```bash
   kubectl get node <node-name> -o jsonpath='{.status.capacity.pods}'
   ```

**Notes:**

- Even when attempting to allocate all CPU cores on a node to Job Pods, the actual usable core count is reduced by the CPU requests of DaemonSet Pods (calico-node, kube-proxy, etc.). It is recommended to reserve approximately 2-4 cores for system use for stable operation.
- Verify that the Pod CIDR size covers maxPods or more (`/24` = 256 IPs is sufficient).
- In kubeadm environments, local settings may be overwritten during `kubeadm upgrade`, so also set `maxPods` in the `kubelet-config` ConfigMap in `kube-system`. However, ConfigMap changes affect all nodes. To apply only to specific compute nodes, do not modify the ConfigMap; instead, edit only the local configuration on target nodes and reconfigure after each `kubeadm upgrade`.

### 16.1 CPU Nodes

```bash
# Apply label and taint to CPU compute nodes
kubectl label node <node-name> cjob.io/flavor=cpu
kubectl taint node <node-name> role=computing:NoSchedule

# Verify
kubectl get nodes -l cjob.io/flavor=cpu
```

### 16.2 GPU Nodes

GPU nodes use the same key `cjob.io/flavor` as CPU nodes, with the GPU flavor name as the value. Taints use the same value as CPU nodes.

```bash
# Apply label and taint to GPU nodes
kubectl label node <gpu-node-name> cjob.io/flavor=gpu
kubectl taint node <gpu-node-name> role=computing:NoSchedule

# Verify
kubectl get nodes -l cjob.io/flavor=gpu
```

Node routing is controlled by the label value of the common key `cjob.io/flavor`. The Dispatcher sets the flavor's `label_selector` as the `nodeSelector` of the K8s Job, and Kueue schedules it to nodes based on the matching ResourceFlavor's `nodeLabels`.

When compute nodes are added or removed, the Watcher automatically syncs the `node_resources` table, so no configuration changes to the Dispatcher or Submit API are needed.

### 16.3 Adding a New ResourceFlavor

When adding nodes with different CPU architecture or different GPU model, create a new flavor following these steps.

#### 1. Apply Labels and Taints to Nodes

```bash
kubectl label node <node-name> cjob.io/flavor=<flavor-name>    # e.g., cjob.io/flavor=gpu-h100
kubectl taint node <node-name> role=computing:NoSchedule
```

#### 2. Create Kueue ResourceFlavor

```yaml
apiVersion: kueue.x-k8s.io/v1beta2
kind: ResourceFlavor
metadata:
  name: <flavor-name>         # e.g., gpu-h100 (must match the flavor value in DB)
spec:
  nodeLabels:
    cjob.io/flavor: "<flavor-name>"    # Must match the label applied in step 1
  topologyName: cjob-topology       # Required (use the same Topology as the existing flavors)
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

**Important:** If you proceed to step 3 without setting `topologyName`, no jobs of the existing flavors are admitted either (see [architecture/kueue.md](architecture/kueue.md) §1.4). Once `topologyName` is set, the `spec` can no longer be changed. To change it, recreate the ResourceFlavor with the procedure in [operations.md](operations.md) §8.7. Before step 3, confirm that `TOPOLOGYNAME` has a value for every flavor.

```bash
kubectl get resourceflavors -o custom-columns=NAME:.metadata.name,TOPOLOGYNAME:.spec.topologyName
```

#### 3. Add Flavor to ClusterQueue

```bash
kubectl edit clusterqueue cjob-cluster-queue
```

Add a new flavor entry to `spec.resourceGroups[0].flavors`. For flavors without GPU resources, set the `nvidia.com/gpu` nominalQuota to `"0"`.

#### 4. Add Definition to ConfigMap `RESOURCE_FLAVORS`

```bash
# Preferred when cjobctl is available (structural validation applies)
cjobctl config set RESOURCE_FLAVORS --from-file flavors.json

# When not using cjobctl
kubectl edit configmap cjob-config -n cjob-system
```

Add the new flavor definition to the `RESOURCE_FLAVORS` JSON array. For flavors with GPU, specify `gpu_resource_name`. To run that flavor's jobs with an image different from the submitting Pod's, specify `image` (see [operations.md](operations.md) §8.4.1 for what to verify before setting it). When editing directly with `kubectl edit`, the structural validation of `cjobctl config set` ("Schema Constraints for `RESOURCE_FLAVORS`" in [resources.md](architecture/resources.md)) is bypassed, so a definition containing an unknown field only surfaces as a startup failure when the components are restarted.

```json
{"name": "gpu-h100", "label_selector": "cjob.io/flavor=gpu-h100", "gpu_resource_name": "nvidia.com/gpu", "image": "your-registry/cjob-cuda:2.1.0"}
```

#### 5. Restart Components

```bash
kubectl rollout restart deployment submit-api dispatcher watcher -n cjob-system
```

#### 6. Verification

```bash
# Verify node sync (reflected in the next sync cycle)
cjobctl cluster resources

# Verify nominalQuota
cjobctl cluster show-quota

# Verify job submission
cjob add --flavor <flavor-name> -- echo hello
```

---

## 17. Setting Up the Grafana Dashboard

Deploy the Grafana dashboard that lets users check cluster status. See [monitoring.md](architecture/monitoring.md) for the detailed design.

### 17.1 Prerequisites

- Prometheus scraping of Kueue metrics is configured (see §15.1)
- Kueue ClusterQueue resource metrics are enabled (see §15.2)

### 17.2 Creating a Read-Only PostgreSQL User

Create a read-only user for Grafana to connect to the CJob PostgreSQL database.

```bash
kubectl exec -it postgres-0 -n cjob-system -- psql -U cjob -d cjob
```

```sql
CREATE ROLE grafana_reader LOGIN PASSWORD '<secure-password>';
GRANT CONNECT ON DATABASE cjob TO grafana_reader;
GRANT USAGE ON SCHEMA public TO grafana_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO grafana_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO grafana_reader;
```

### 17.3 Adding the Grafana Data Sources

Add a PostgreSQL data source to Grafana (also add Prometheus if it is not registered yet).

1. Open `Connections` > `Data sources` in the Grafana UI
2. Click `Add data source` and select `PostgreSQL`
3. Enter the following values:

| Item | Value |
|---|---|
| Name | `CJob DB` |
| Host URL | `postgres.cjob-system.svc.cluster.local:5432` |
| Database name | `cjob` |
| Username | `grafana_reader` |
| Password | The password set in §17.2 |
| TLS/SSL Mode | `disable` (in-cluster communication) |

4. Click `Save & test` and confirm that `Database Connection OK` is displayed

**Note:** Even when Grafana runs outside the `cjob-system` namespace, the Host URL above can be used as long as it is reachable via in-cluster DNS (`<service>.<namespace>.svc.cluster.local`). To connect from a Grafana instance outside the cluster, set up a route to PostgreSQL via NodePort, Ingress, or similar.

### 17.4 Restricting Grafana User Roles

Because `grafana_reader` has `SELECT` permission on all tables, any user who can run arbitrary SQL in Grafana can directly read the `env_json` column of the `jobs` table (the environment variables captured at job submission). Other users' environment variables may contain secrets, so grant general users only the Grafana **Viewer** role and restrict access to dashboard editing and Explore (arbitrary SQL execution).

### 17.5 Importing the Dashboard

Import `k8s/base/grafana/dashboard-user.json` from the Grafana UI.

1. Open `Dashboards` > `Import` in the Grafana UI
2. Select `dashboard-user.json` under `Upload dashboard JSON file`
3. On the data source selection screen, map `Prometheus` and `CJob DB` to the data sources in your environment
4. Run `Import`

---

## 18. Initial Setup Procedure

Initial setup procedure for a new cluster. Assumes the compute node preparation in §16 is complete.

```bash
# 1. Create the Secret (not managed by Kustomize, so create it manually)
kubectl create namespace cjob-system
kubectl create secret generic postgres-secret -n cjob-system \
  --from-literal=POSTGRES_USER=cjob \
  --from-literal=POSTGRES_PASSWORD='<password>' \
  --from-literal=POSTGRES_DB=cjob

# 2. Prepare the overlay
# Copy k8s/overlay-example/ outside the repository and edit it for your environment
# - kustomization.yaml: base ?ref= (version), image names and tags, StorageClass
# - configmap-cjob-config.yaml: ConfigMap values you want to tune
cp -r k8s/overlay-example /path/to/my-overlay
# Set ?ref= in resources and newTag in images to the same version

# 3. Build and push the system component images
read -r VERSION < VERSION
docker build -t your-registry/cjob-submit-api:${VERSION} -f server/Dockerfile.api server/
docker build -t your-registry/cjob-dispatcher:${VERSION} -f server/Dockerfile.dispatcher server/
docker build -t your-registry/cjob-watcher:${VERSION} -f server/Dockerfile.watcher server/
docker push your-registry/cjob-submit-api:${VERSION}
docker push your-registry/cjob-dispatcher:${VERSION}
docker push your-registry/cjob-watcher:${VERSION}
# The Job Pod (runtime image) uses your-registry/cjob-jupyter:2.1.0 (managed separately)

# 4. Deploy all resources with Kustomize
kubectl apply -k /path/to/my-overlay

# Initializing the DB schema:
# schema.sql in the postgres-schema ConfigMap is mounted at /docker-entrypoint-initdb.d/
# and runs automatically on the first PostgreSQL startup.
# It uses IF NOT EXISTS, so it is safe to re-run on redeployment.

# 5. Create the Kueue resources
#    Install Kueue beforehand with the settings in §15 (integrations and featureGates).
#    The Topology / ResourceFlavor / ClusterQueue YAML is environment-specific, so the administrator creates it.
#    See §15.3 and the templates in architecture/kueue.md.
kubectl apply -f <path-to-topology.yaml>
kubectl apply -f <path-to-resource-flavor.yaml>
kubectl apply -f <path-to-cluster-queue.yaml>

# 6. Install Kyverno and apply the image restriction policy
helm repo add kyverno https://kyverno.github.io/kyverno/
helm repo update
helm upgrade kyverno kyverno/kyverno -n kyverno --install --create-namespace --version 3.7.1
kubectl apply -f policies/restrict-job-image.yaml

# 7. Create each user's namespace (arguments: <namespace-name> <username>)
#    The script is the content of §11 saved to a file (not included in the repository)
<path-to>/create-user-namespace.sh user-alice alice
<path-to>/create-user-namespace.sh user-bob bob

# 8. Deploy the CLI binary (see §4.1)
# For building cjobctl, see "Building the Admin CLI (cjobctl)" in build.md
cargo build --release --target x86_64-unknown-linux-musl --manifest-path cli/Cargo.toml
cjobctl cli deploy --binary ./cli/target/x86_64-unknown-linux-musl/release/cjob --version ${VERSION}
```
