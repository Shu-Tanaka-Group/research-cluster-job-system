> *This document was auto-translated from the [Japanese original](../docs/testing.md) by Claude and may contain errors. Refer to the original for the authoritative content.*

# Testing

## 1. How to Run Tests

### Python (Server)

Run the following from the repository root. It covers both the unit tests and the integration tests (§2), and is the standard way to run the tests.

```bash
uv run --directory server --extra integration --extra api python -m pytest --require-docker
```

With `--require-docker`, the integration tests fail instead of being skipped when Docker cannot be reached.

Only in environments where Docker is not running, run just the unit tests instead. In this case, treat the integration tests as not run.

```bash
uv run --directory server --extra test --extra api python -m pytest -m "not integration"
```

On the first run, `uv` automatically creates a virtual environment and installs dependencies. Running the tests requires the following in addition to the base dependencies.

| Dependency | How to specify | Why it is needed |
|---|---|---|
| `pytest` | `--extra integration` or `--extra test` | Test runner |
| `testcontainers` | `--extra integration` | Starts the PostgreSQL container for the integration tests |
| `fastapi` | `--extra api` | Some tests use FastAPI's HTTPException |
| `httpx2` | `--extra integration` or `--extra test` | Required by Starlette's `TestClient`, which the tests that send HTTP requests to the API use |

> **Note**: Installing packages individually with `uv pip install` does not persist; they are lost when `uv run` re-syncs the virtual environment. Specify them with `--extra` as shown above.

> **Note**: `uv run pytest` may fail with a `Failed to spawn: pytest` error because the entry point script cannot be found. Use `uv run python -m pytest` instead.

### Rust (CLI)

```bash
cd cli
cargo test
```

No additional dependency installation is required.

### Rust (cjobctl)

```bash
cd ctl
cargo test
```

No additional dependency installation is required.

### Automated Runs in CI

[`.github/workflows/test.yml`](../.github/workflows/test.yml) runs the tests above on GitHub Actions in the following cases. It is meant to detect test runs that were skipped locally and failures that arise when multiple PRs are combined; it does not replace running the tests locally.

- When a PR is created or updated
- When `main` is pushed to (merged PRs, and the direct commits described in [Git Conventions](git_conventions.md) §4)

Runs are not filtered by the paths of the changed files. The tests are not limited to each component's directory; for example, some tests read the manifests in `k8s/base/`.

The following three jobs run in parallel on `ubuntu-latest`.

| Job | Tests run |
|---|---|
| `Python` | Unit tests and integration tests (§2) |
| `cjob CLI` | Tests in `cli/` |
| `cjobctl` | Tests in `ctl/` |

The commands are the same as when running locally, except for the following.

- `--locked` is added, so that the run fails if a lock file has not been updated
- Python 3.12 is used, to match the component images (`python:3.12-slim`)
- uv is the same version as the one pinned in each Dockerfile

A test failure does not prevent the PR from being merged (the jobs are not set as required checks). Check the results before merging.

The startup check on a local cluster (§3) is not run in CI.

## 2. Integration Tests (PostgreSQL)

### Prerequisites

- A Docker-compatible runtime (Docker Desktop / Colima) must be running
- When using the default profile of Colima, no environment variables need to be set. If `DOCKER_HOST` is not set and `/var/run/docker.sock` does not exist, `tests/conftest.py` looks for the socket in the following order and uses the first one found
  1. `$COLIMA_HOME/default/docker.sock`
  2. `$XDG_CONFIG_HOME/colima/default/docker.sock`
  3. `~/.config/colima/default/docker.sock`
  4. `~/.colima/default/docker.sock`
- If the socket is in any other location, specify it with environment variables
  ```bash
  export DOCKER_HOST=unix:///path/to/docker.sock
  export TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE=/var/run/docker.sock
  ```

### How to Run

To run them together with the unit tests, use the standard command in §1. To run only the integration tests, add `-m integration`.

```bash
uv run --directory server --extra integration --extra api python -m pytest --require-docker -m integration
```

### Behavior When Docker Cannot Be Reached

| Situation | With `--require-docker` | Without `--require-docker` |
|---|---|---|
| Docker cannot be reached, or `testcontainers` is missing | Fail | Skip (exit code is 0) |
| Docker was reached, but starting the container or creating the tables failed | Fail | Fail |

A skip without `--require-docker` is hard to tell apart from a success, so always add the option when checking for regressions.

If the error message is `Operation not permitted`, Docker is not stopped; the execution environment, such as a sandbox, is denying the connection to the socket.

### How It Works

- `testcontainers[postgres]` automatically starts a PostgreSQL container (`postgres:16-alpine`) at the beginning of the test session
- Each test isolates data via transaction rollback (no need to restart the container). `tests/test_integration_status_races.py`, which commits from several connections, deletes the rows of all tables after each test instead of rolling back
- The container is automatically destroyed at the end of the test session

## 3. Startup Check on a Local Cluster

Apply locally built images and a verification overlay to a disposable local cluster, and check that each component starts and that the results of jobs and their resource usage are recorded.

The tests in §1 do not cover the processing after `load_incluster_config()` in the Dispatcher / Watcher, the startup of the images, the resolution of env by kubelet, RBAC, probes, or the Kustomize composition. This procedure covers them.

### When to Run

- **Before a release** ([versioning.md](versioning.md) Step 7). Run it regardless of what changed, to detect defects caused by base image updates or by combinations of changes
- **Before creating a PR that changes any of the following.** If everything is checked together at release time, it is hard to identify the change that caused a failure
  - `server/src/`
  - `server/pyproject.toml`, `server/uv.lock`, `server/Dockerfile.*`
  - `k8s/base/` (except `grafana/`)
  - `scripts/verify-local-cluster.sh`, `k8s/overlay-local-verify/`

For a PR, decide only by the paths of the changed files. Even in changes unrelated to startup, defects such as those in K8s API calls may first be found by this check.

Whether to verify the behavior altered by the change is decided separately from the paths (see "Verifying Change-Specific Behavior").

### Prerequisites

