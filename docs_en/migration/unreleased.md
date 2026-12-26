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
