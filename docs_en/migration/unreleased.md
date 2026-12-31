> *This document was auto-translated from the [Japanese original](../../docs/migration/unreleased.md) by Claude and may contain errors. Refer to the original for the authoritative content.*

# Unreleased Migration Procedures

This file is a working document describing migration procedures for the **next release**. At release time, rename it to the version name (e.g., `v1.18.0.md`) and create a new `unreleased.md` (see [versioning.md](../versioning.md)).

If there are migration procedures specific to the next release in addition to the [standard migration procedures](../migration.md), append them below.

## Enable Kueue's Topology Aware Scheduling

> Related: issue #279

Kueue's Topology Aware Scheduling (TAS) is enabled for all flavors to prevent other jobs from taking slots while a sweep is running (see [kueue.md](../architecture/kueue.md) §1.4). Kueue resources are not managed by Kustomize, so apply them manually.

This is independent of updating the CJob components and can be done either before or after the standard migration procedures. Running jobs continue. However, the slots of sweeps that started before the switch are not reserved, and other jobs may still take them between tasks as before.

### 1. Prior Verification

- **No non-cjob Pods are on the compute nodes.** Compute nodes are assumed to be dedicated to cjob, and sharing them with other workloads is not supported (see [prerequisites.md](../architecture/prerequisites.md) §1). Use the following command to confirm that there are no Pods other than jobs and DaemonSets

  ```bash
  kubectl get pods -A -o wide --field-selector spec.nodeName=<node-name>
  ```

- **No changes to the `spec` of the ResourceFlavors are planned.** Once `topologyName` is set, changing the `spec` requires recreating the ResourceFlavors (see [operations.md](../operations.md) §8.7). If you plan to change the taint or other settings, do so first
- **The Kueue version is v0.16.4**

### 2. Set the Kueue Feature Gates

**Set them before enabling TAS.** If TAS is enabled first, tasks running on healthy nodes may also be evicted when a node stops.

```bash
kubectl edit configmap kueue-manager-config -n kueue-system
```

Add the following at the top level of `controller_manager_config.yaml` (the same level as `integrations`). If `featureGates` already exists, add the entries to it.

```yaml
featureGates:
  TASFailedNodeReplacementFailFast: false
  TASReplaceNodeOnPodTermination: false
```

If the Deployment specifies `--feature-gates` as a startup argument, move its contents to `featureGates` as well and remove the argument. If both are specified, kueue-controller-manager does not start.

Restart it to apply the change.

```bash
kubectl rollout restart deployment kueue-controller-manager -n kueue-system
kubectl rollout status deployment kueue-controller-manager -n kueue-system
```

### 3. Create the Topology

Save the YAML in [kueue.md](../architecture/kueue.md) §1.4 to a file and apply it.

```bash
kubectl apply -f <path-to-topology.yaml>
```

### 4. Set `topologyName` on the ResourceFlavors of All Flavors

Add the following line to the `spec` in the ResourceFlavor YAML.

```yaml
  topologyName: cjob-topology
```

**Update all flavors in the ClusterQueue with a single `kubectl apply`.** While even one flavor lacks the setting, no new jobs are admitted for the flavors that already have it.

```bash
kubectl apply -f <path-to-resource-flavor.yaml>
```

### 5. Verify

```bash
# TOPOLOGYNAME has a value for every flavor
kubectl get resourceflavors -o custom-columns=NAME:.metadata.name,TOPOLOGYNAME:.spec.topologyName

# The Active condition of the ClusterQueue is True
kubectl get clusterqueue cjob-cluster-queue -o jsonpath='{.status.conditions[?(@.type=="Active")].status}{"\n"}'
```

Submit a job for each flavor and confirm that it completes.

```bash
cjob add --flavor <flavor-name> -- echo hello
```

### Reverting

Follow the procedure in [operations.md](../operations.md) §8.7 to recreate the ResourceFlavors of all flavors without `topologyName`. The feature gates in step 2 have no effect when TAS is not used, so they can be left in place.
