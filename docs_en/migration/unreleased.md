> *This document was auto-translated from the [Japanese original](../../docs/migration/unreleased.md) by Claude and may contain errors. Refer to the original for the authoritative content.*

# Unreleased Migration Procedures

This file is a working document describing migration procedures for the **next release**. At release time, rename it to the version name (e.g., `v1.17.0.md`) and create a new `unreleased.md` (see [versioning.md](../versioning.md)).

If there are migration procedures specific to the next release in addition to the [standard migration procedures](../migration.md), append them below.

## Removing the DB Password from the cjobctl Configuration File (Optional)

> Related: issue #233

`password` in `[database]` of the `cjobctl` configuration file can now be omitted. Since this value is not used for authentication in the standard configuration, removing it is recommended so that the DB password does not remain in plain text on the administrator's local PC. Configuration files that still contain `password` continue to work as is.

Do not remove it in configurations where `pg_hba.conf` requires a password for connections from loopback as well (see [cjobctl.md](../architecture/cjobctl.md) §4).

1. Update `cjobctl` to the new version. Always do this first, because older versions fail to load the configuration file when `password` is missing
2. Remove the `password` line from `~/.config/cjobctl/config.toml` (or `$XDG_CONFIG_HOME/cjobctl/config.toml` if `XDG_CONFIG_HOME` is set)
3. Confirm that DB commands succeed

   ```bash
   cjobctl jobs list
   ```

## Checking the Startup Logs for Missing ConfigMap Keys

> Related: issue #228

The Submit API / Dispatcher / Watcher Deployments now reference all ConfigMap keys except `RESOURCE_FLAVORS` with `optional: true`. If a key is absent from `cjob-config`, the Pod no longer fails to start; it runs with the code default and logs a WARNING (see [deployment.md](../deployment.md) §6.2).

The change is contained in both the Deployments and the images of the three components, so re-apply them with `?ref=` and `newTag` set to the same version, as described in Step 4 of the [standard migration procedures](../migration.md). After applying, confirm that no warning is logged.

```bash
for c in submit-api dispatcher watcher; do
  kubectl logs -n cjob-system -l app=$c --tail=-1 | grep "Config keys not set in ConfigMap"
done
```

If a warning is logged, decide whether to add the listed keys to `cjob-config` in the overlay or to keep the code defaults.

`RESOURCE_FLAVORS` remains required as before; the Pod does not start if it is missing.

## Settings Already Changed from Their Defaults Now Take Effect

> Related: issue #218

Changes to the following two keys in `cjob-config` were not reflected in some components (the keys were not injected into env, so those components always ran with the code defaults). They take effect from this version.

| Key | Component where it newly takes effect | Effect |
|---|---|---|
| `RESOURCE_QUOTA_SYNC_INTERVAL_SEC` (default 10) | Dispatcher | Wait time before a job requeued on a ResourceQuota race is dispatched again |
| `FAIR_SHARE_WINDOW_DAYS` (default 7) | Submit API | Number of days shown by `cjob usage` |

No work is needed if both keys are at their defaults. If you have changed either one, behavior changes to match that value after applying, so confirm that the value is what you intend before applying in Step 4.

```bash
cjobctl config show | grep -E 'RESOURCE_QUOTA_SYNC_INTERVAL_SEC|FAIR_SHARE_WINDOW_DAYS'
```

Dispatcher and Submit API are restarted automatically when Step 4 is applied, because their Deployments change.

## Apply the Shortened Watcher Liveness Probe

> Related: issue #223

The livenessProbe in the Watcher Deployment has been changed to `periodSeconds: 10` / `failureThreshold: 3`. The change that secures the grace time right after startup is in the Watcher image, so re-apply the Watcher Deployment with `?ref=` and `newTag` set to the same version, as described in Step 4 of the [standard migration procedures](../migration.md). Combining the new Deployment with the old image shortens the time allowed for the first cycle to about 50 seconds, and the Watcher may restart repeatedly.

After applying, confirm that the Watcher is not restarting repeatedly (`RESTARTS` does not keep increasing).

```bash
kubectl get pod -n cjob-system -l app=watcher
```

If you have set `TTL_SECONDS_AFTER_FINISHED` shorter than the default (300), jobs that complete while the Watcher is stopped are more likely to be recorded as FAILED. Check whether the relationship in [watcher.md](../architecture/watcher.md) §3 is satisfied.

## Jobs Whose Image Cannot Be Pulled Become FAILED

> Related: issue #217

The Watcher now transitions jobs whose image cannot be pulled to FAILED (see [watcher.md](../architecture/watcher.md) §3 Step 11). Previously, these jobs were repeatedly requeued between DISPATCHED and QUEUED.

**Check before applying:** From the first reconcile cycle of the new Watcher, jobs dispatched before applying are also subject to this decision. If you apply during a registry failure, all jobs that have been failing to pull for 10 minutes or more since placement become FAILED at once, so apply after the failure is resolved.

The following key is added to `cjob-config`.

| Key | Default | Purpose |
|---|---|---|
| `WATCHER_IMAGE_PULL_TIMEOUT_SEC` | `"600"` | Transitions jobs still failing to pull their image after this many seconds have elapsed since the Pod was placed on a node to FAILED. 0 or less disables this (except for detection of malformed image names) |

If your overlay redefines the whole `cjob-config`, add this key. The Watcher runs with the default even if you do not add it, but it outputs a WARNING at startup.

To change this key with `cjobctl config set`, you need to update `cjobctl` to the new version.

## Confirm That the Consumption Retention Days Cover the DRF Window

> Related: issue #220

`USAGE_RETENTION_DAYS >= FAIR_SHARE_WINDOW_DAYS` is now a required constraint, verified by `cjobctl config set` (see [resources.md](../architecture/resources.md) §2). The check runs only when `config set` is executed and does not detect settings that already violate the constraint, so check the current values.

```bash
cjobctl config show | grep -E 'USAGE_RETENTION_DAYS|FAIR_SHARE_WINDOW_DAYS'
```

Treat a key that is not displayed as the code default of 7. If `USAGE_RETENTION_DAYS` is `FAIR_SHARE_WINDOW_DAYS` or higher, no work is required.

If it is lower, change `USAGE_RETENTION_DAYS` to `FAIR_SHARE_WINDOW_DAYS` or higher and restart the Dispatcher. Reflect the same value in `cjob-config` in your overlay as well, adding `USAGE_RETENTION_DAYS` if it is not defined there. Otherwise, the next `kubectl apply -k` resets it to the base value (7).

```bash
cjobctl config set USAGE_RETENTION_DAYS <value of FAIR_SHARE_WINDOW_DAYS or higher>
cjobctl system restart dispatcher
```

Consumption that has already been deleted is not restored. The DRF scores and the values shown by `cjob usage` remain lower than the actual consumption until `FAIR_SHARE_WINDOW_DAYS` days of consumption have accumulated after the change.