- The following commands must be available on macOS: `colima` (0.10.3 or later) / `kubectl` / `curl`. `cargo` is also required to verify the behavior of `cjobctl`
- GitHub, Docker Hub, PyPI, and the image registry of Kueue (`registry.k8s.io`) must be reachable
- 4 CPU cores and 8 GiB of memory must be available for a dedicated virtual machine

The default profile of Colima does not need to be running.

Colima uses `~/.config/containerd/config.toml` and `~/.config/buildkit/buildkitd.toml` on the host as the configuration of containerd and BuildKit.

- If the files do not exist, Colima creates them with its defaults. They remain after `down`, so delete them manually if you do not need them
- If they already exist, their contents also apply to the verification cluster. If starting the cluster or building the images fails, check their contents

### How to Run

```bash
scripts/verify-local-cluster.sh all
```

`all` runs `up` → `check` → `down` in order. If a step fails, the script exits and leaves the cluster running for investigation. It takes about 3 to 7 minutes, depending on how long creating the virtual machine takes.

| Subcommand | Description |
|---|---|
| `up` | Creates the cluster, builds the images, and applies Kueue and the verification resources |
| `check` | Applies cjob and verifies the check items. Can be run repeatedly while the cluster is kept |
| `kubectl <args>` | Runs `kubectl` against the verification cluster (for verifying change-specific behavior and investigating failures) |
| `cjobctl <args>` | Builds `ctl/` from the working tree and runs it against the verification cluster (for verifying change-specific behavior) |
| `down` | Deletes the cluster and the container data |

After changing the code, start again from `up`. The DB schema (`configmap-postgres-schema.yaml`) is applied only on the first startup of PostgreSQL, so if the schema was changed, run `down` before `up`.

The following environment variables change the defaults.

