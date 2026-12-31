# 未リリース移行手順

本ファイルは **次回リリース向け** の移行手順を記載する作業ファイルである。リリース時にバージョン名（例: `v1.18.0.md`）にリネームし、新しい `unreleased.md` を作成する（[versioning.md](../versioning.md) 参照）。

[標準移行手順](../migration.md) に加えて次回リリース固有の移行手順がある場合は以下に追記する。

## Kueue の Topology Aware Scheduling を有効にする

> 関連: issue #279

sweep の実行中に他のジョブが枠を取ることを防ぐため、全 flavor で Kueue の Topology Aware Scheduling（TAS）を有効にする（[kueue.md](../architecture/kueue.md) §1.4 参照）。Kueue リソースは Kustomize の管理外のため、手動で適用する。

CJob のコンポーネントの更新とは独立しており、標準移行手順の前でも後でも実施できる。実行中のジョブは継続する。ただし、切り替えの前に開始した sweep の枠は確保されず、タスクの切り替わりで他のジョブに枠を取られる可能性が、これまでと同じように残る。

### 1. 事前確認

- **計算ノードに cjob 以外の Pod がないこと**。計算ノードは cjob 専用とすることを前提とし、他のワークロードとの共用はサポートしない（[prerequisites.md](../architecture/prerequisites.md) §1 参照）。次のコマンドで、ジョブと DaemonSet 以外の Pod がないことを確認する

  ```bash
  kubectl get pods -A -o wide --field-selector spec.nodeName=<node-name>
  ```

- **ResourceFlavor の `spec` に変更の予定がないこと**。`topologyName` を設定すると、以後 `spec` を変更するには作り直しが必要になる（[operations.md](../operations.md) §8.7 参照）。Taint などを変更する予定がある場合は、先に済ませる
- **Kueue のバージョンが v0.16.4 であること**

### 2. Kueue の feature gate を設定する

**TAS を有効にする前に設定する。** 先に TAS を有効にすると、ノードが停止したときに、正常なノードで実行中のタスクまで中断される場合がある。

```bash
kubectl edit configmap kueue-manager-config -n kueue-system
```

`controller_manager_config.yaml` の最上位（`integrations` と同じ階層）に追加する。既に `featureGates` がある場合は、その中に追加する。

```yaml
featureGates:
  TASFailedNodeReplacementFailFast: false
  TASReplaceNodeOnPodTermination: false
```

Deployment の起動引数で `--feature-gates` を指定している場合は、その内容も `featureGates` に移し、起動引数を削除する。両方で指定すると、kueue-controller-manager が起動しない。

再起動して反映する。

```bash
kubectl rollout restart deployment kueue-controller-manager -n kueue-system
kubectl rollout status deployment kueue-controller-manager -n kueue-system
```

### 3. Topology を作成する

[kueue.md](../architecture/kueue.md) §1.4 の YAML をファイルに保存し、適用する。

```bash
kubectl apply -f <path-to-topology.yaml>
```

### 4. 全 flavor の ResourceFlavor に `topologyName` を設定する

ResourceFlavor の YAML の `spec` に次の行を追加する。

```yaml
  topologyName: cjob-topology
```

**ClusterQueue に含まれる全 flavor を、1 回の `kubectl apply` で更新する。** 設定のない flavor が 1 つでも残っている間は、設定済みの flavor の新しいジョブが admit されない。

```bash
kubectl apply -f <path-to-resource-flavor.yaml>
```

### 5. 確認する

```bash
# 全 flavor の TOPOLOGYNAME に値があること
kubectl get resourceflavors -o custom-columns=NAME:.metadata.name,TOPOLOGYNAME:.spec.topologyName

# ClusterQueue の Active が True であること
kubectl get clusterqueue cjob-cluster-queue -o jsonpath='{.status.conditions[?(@.type=="Active")].status}{"\n"}'
```

flavor ごとにジョブを投入し、完了することを確認する。

```bash
cjob add --flavor <flavor名> -- echo hello
```

### 元に戻す場合

[operations.md](../operations.md) §8.7 の手順で、全 flavor の ResourceFlavor を `topologyName` なしで作り直す。手順 2 の feature gate は、TAS を使わなければ影響しないため、残してよい。
