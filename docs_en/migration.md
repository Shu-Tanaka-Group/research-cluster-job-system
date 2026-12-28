> *This document was auto-translated from the [Japanese original](../docs/migration.md) by Claude and may contain errors. Refer to the original for the authoritative content.*

# Version Migration Procedures

Standard procedures for updating a running CJob system to a new version. Skip unnecessary steps depending on the nature of the changes.

> **Step ordering principle**: Each step is ordered based on dependencies. When one step's output is required by another step, prepare the output first.
>
> - Build and push images → Update and apply Kustomize tags (do not reference tags that do not exist yet)
> - Build cjobctl → Run DB migration (execute with the new migration logic)

When deploying multiple PRs together, the `/deploy-runbook` skill can generate a runbook for the target range. It derives the required work from the actual `git diff`, cross-checks it against [unreleased.md](migration/unreleased.md) and the Post-apply actions of merged PRs to detect omissions, and outputs an execution order with conditional steps already resolved.

## Prerequisites

- Repository has been cloned
- Overlay has been created (see [deployment.md](deployment.md) §17)
- Cluster is accessible via `kubectl`
- Docker is available for building and pushing images

## Step 1: Update Repository and Review Diff

```bash
cd /path/to/stg-cluster-job-system
git fetch && git checkout <VERSION>
```

If your overlay references base by Git URL, cloning the repository is not required for the apply itself, but it is still needed for the image build in Step 2 and the CLI build in Step 3.

Check whether any keys have been added to the base ConfigMap. If there are additions, decide whether to reflect tuned values in the overlay's `configmap-cjob-config.yaml` or leave them at their default values.

```bash
git diff <old-tag>...<new-tag> -- k8s/base/configmap-cjob-config.yaml
```

## Step 2: Build and Push Images

Run this step if there are changes to server components (Python). Check for changes with the following command.

```bash
git diff <old-tag>...<new-tag> -- server/src/ server/pyproject.toml server/uv.lock 'server/Dockerfile.*'
```

In `server/pyproject.toml` and `server/uv.lock`, the `version` of cjob itself changes with every release. Any other difference is a dependency change and requires building all components even if `server/src/` is unchanged (see [build.md](build.md)).

```bash
read -r VERSION < VERSION

# Build and push only the components that have changed
docker build -t your-registry/cjob-submit-api:${VERSION} -f server/Dockerfile.api server/
docker build -t your-registry/cjob-dispatcher:${VERSION} -f server/Dockerfile.dispatcher server/
docker build -t your-registry/cjob-watcher:${VERSION} -f server/Dockerfile.watcher server/

docker push your-registry/cjob-submit-api:${VERSION}
docker push your-registry/cjob-dispatcher:${VERSION}
docker push your-registry/cjob-watcher:${VERSION}
```

If there are no changes to server components, retag and push the existing images.

```bash
read -r VERSION < VERSION

# Example for Submit API. Do the same for other components.
docker tag your-registry/cjob-submit-api:${OLD_VERSION} your-registry/cjob-submit-api:${VERSION}
docker push your-registry/cjob-submit-api:${VERSION}
```

## Step 3: Build CLI / Admin Tools

### 3.1 cjobctl (Admin PC)

Build if there are changes in `ctl/`, **or if you are running a DB schema update (Step 5)**.

```bash
cd ctl/
cargo build --release
```

### 3.2 cjob CLI (for user distribution)

Build if there are changes in `cli/`. See [build.md](build.md) for cross-compilation details.

```bash
cd cli/
cargo build --release --target x86_64-unknown-linux-musl
```

## Step 4: Apply K8s Resources

Update the overlay's `kustomization.yaml` to the new version (confirm that the image has been pushed in Step 2 before doing this). **There are two places to update, and they must be set to the same version.**

| Location | Content |
|---|---|
| `?ref=` in `resources` | Version of base (Deployment / ConfigMap / RBAC, etc.) |
| `newTag` in `images` | Container image tag |