| Environment variable | Default | Description |
|---|---|---|
| `K3S_VERSION` | `v1.36.4+k3s1` | Kubernetes version of the cluster, given as a [k3s release tag](https://github.com/k3s-io/k3s/releases). It does not affect an existing cluster, so run `down` first when changing it |
| `STABLE_SECONDS` | `60` | How long to check that nothing restarts, in seconds. Must be 46 or more (to detect a stopped main loop) |

### Check Items

| # | Item | Criteria |
|---|---|---|
| 1 | All components become Ready and do not restart | The rollout of each Deployment completes, and after `STABLE_SECONDS` the Pods have not been replaced and their restart counts are 0. For the Dispatcher / Watcher, the livenessProbe command succeeds and the main loop has completed a cycle within the last 45 seconds (the livenessProbe takes up to 210 seconds to detect a stopped loop, so the modification time of `/tmp/liveness` is checked directly) |
| 2 | The results and usage of jobs are recorded correctly | The jobs in the table below are submitted to the Submit API one at a time from a Pod in a user namespace, and the final status and the usage added by each job are as expected. In addition, Kueue has assigned a node to every job (jobs succeed even when Topology Aware Scheduling is not in effect, so this is checked with the `topologyAssignment` of the Workloads) |
| 3 | The logs show no problems | The logs of all components contain no lines at `WARNING` or higher and no tracebacks. This includes the `Config keys not set in ConfigMap` warning, DB connection errors, and RBAC denials (403) |
| 4 | Components start without the optional keys | After reducing the ConfigMap to `RESOURCE_FLAVORS` only and restarting, all components log the `Config keys not set in ConfigMap` warning and become Ready. For the following 20 seconds (about 2 cycles of the main loop) they do not restart, and the logs contain no lines at `WARNING` or higher other than this warning and no tracebacks |
| 5 | Components do not start without `RESOURCE_FLAVORS` | After removing `RESOURCE_FLAVORS` from the ConfigMap and restarting, all components end up in `CreateContainerConfigError` |

Item 2 submits the following jobs ([`smoke_job.py`](../k8s/overlay-local-verify/smoke_job.py)).

| Job | Final status | Usage added | Additional checks |
|---|---|---|---|
| Job that succeeds (`echo`) | `SUCCEEDED` | 1 Pod | Its standard output is written to the log on the PVC |
| Job that fails (`exit 1`) | `FAILED` | 1 Pod | The usage is added by the completion fallback (`started_at` is null) |
| Job that cannot start (`busybox` image, which has no `/bin/bash`) | `FAILED` | None | — |
| Sweep in which some tasks fail (`completions` 3, `parallelism` 2, only index 0 fails) | `FAILED` | 2 Pods (`parallelism`) | `succeeded_count` is 2, `failed_count` is 1, and `failed_indexes` is `0` |

- The usage of 1 Pod is `time_limit_seconds × resource amount`. See [watcher.md](architecture/watcher.md) §3 Step 2 for the rules on adding usage
- The usage is judged by the difference between the totals (CPU and memory) of `GET /v1/usage` before the submission and after the job finishes. `check` can be run repeatedly on the same cluster, so the totals include earlier runs. The Watcher records the usage no later than in the same transaction as the final status, so there is no need to wait after observing the final status
- If a scan of the Watcher overlaps with the execution of the job that fails, the usage is added on the transition to `RUNNING`, and the never-started check based on the Pod state is not performed on completion. In that case the job is submitted up to 3 times, and the check fails if the never-started check is not performed in any of them

Item 2 targets defects that items 1 and 3 alone cannot detect. `/healthz` of the Submit API connects to neither the DB nor the K8s API, and the Dispatcher does not call the K8s API until it dispatches a job. Being Ready and having no errors in the logs therefore does not mean that the DB connection and RBAC are correct.

When applying cjob, the script also checks that the restart count of PostgreSQL is 0. If applying the schema fails partway, PostgreSQL restarts, skips the rest, and runs with an incomplete schema.

### Verifying Change-Specific Behavior

The check items of `check` are fixed and do not cover the behavior altered by an individual change. They also do not cover the behavior of `cjob` or the RBAC for deleting K8s Jobs (`cjob cancel`, etc.).

Before creating a PR, individually verify the items you intend to verify after applying the change to the production environment, except those that fall under "What Cannot Be Verified", on the cluster that `check` leaves running.

```bash
scripts/verify-local-cluster.sh up
scripts/verify-local-cluster.sh check
# Verify the change-specific behavior here
scripts/verify-local-cluster.sh down
```

`check` restores the components stopped by check item 5 and leaves a working cluster when it finishes. `up` and `check` include the same checks as `all`, so there is no need to run `all` separately. To verify again after fixing only `cli/`, keep the cluster and the `cli-builder` Pod, and repeat the steps below from copying the source. If the output does not reach that of `cjob --version`, the build or the copy has failed, and the previous binary may still be in place.

Always use the `kubectl` and `cjobctl` subcommands of `scripts/verify-local-cluster.sh` to operate the cluster (see "Preventing Accidental Changes to a Live Cluster"). Run the commands below from the repository root after defining the following function. Do not change its name: a short name such as `k` could collide with an alias of `kubectl` and operate a live cluster.

```bash
verify_kubectl() { scripts/verify-local-cluster.sh kubectl "$@"; }
```

**For the behavior of the Submit API**, call the API from the `submit-client` Pod. Use Python, because `curl` is not available (example: [`smoke_job.py`](../k8s/overlay-local-verify/smoke_job.py)).

**For the behavior of `cjob`**, build the CLI inside the cluster and copy it to the `submit-client` Pod. The Pod used for the build is created in `default` so that it does not consume the ResourceQuota of the user namespace. crates.io must be reachable.

```bash
verify_kubectl -n default run cli-builder --image=rust:1-bookworm --restart=Never --command -- sleep infinity
verify_kubectl -n default wait --for=condition=Ready pod/cli-builder --timeout=300s

# Copy the source, build it, and copy the binary
COPYFILE_DISABLE=1 tar --no-xattrs --exclude cli/target -cf - cli |
  verify_kubectl -n default exec -i cli-builder -- tar -xf - -C /tmp &&
  verify_kubectl -n default exec cli-builder -- sh -c 'cd /tmp/cli && cargo build --release --locked' &&
  verify_kubectl -n default exec cli-builder -- cat /tmp/cli/target/release/cjob |
  verify_kubectl -n verify-user exec -i submit-client -- sh -c 'cat > /tmp/cjob && chmod +x /tmp/cjob' &&
  verify_kubectl -n verify-user exec submit-client -- /tmp/cjob --version

# Example: submit a job
verify_kubectl -n verify-user exec submit-client -- sh -c 'cd /home/jovyan && /tmp/cjob add --cpu 100m --memory 64Mi -- true'
```

**To verify the behavior of `cjobctl`**, use the `cjobctl` subcommand. It builds `ctl/` on every run, so there is no need to rebuild after a fix. Do not run an installed `cjobctl` or a binary in `ctl/target/` directly. They read the administrator's kubeconfig and operate a live cluster.

```bash
scripts/verify-local-cluster.sh cjobctl jobs list
scripts/verify-local-cluster.sh cjobctl db migrate
```

Running `check` again reverts changes made by `system stop` and `config set`. Changes to the DB and the ClusterQueue (`weight set`, `cluster set-quota`, etc.) remain, so restore the original values if necessary, or delete the cluster with `down`.

**If you need jobs in a specific state**, prepare them as follows.

- `QUEUED` / `HELD`: A job submitted with `--cpu 2`, which exceeds the free ResourceQuota, is not dispatched and stays `QUEUED`. To make it `HELD`, run `cjob hold` next
- Data created before a fix: To reproduce values that the current API does not accept, update the row of a submitted job with `psql`. Also use this data to verify the SQL to be included in the migration procedures

  ```bash
  verify_kubectl -n cjob-system exec postgres-0 -- psql -U cjob -d cjob -c "<SQL>"
  ```

When verifying that an operation results in an error, also verify that the same operation succeeds with valid values. This distinguishes the error from failures caused by connection or environment problems.

### Configuration

| Item | Description |
|---|---|
| Cluster | k3s (1 node) started with the dedicated Colima profile `cjob-verify`. It is a separate virtual machine from the default profile used by the integration tests (§2) |
| Container runtime | containerd. With the docker runtime (cri-dockerd), `startedAt` of a container that failed to start is set to its creation time, and the Watcher cannot tell that it failed to start ([watcher.md](architecture/watcher.md) §3 Step 2) |
| Images | The files in `server/` that the build needs are copied to the virtual machine and built with `nerdctl` inside it. The copy is needed because no host directory is mounted in the virtual machine. The images are created directly in the containerd namespace that k3s uses (`k8s.io`), so pushing to a registry is not needed |
| Overlay | [`k8s/overlay-local-verify/`](../k8s/overlay-local-verify/kustomization.yaml). Changes the StorageClass to `local-path`, the k3s default, and the accessMode of the `cli-binary` PVC to `ReadWriteOnce` (`local-path` does not support `ReadWriteMany`). `JOB_NODE_TAINT` is empty because the only node is shared with the system components. This is an exception to the assumption that compute nodes are dedicated to cjob ([prerequisites.md](architecture/prerequisites.md) §1), and is limited to the verification cluster |
| Kueue | Uses the same version and `integrations` / `featureGates` settings as [deployment.md](deployment.md) §15 |
| Verification resources | Topology / ResourceFlavor / ClusterQueue (Topology Aware Scheduling is enabled; see [kueue.md](architecture/kueue.md) §1.4), and the user namespace `verify-user` (LocalQueue / ResourceQuota / PVC / submitting Pod). Defined in [`cluster-resources.yaml`](../k8s/overlay-local-verify/cluster-resources.yaml) |

### Preventing Accidental Changes to a Live Cluster

- Only `.local-verify/kubeconfig` (not tracked by Git) is used as the kubeconfig. `~/.kube/config` is neither read nor written
- Before operating the cluster, the `kubectl` / `cjobctl` subcommands and `check` verify that the API server is at `127.0.0.1` and that `colima-cjob-verify` is the only node, and abort otherwise
- The current contexts of Docker and Kubernetes are not changed
- `cjobctl` runs under the following conditions
  - `KUBECONFIG` points to the dedicated kubeconfig. `cjobctl` connects in three ways, the kube crate, `kubectl port-forward` (DB connection), and `kubectl` (`cli` commands), and all of them follow this variable
  - `XDG_CONFIG_HOME` points to `.local-verify/config`, so that the administrator's `~/.config/cjobctl/config.toml` is not read
  - `HTTPS_PROXY` / `https_proxy` are unset, because the kube crate ignores `NO_PROXY` and uses the proxy even when the target is `127.0.0.1`
  - `KUBE_RS_DEBUG_OVERRIDE_URL` / `KUBE_RS_DEBUG_IMPERSONATE_USER` / `KUBE_RS_DEBUG_IMPERSONATE_GROUP` are unset, because the kube crate replaces the target and the user of the kubeconfig with their values. `kubectl` ignores them, so the check of the target cannot detect them
- The deny rules in `.claude/settings.json` (`kubectl` / `cjobctl`) prevent Claude Code from running them directly. The rules match the command name, so they do not prevent running a binary by path, such as `ctl/target/debug/cjobctl`

**Do not run `colima delete --profile cjob-verify` directly.** Without the dedicated `KUBECONFIG`, Colima modifies `~/.kube/config`. Always use `down` for deletion.

### What Cannot Be Verified

The following cannot be verified on this cluster, even by individual verification.

- The contents of the production overlay, and the network, StorageClass, GPU nodes, and Kyverno policies of the production environment
- amd64 images. On an Apple Silicon Mac, arm64 images are built, so dependency problems specific to amd64 cannot be detected
- Behavior that requires multiple nodes, such as Topology Aware Scheduling's assignment across nodes and replacement of a stopped node
- For `cjobctl`, connections through a proxy ([cjobctl.md](architecture/cjobctl.md) §3.3) and output that assumes GPU nodes or multiple nodes
- The usage when a node rejects a Pod. This requires specifying a node without going through the scheduler, which cannot be reproduced from the Submit API
- The distinction from earlier Pods when a K8s Job with the same name is created after `cjob reset`. This requires a new job to fail while the earlier Pod is still terminating, which cannot be reproduced reliably
- Schema migration problems that depend on the amount or contents of the production data. Whether the SQL in the migration procedures succeeds can be verified by reverting to the previous schema with `psql` and then running it

## 4. Test Coverage

### Tested

| Test File | Target | # Tests | Summary |
|---|---|---|---|
| **Python** | | | |
| `tests/test_auth.py` | `api/auth.py::extract_bearer` | 7 | Bearer token extraction. Happy path / no header / empty header / non-Bearer scheme / lowercase bearer, etc. |
| `tests/test_determine_status.py` | `watcher/reconciler.py::determine_status` | 13 | Mapping from K8s Job conditions to DB status. SUCCEEDED / FAILED / RUNNING / DeadlineExceeded / no conditions, etc. |
| `tests/test_build_k8s_job.py` | `dispatcher/k8s_job.py` | 46 | K8s Job manifest generation. Labels / activeDeadlineSeconds not set (regular / sweep) / retries on failure (`backoffLimit` of regular jobs / `backoffLimitPerIndex` set and `backoffLimit` not set for sweeps) / resources / environment variables / volumes / command wrapping / tolerations (default / custom / empty) / CPU limit buffer (multiplier applied / not applied to memory / not applied to GPU / millicores input) / taint parsing (happy path / error cases) / `_extract_k8s_error_message` body parsing (message extraction / fallback to reason / invalid JSON / dict without message) / `create_k8s_job` ApiException classification (403 + exceeded quota → QuotaExceededError / 403 RBAC → PermanentK8sError including message / 429/503 → TemporaryK8sError / 403 without body → PermanentK8sError / 422 → PermanentK8sError) |
| `tests/test_services.py` | All functions in `api/services.py` | 249 | Validation of resource format and range (in submit_job, submit_sweep, set_single, and set_bulk: rejection of CPU / memory that is 0 or less, too large, or malformed and of negative GPU counts, acceptance of the smallest values / validation even without node information / set on a job with an invalid current value) / submit_job (time_limit, including that the upper-limit message follows the configured value / resource-exceeded validation / rejection of requests that combine limits of different nodes / nominalQuota-aware validation / ignoring a nominalQuota that cannot be converted / cpu_millicores / memory_mib settings / exclusion of RUNNING jobs from MAX_QUEUED_JOBS_PER_NAMESPACE count) / list_jobs (including flavor / time_limit_ge / time_limit_lt filters) / get_job / cancel (including HELD) / hold_single & hold_bulk / release_single & release_bulk / set_single & set_bulk (changing each parameter for QUEUED/HELD / skipping RUNNING/SUCCEEDED/CANCELLED / not_found / invalid flavor rejection / GPU-unsupported flavor rejection / resource-exceeded rejection / time_limit-exceeded rejection / simultaneous multi-field changes / preservation of unspecified fields / cpu_millicores/memory_mib update / post-merge validation / validation of all parallel tasks of a sweep / bulk operations / reporting all invalid jobs by reason when a bulk change fails validation) / delete (including HELD skip) / reset (including HELD block) / get_usage (with/without ResourceQuota / namespace isolation) / submit_sweep (including cluster total / number of tasks that fit on each node / nominalQuota-aware validation) / list_flavors (with/without quota / simultaneous node and quota retrieval / flavor default image returned) / image resolution (`--image` precedence / flavor default over fallback / fallback when the flavor has no default / `DEFAULT_FLAVOR` default applied / 400 when nothing resolves / empty string treated as unspecified / old-CLI compatibility (sending only `image`) / flavor default applied for sweep / 400 for sweep) / image re-resolution on set (explicit `--image` / `--image` taking precedence over the flavor default / re-resolution on flavor change / kept when the new flavor has no default / kept when the flavor is unchanged / no change reported when the value is identical / recorded in the `SET` event / not reported on skip / single value reported for bulk / None for bulk when unchanged) / image returned by get_job / Prometheus counters (submission counter incremented on submit_job / submit_sweep / completion counter incremented on cancel / unchanged on skip) |
| `tests/test_reconciler.py` | `watcher/reconciler.py` | 244 | reconcile_cycle status sync (recording started_at / finished_at / last_error / node_name / obtaining completion time when skipping RUNNING / no overwrite of existing values / state still updated and `node_name` fetched again after a failed Pod fetch / no duplicate events or usage when fetching again) / CANCELLED deletion / orphan detection / DELETING phases 1 & 2 / namespace isolation / cumulative consumption addition on RUNNING transition (namespace_daily_usage / per-flavor recording / separate rows for different flavors) / completion fallback for usage recording when RUNNING is skipped (SUCCEEDED / FAILED / sweep parallelism applied / no duplicate for jobs that observed RUNNING) / no usage recorded for never-started jobs (not added on Pod rejection or startup failure / added on failure after running, when `startedAt` is unset, and when the Pod status is stale / added when no Pod exists or fetching Pods fails / Pods of an earlier K8s Job with the same name not counted / for sweeps, not added only when no Pod ever started / same check applied in image pull failure detection / added for sweeps that gained a never-started Pod after the Job list was fetched, based on a Pod that may have run (finished / phase not yet updated / running / being deleted)) / reason for a startup failure recorded in `last_error` (regular jobs and sweeps / not recorded when Pods were only rejected or when some tasks ran / time limit reason not overwritten) / usage recorded for jobs that ran before RUNNING was observed (has-run check from the K8s Job values and Pods for CANCELLED and DELETING / K8s Job values only when fetching Pods fails / `started_at` recorded and status kept / jobs already charged or finished not targeted / no double-counting when the deletion is retried / jobs that started running after the K8s Job list was fetched not requeued / Pod-based check in image pull failure detection) / transition of sweeps to RUNNING on a finished task (transition for succeeded and failed tasks, when only some tasks never started, and when no Pod exists or fetching Pods fails / `started_at` and usage recorded / not targeted by the stall guard / time limit applied while the remaining Pods are not placed / no transition and requeue when no task ever started / regular jobs not targeted) / K8s Job disappearance detection (DISPATCHED/RUNNING → FAILED transition / last_error / finished_at set / DISPATCHED within dispatch grace period spared / FAILED after grace expires / legacy behaviour when dispatched_at is NULL / RUNNING not subject to grace) / terminal state regression guard (blocking FAILED / SUCCEEDED → RUNNING / allowing DISPATCHED → RUNNING forward path) / time limit enforcement (FAILED transition for jobs past the limit / last_error / finished_at / K8s Job deletion / job_events record / failed counter increment / no double-counting of usage / jobs within the limit untouched / naive timestamps read as UTC / job stays RUNNING when deletion fails / started_at NULL not targeted / terminal states not targeted / jobs completed in the same cycle protected / jobs transitioning to RUNNING in the same cycle protected / k8s_job_name fallback to k8s_map / skipped when the name is unknown / sweep jobs / only over-limit jobs affected) / DISPATCHED stall guard (requeue to QUEUED for jobs past the threshold / K8s Job deletion / UNSCHEDULABLE event and payload / requeue counter increment / first backoff / doubling on the second requeue / clamping at the ceiling / exponent clamped for a very large attempt count / retry_count not incremented / no usage recorded / jobs within the threshold not targeted / dispatched_at NULL not targeted / delegated to Step 8 when the K8s Job is absent / job stays DISPATCHED when deletion fails / k8s_job_name fallback to k8s_map / jobs transitioning to RUNNING in the same cycle protected / jobs completed in the same cycle protected / RUNNING jobs not targeted / disabled when the threshold is 0 / naive timestamps read as UTC / only stalled jobs affected / FAILED transition and `last_error` for jobs whose containers keep failing to start / same decision for jobs that failed to start after the Job list was fetched / requeue when a Pod was rejected by its node or when the Pod that failed to start is being deleted) / image pull failure detection (immediate FAILED transition for `InvalidImageName` / before and after the threshold for each of the other reasons / other reasons not targeted / Pods being deleted and Pods of an earlier K8s Job with the same name not targeted / job stays DISPATCHED when deletion fails / FAILED transition when any one Pod of a sweep fails / jobs with a running Pod not targeted / sweeps whose Pod started after the Job list was fetched protected / Pods not fetched when `active` is 0 / no usage recorded / sweeps with a finished task not targeted / disabled when the threshold is 0 or less) / relationship between image pull failure detection and the stall guard (jobs below the threshold excluded from requeue / jobs with an unknown placement time requeued / requeue deferred up to the limit and performed past it when fetching Pods fails / no deferral for jobs whose `active` is 0) / K8s Job deletion result (404 is success, API errors are failures) and timeout setting / the K8s client version in `uv.lock` accepts the timeout value and applies 3 seconds to connecting only / cycle ending on a connection error during deletion (updates of finished jobs kept / remaining deletions, status sync, and K8s Job disappearance detection left to the next cycle / not ended by an API error or by a connection error while fetching Pods) / dispatch grace period measured from the cycle start time / list_cjob_k8s_jobs API error propagation & pagination (`_continue` token propagation / skipping jobs with invalid labels) / LightK8sJob extraction / NamespacePodNodeResolver per-namespace Pod cache (single-fetch reuse / cached empty result on API error / empty result for unknown K8s Jobs / Pods of an earlier K8s Job with the same name kept apart / cache shared by node names and image pull failures / API and connection errors distinguished from no Pods / no fetches for other namespaces after a connection error / fetching continues after an API error) / parse_cpu_millicores / parse_memory_mib / Prometheus counters (completion counter incremented on SUCCEEDED/FAILED transition and K8s Job disappearance) |
| `tests/test_scheduler.py` | 6 functions in `dispatcher/scheduler.py` | 37 | cas_update_to_dispatching / mark_dispatched / mark_failed / reset_stale_dispatching CAS behavior & state transitions / mark_failed Prometheus counter increment (incremented on success / unchanged when no update) / filter_by_resource_quota filtering of dispatch candidates by remaining ResourceQuota (no quota row passes / insufficient CPU/memory/GPU skipped / sweep parallelism multiplied / cycle-level cumulative tracking / mixed namespaces / empty list / count/jobs.batch limit (NULL skipped / sufficient passes / insufficient skipped / cumulative tracking / sweep counts as 1 / resource-sufficient but count-insufficient skipped)) / fetch_dispatchable_jobs fetch_limit parameter validation (DRF path / fallback path) / per-flavor DRF capacity with nominalQuota consideration (capped by nominalQuota / allocatable preferred / no-quota fallback / individual parameters per flavor) / DRF flavor weight per-flavor parameter validation (weight passed as separate field without being multiplied into capacity) |
| `tests/test_dispatcher_main.py` | `dispatcher/main.py::dispatch_one` / `run` | 6 | Retry intervals. On a ResourceQuota race, requeues with twice `RESOURCE_QUOTA_SYNC_INTERVAL_SEC` (without incrementing `retry_count` or marking FAILED) / on a temporary K8s failure, uses `DISPATCH_RETRY_INTERVAL_SEC` as is. `run` is executed for a given number of cycles with external dependencies mocked, to verify when `/tmp/liveness` is touched (after each job dispatch and upon cycle completion / no candidates / dispatch raising an exception) and that the waiting time records are kept across cycles and pruned in every cycle |
| `tests/test_watcher_main.py` | `watcher/main.py::run` | 1 | Executes a single cycle with external dependencies mocked, and verifies that `/tmp/liveness` is touched before the first K8s Job list retrieval and upon cycle completion |
| `tests/test_gap_filling.py` | `dispatcher/scheduler.py::apply_gap_filling` | 17 | Gap-filling filter. Disabled / no stalled jobs / candidate selection by remaining time / no RUNNING jobs / mixed namespaces / remaining time 0 / no candidates / resource exceeded / no quota info / unknown flavor / cumulative tracking / sweep parallelism / no RUNNING + resource conditions / GPU resources / cross-flavor non-interference (GPU stall does not block CPU / independent remaining time per flavor / per-flavor filter) |
| `tests/test_node_bin_packing.py` | `dispatcher/scheduler.py::filter_by_node_capacity` / `NodeWaitTracker` | 55 | Per-node bin-packing pre-check. Disable flag / pass-through when `node_resources` is empty / pass-through when flavor is absent / single-node fit & no-fit / multi-node fit / GPU / memory check / same-cycle cumulative tracking (least-loaded spread) / RUNNING job subtraction (normal node_name / listed nodes only / least-loaded fallback when `node_name` is NULL / even sweep distribution / with remainder) / in-flight subtraction (least-loaded provisional placement for DISPATCHING / DISPATCHED / sweep parallelism distribution) / sweep admit (admit when all pods fit / reject on partial fit / consolidation onto a single node) / flavor isolation / issue #203 scenario reproduction (rejection of the third job under 300Gi × 2 nodes pressure / passing when capacity is freed) / mixed namespaces / protection of waiting jobs (before and after the threshold / sweep / passing candidates within the remaining time / no time condition without `RUNNING` jobs / using the time limits of jobs that will soon be `RUNNING` (dispatched jobs and candidates that passed before or after the waiting job in the same cycle, excluding stalled jobs and other namespaces) / dispatch when capacity is freed / restriction of waiting small jobs / dispatching jobs of the same size together / no restriction of earlier jobs and other namespaces / flavors / exclusion of jobs that cannot be placed / gap filling disabled / continuing the waiting time and pruning the records) |
| `tests/test_resource_utils.py` | `resource_utils.py` | 69 | Parsing CPU, memory, and count strings. Integer / decimal / exponent notation / millicores / Gi / Mi / Ki / Ti / milli-bytes / decimal suffixes / large values / values that cannot be converted. Number of Pods that can be placed on the nodes |
| `tests/test_node_sync.py` | `watcher/node_sync.py::sync_node_resources` | 27 | Node resource sync. Insert / update / delete / delete all / GPU parsing / data preservation on API error / label selector / failed-flavor data preservation on partial failure / old-node deletion for successful flavors on partial failure / DaemonSet Pod request subtraction (single Pod / multiple Pods summed / multiple containers summed / non-DaemonSet Pods excluded / Pods without owner references excluded / Succeeded/Failed/Unknown phases excluded / Pending phase counted / containers with no requests treated as 0 / clamped to 0 / independent aggregation per node / data preservation on Pod retrieval API error / not applied to GPU / paginated fetch via `_continue` token) |
| `tests/test_quota_sync.py` | `watcher/quota_sync.py::sync_flavor_quotas` | 7 | Flavor quota sync. Insert / multiple flavors / update / delete / data preservation on API error / empty resourceGroups / ClusterQueue name setting |
| `tests/test_resource_quota_sync.py` | `watcher/resource_quota_sync.py::sync_resource_quotas` | 21 | ResourceQuota sync. Insert into user namespace / value update / row deletion when user namespace is removed / row deletion when no ResourceQuota / data preservation on namespace list API error / data preservation on ResourceQuota list API error / delete all when no user namespaces / CPU & memory parsing / GPU resource name retrieval / field_selector setting / USER_NAMESPACE_LABEL setting / exclusion of non-user namespaces / tracking of namespaces with no jobs / count/jobs.batch sync (with value / NULL when no value / update on re-sync) / values normalized to decimal suffixes / keeping the row of a namespace with a value that cannot be converted or does not fit in `INTEGER` while the sync continues for other namespaces |
| `tests/test_app.py` | `api/app.py::create_app` | 5 | API schema endpoints (`/openapi.json` / `/docs` / `/docs/oauth2-redirect` / `/redoc`) return 404 / the endpoints that do not require authentication match the list in [auth_policy.md](auth_policy.md) §7.3 |
| `tests/test_cli_endpoints.py` | CLI distribution endpoints in `api/routes.py` | 17 | Validation of `/v1/cli/version` / `/v1/cli/versions` / `/v1/cli/download` happy paths / 404 / no authentication required / version sorting / version-specified download / exclusion of invalid directories / rejection of invalid version strings (path traversal prevention) |
| `tests/test_config.py` | `config.py::FlavorDefinition` / `Settings.flavors` | 10 | Flavor definition schema. Required fields only / with GPU / with `image` / `image` defaulting to None / `image` given as null / rejection of unknown fields (`extra="forbid"`) / missing required field / JSON parsing of `RESOURCE_FLAVORS` and `get_flavor_definition` / failure when accessing `flavors` with an unknown field / validity of the default value |
| `tests/test_deployment_config.py` | Key lists and `warn_missing_config_keys` in `config.py` / manifests in `k8s/base` and `k8s/overlay-local-verify` / startup of each component / constants of `scripts/verify-local-cluster.sh` / the CI workflow / ResourceFlavor examples in the specifications | 37 | Per-component checks (key list matches the `configMapKeyRef` entries of the Deployment / env name equals the ConfigMap key name / only `RESOURCE_FLAVORS` lacks `optional` / `secretKeyRef` entries are required / injected keys exist in the base ConfigMap) / code defaults match the base ConfigMap values / warning for keys that were not injected (logs key name and default, does not report keys out of scope, no warning when all keys are set) / startup of each component with env built from the manifests (no warning with the base ConfigMap / starts with defaults and logs a warning even when all optional keys are missing). Dispatcher / Watcher are covered up to the point of connecting to K8s (`load_incluster_config()`) / livenessProbe of Dispatcher and Watcher (the file it checks matches `LIVENESS_PATH` / the cycle interval is at most half the threshold) / the sum of the Watcher's maximum liveness detection time and Pod restart time is shorter than the K8s Job TTL / constants of the startup check script (§3) (the Kueue version and feature gates match the specification / the cycle interval is at most half of `MAX_LOOP_AGE`) / every ResourceFlavor in the specification examples and in the startup check references the Topology in [kueue.md](architecture/kueue.md) §1.4 / the uv and Python versions in CI match each Dockerfile |
| `tests/test_cluster_totals.py` | `dispatcher/scheduler.py::_fetch_flavor_caps` / `estimate_available_cluster_resources` | 8 | Per-flavor capacity retrieval for DRF normalization. Empty table / single node / multiple nodes summed / capacity cap by nominalQuota (weight not multiplied into capacity, passed as separate field) / individual capacity per flavor / default weight when no quota / ignoring a nominalQuota that cannot be converted while keeping its weight. Omitting a flavor that cannot be converted when estimating available resources |
| `tests/test_integration_scheduler.py` | 7 functions in `dispatcher/scheduler.py` (integration tests) | 41 | Integration tests using a PostgreSQL container. `_cleanup_old_usage` (deletion outside retention period / boundary date) / `increment_retry` (retry_after setting / retry_count increment / no-op for non-DISPATCHING) / `defer_to_queue` (DISPATCHING → QUEUED transition / retry_after in future / retry_count preserved / no-op for non-DISPATCHING / CANCELLED preserved / DEFERRED JobEvent recorded / no event when no update) / `fetch_stalled_jobs` (detection exceeding threshold / exclusion of recent dispatches / exclusion of non-DISPATCHED / detection of QUEUED jobs requeued by the stall guard and waiting out their backoff / exclusion of backoffs with unschedulable_count 0 / exclusion once the backoff has elapsed / exclusion of QUEUED jobs without retry_after) / `estimate_shortest_remaining` (shortest remaining time / no RUNNING / namespace/flavor scope) / `fetch_dispatchable_jobs` (fallback namespace order / budget exceeded / DRF usage priority / round-robin / weight amplification / flavor budget / weight=0 excluded / in-flight score reflected / in-flight BIGINT overflow avoidance / DRF calculation with a zero-capacity flavor / retry_after exclusion / automatic deletion of old usage / submission order within a round) / `filter_by_node_capacity` (a large job is not overtaken / a dispatched job causes the restriction until it stalls) |
| `tests/test_integration_status_races.py` | `watcher/reconciler.py::reconcile_cycle` / `dispatcher/main.py::run` / cancel, hold, release, set, delete, reset, and submission in `api/services.py` (integration tests) | 72 | Conflicts where another connection changes the state between the read and the update. For each of the Watcher's Steps 4 (transitions to RUNNING / SUCCEEDED, transition of a sweep to RUNNING on a finished task, sweep progress, fetching `node_name` again), 8, 9, 10, and 11: `CANCELLED` / `DELETING` is not overwritten and no event, usage, or counter is recorded / the cycle continues even if the row was deleted / each job is committed separately when there is no conflict / the K8s Job is deleted in the next cycle / when a cancelled job is reset while its usage is being recorded, the K8s Job is kept and usage is added only once in the next cycle / usage is committed before the K8s Job is deleted / no row lock remains during later K8s API calls (after an update took effect, and after an update waited for a lock and did not take effect) / when a candidate job is deleted during a Dispatcher cycle (before the CAS, and after the CAS commit), it is skipped without creating a K8s Job or logging an error, and the remaining candidates are dispatched / cancel, hold, and release do not overwrite a change made first / cancel still takes effect after `QUEUED` → `DISPATCHING` / `hold --all` does not report a job that was dispatched first as held / set does not lose the change of another set made at the same time and reflects it in the event, validates the combination that includes the change of the other set, leaves a job that was dispatched first unchanged and returns it as `skipped`, returns a job deleted at the same time as `not_found` while keeping the changes to the other jobs in a bulk change, does not lock a job in a state that cannot be modified, and undoes the changes to all jobs in a bulk change if any job fails validation / submission (job and sweep) and reset are serialized and the later side gets 409, also in a namespace that has no counter row, without making other namespaces wait / a Watcher with outdated information neither deletes a job submitted after another Watcher finished the reset cleanup nor resets the counter / submission waits for the cleanup to complete / delete does not delete a job that was reset at the same time, reports a job that finished after the deletion was attempted as `running`, and with `--all` can delete more jobs than PostgreSQL's limit on the number of parameters |
| **Rust** | | | |
| `src/job_ids.rs` | `parse_job_ids` | 7 | Parsing job ID expressions (single / range / list / combination / deduplication / error) |
| `src/config.rs` | User configuration file | 10 | Reading and writing the configuration file / operations on the environment variable exclusion list |
| `src/main.rs` | `parse_duration` / `parse_time_limit_range` / `shell_quote` / `pick_fallback_image` / `task_limit_cpu`, etc. | 44 | Parsing time specifications (seconds / s / m / h / d suffixes / whitespace / invalid values / overflow) / parsing time_limit range specifications (h / m / d / mixed units / seconds / open-ended / no colon / empty range / invalid values / lower-bound >= upper-bound error) / obtaining the submitting Pod image (`CJOB_IMAGE` preferred / `JUPYTER_IMAGE` fallback / empty string treated as unset / None when both are unset) / TASK LIMIT of `cjob flavor info` (choosing the smaller of the node limit and the quota / displaying whole cores and millicores / rounding memory down / displayed values do not exceed the limit / displaying `-` for quotas that cannot be converted and when there is no node information) |
| `src/quantity.rs` | `parse_cpu_to_millicores` / `parse_count` / `parse_memory_to_mib` | 4 | Converting CPU, count, and memory quantities by the same rules as the Submit API (integers / decimals / all suffixes / rounding up) / values that cannot be converted / the files in `cli/` and `ctl/` are identical |
| `src/display.rs` | `format_duration` / `format_time_limit` | 16 | Time display formatting (days / hours / minutes) / remaining time calculation for RUNNING / non-RUNNING / fallback for invalid dates |
| **Rust (cjobctl)** | | | |
| `src/config.rs` | Loading `DatabaseConfig` | 2 | Configuration file with `password` (backward compatibility) / configuration file with `password` omitted |
| `src/quantity.rs` | `parse_cpu_to_millicores` / `parse_count` / `parse_memory_to_mib` | 4 | Identical to `cli/src/quantity.rs` |
| `src/cmd/cluster.rs` | `format_quota_usage` | 2 | ClusterQueue usage rate (calculation for CPU, memory, and GPU / quota of 0 / values that cannot be converted) |
| `src/cmd/usage.rs` | `parse_quota` | 2 | Converting quotas for the DRF computation (units, same rounding up as the Dispatcher / error for values that cannot be converted) |
| `src/cmd/cli_deploy.rs` | `run` (validation) | 4 | Error on --release + pre-release / validation order for stable and pre-release × release flag |
| `src/cmd/cli_list.rs` | `parse_versions` / `sort_versions` | 9 | Parsing ls output (latest excluded / empty input / unparseable entries) / sorting (descending / pre-release priority / reproducing the design doc output example) |
| `src/cmd/cli_set_latest.rs` | `run` (validation) | 2 | Rejection of pre-release versions (beta / rc) |
| `src/cmd/jobs.rs` | `parse_sort_field` / `format_time_limit` / `CANCELLABLE_STATUSES` | 15 | Parsing sort fields (valid values / case-insensitive / unknown values / values not available for the command) / displaying `time_limit` (remaining time for RUNNING / limit exceeded / no `started_at` / non-RUNNING) / the cancellable statuses match the Submit API's definition |
| `src/cmd/config/set.rs` | `validate_resource_flavors` / `validate_against_configmap` / `CONFIG_KEYS` | 44 | Structural validation of `RESOURCE_FLAVORS`. Success cases (names returned in definition order / `gpu_resource_name` omitted or null / `image` specified, omitted, or null / multi-line ConfigMap value) / invalid JSON / non-array / empty array / non-object element / required field missing, empty, or non-string / empty `gpu_resource_name` / empty or non-string `image` / unknown field / duplicate `name` / `label_selector` form (no `=`, two `=`, one side empty) / all violations reported together. Consistency with `DEFAULT_FLAVOR` (when setting `RESOURCE_FLAVORS`: match, mismatch, warning when unset, surrounding whitespace ignored; when setting `DEFAULT_FLAVOR`: match, mismatch, warning and skip when `RESOURCE_FLAVORS` is unset or broken) / verification that `USAGE_RETENTION_DAYS` and `FAIR_SHARE_WINDOW_DAYS` are 1 or higher (rejected regardless of the state of the counterpart key, lower bound of 1 accepted, recovery from a state where both keys are 0 or less) / verification of `USAGE_RETENTION_DAYS >= FAIR_SHARE_WINDOW_DAYS` (accepted (including equality) and rejected when setting each key, comparison with the code default when the counterpart key is unset, warning and skip when it is unparseable, surrounding whitespace ignored, no value range indicated when the retention days are 0 or less, match between the cjobctl-side defaults and the base ConfigMap) / unrelated keys pass through / consistency between `CONFIG_KEYS` and `k8s/base` (every key in the base ConfigMap is registered / the Deployments of the restart targets actually inject the key) |

**Total: Python 876 + Python integration 113 + Rust (cli) 81 + Rust (cjobctl) 87 = 1157 tests**

### Not Tested

| Target | Reason |
|---|---|
| `api/routes.py` | Testable with FastAPI TestClient, but business logic is already covered by services.py tests. HTTP status codes, authentication, and JSON serialization are not validated. |
| `dispatcher/main.py::run` (except liveness touches) | Main loop. Depends on K8s `load_incluster_config()` and signal handling, making unit testing difficult. Startup and the processing of one job are checked in §3. |
| `watcher/main.py` (except liveness touches) | Same as above. |
| `cli/src/client.rs` | HTTP client. Testing requires adding a mock library such as httpmock. |
| `ctl/src/cmd/usage.rs::quota` | Only displays DB SELECT + K8s namespace list cross-referenced results. No pure functions suitable for testing. |

## 5. Technical Constraints of the Test Infrastructure

### Use of SQLite In-Memory DB

Python tests use a SQLite in-memory DB (`sqlite:///:memory:`). The following measures are applied in `conftest.py` to ensure compatibility with PostgreSQL-specific features.

- **JSONB → JSON conversion**: The JSONB type of `jobs.env_json` and `job_events.payload_json` is replaced with JSON.
- **BigInteger → Integer conversion**: The BIGSERIAL (autoincrement) of `job_events.id` is converted to a SQLite-compatible Integer.
- **Registering the NOW() function**: `NOW()` used in raw SQL for `mark_dispatched` / `mark_failed`, etc. is registered as a SQLite user-defined function.
- **Mocking allocate_job_id**: The `ON CONFLICT ... DO UPDATE ... RETURNING` syntax is PostgreSQL-specific and is replaced with a mock (only in `test_services.py`).
- **Suppressing JobEvent insertion**: In `test_services.py`, `session.add` is filtered to work around the BIGSERIAL issue with JobEvent.

Due to these constraints, functions containing PostgreSQL-specific raw SQL are excluded from SQLite tests. These functions are covered by integration tests using `testcontainers[postgres]` (§2).