Updating only `newTag` pairs the new images with the previous version's Deployment / ConfigMap. Features that require a new ConfigMap key are then silently disabled, so this does not surface as a failure.

```bash
# After updating, confirm that the two match
grep -E '\?ref=|newTag:' /path/to/my-overlay/kustomization.yaml
```

For an overlay that references base by relative path, the `git checkout <VERSION>` in Step 1 switches the base version instead of `?ref=`.

```bash
kubectl apply -k /path/to/my-overlay
```

This updates ConfigMaps, RBAC, Deployments, and other resources all at once. If the Deployment's image tag has changed, a rolling update is performed automatically.

> The `postgres-schema` ConfigMap is only executed on the initial PostgreSQL startup. For existing databases, apply changes using `cjobctl db migrate` in Step 5.

If there are changes to Kyverno policies, apply them individually since they are not managed by Kustomize.

**Note on deployment order**: If there are data dependencies between components, deploy the data-producing side first. For example, if the Watcher writes data to the DB and the Dispatcher or Submit API reads that data, deploy the Watcher first. If there are no dependencies, order does not matter.

```bash
kubectl rollout status deployment/watcher -n cjob-system
kubectl rollout status deployment/dispatcher -n cjob-system
kubectl rollout status deployment/submit-api -n cjob-system
```

## Step 5: Update DB Schema

Run this step if there are additions to tables or columns. This can be executed idempotently via `CREATE TABLE IF NOT EXISTS` / `ADD COLUMN IF NOT EXISTS`. Use the new `cjobctl` built in Step 3.

```bash
cjobctl db migrate
```

## Step 6: Distribute cjob CLI

If you built the CLI in Step 3.2, deploy the binary to the PVC using `cjobctl cli deploy`. Users can self-update using `cjob update`.

```bash
read -r VERSION < VERSION
cjobctl cli deploy --binary ./target/x86_64-unknown-linux-musl/release/cjob --version ${VERSION}
```

## Step 7: Verify Operation

```bash
# Component status
cjobctl system status

# Job submission test
cjob add --cpu 1 --memory 1Gi -- echo "upgrade test"
cjob list
```

If there are version-specific verification items, refer to the PR's Test plan or the version-specific migration procedure.

## Version-Specific Migration Procedures

For versions that require additional work beyond the standard procedure, version-specific migration procedures are provided in the `docs_en/migration/` directory. When updating to such a version, refer to these alongside the standard procedures. Files may not exist for versions with minor changes.

- [v1.17.0](migration/v1.17.0.md) — Raise K8s minimum version to v1.29, add `WATCHER_IMAGE_PULL_TIMEOUT_SEC`, check usage retention days and invalid resource requests, Grafana re-import
- [v1.16.0](migration/v1.16.0.md) — Apply the DB schema before Step 4, add `WATCHER_DISPATCH_TIMEOUT_SEC` / `WATCHER_DISPATCH_BACKOFF_MAX_SEC`, verify `RESOURCE_FLAVORS` beforehand, mandatory cjob CLI redistribution, Grafana re-import
- [v1.15.0](migration/v1.15.0.md) — Re-import Grafana dashboards, add `NODE_BIN_PACKING_ENABLED`, formalize K8s minimum version v1.26
- [v1.14.0](migration/v1.14.0.md) — Raise Watcher memory limit, add `WATCHER_K8S_LIST_PAGE_SIZE` / `WATCHER_DISPATCH_GRACE_SEC`
- [v1.13.0](migration/v1.13.0.md) — Retire `cjobctl counters list`, remove ClusterQueue cohortName/lendingLimit, add `DISPATCHER_METRICS_PORT`
- [v1.12.0](migration/v1.12.0.md) — Per-flavor DRF weight, namespace_daily_usage flavor column addition, weight Float type conversion, USAGE_RETENTION_DAYS setting addition
- [v1.11.0](migration/v1.11.0.md) — Dispatcher metrics, flavor-aware budget, count/jobs.batch pre-check, effective allocatable
- [v1.10.0](migration/v1.10.0.md) — Enable Prometheus metrics, unified flavor node labels
