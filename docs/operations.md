# 運用ガイド

管理操作は `cjobctl` CLI で行う。セットアップは [ビルド手順](build.md) を参照。

## 1. DB 状態の確認

### 1.1 PostgreSQL への接続

アドホッククエリが必要な場合は、直接 PostgreSQL に接続できる。

```bash
kubectl exec -it -n cjob-system postgres-0 -- psql -U cjob -d cjob
```

`-c` オプションで直接実行することもできる。

```bash
kubectl exec -it -n cjob-system postgres-0 -- psql -U cjob -d cjob -c "<SQL>"
```

### 1.2 ジョブ一覧の確認

```bash
# 全ジョブの概要
cjobctl jobs list

# namespace でフィルタ
cjobctl jobs list --namespace user-alice

# ステータスでフィルタ
cjobctl jobs list --status RUNNING

# 個別ジョブの詳細表示
cjobctl jobs status --namespace user-alice --job-id 42

# namespace × ステータスのジョブ数（ピボットテーブル）
cjobctl jobs summary
```

### 1.3 累計リソース消費量の確認

日別消費量・7日間ウィンドウ集計・DRF dominant share を一括表示する。

```bash
cjobctl usage list
```

### 1.4 ジョブカウンターの確認

```bash
cjobctl jobs counters
```

### 1.5 滞留ジョブの確認

DISPATCHED のまま長時間経過しているジョブ（隙間充填の対象）を確認する。

```bash
cjobctl jobs stalled
```

`WATCHER_DISPATCH_TIMEOUT_SEC`（デフォルト 1800 秒 = 30 分）を超えて DISPATCHED に留まったジョブは、Watcher の滞留ガードが K8s Job を削除して `QUEUED` に差し戻す（[watcher.md](architecture/watcher.md) §3 ステップ 10 参照）。差し戻されたジョブは `status = 'DISPATCHED'` ではなくなるため本コマンドには現れない。per-node bin-packing プレチェックで待っているジョブも、`QUEUED` のままなので現れない（[dispatcher.md](architecture/dispatcher.md) §2.6.7 参照）。バックオフ待機中の滞留ジョブは以下で確認する。

- **クラスタ全体の件数**: Grafana ダッシュボードの「配置待ちバックオフ中」パネル（[monitoring.md](architecture/monitoring.md) §3.2 Row 3）
- **差し戻しの発生ペース**: Prometheus の `cjob_jobs_unschedulable_requeued_total`（Watcher の `/metrics`）
- **個別ジョブの理由**: `cjob status <job_id>` の `events` に `UNSCHEDULABLE` が記録され、`retry_after` に再 dispatch 解禁時刻が表示される

「配置待ちバックオフ中」が常時 0 でない場合、per-node bin-packing プレチェックが「空いている」と誤判定し続ける構造的な要因（cjob 以外の Pod によるノード占有、PVC の node affinity 等）を疑う（[dispatcher.md](architecture/dispatcher.md) §2.6.5 参照）。

コンテナの起動に失敗し続けるジョブ（イメージに `/bin/bash` がない sweep など）は差し戻されず、`WATCHER_DISPATCH_TIMEOUT_SEC` に達した時点で Watcher が FAILED に遷移させる（[watcher.md](architecture/watcher.md) §3 ステップ 10 参照）。全タスクがそれより早く失敗し終えた場合や通常ジョブでは、その時点で FAILED になる。どの場合も原因は `cjob status <job_id>` の `last_error` で確認できる。

イメージを取得できないジョブは差し戻されず、Watcher が FAILED に遷移させる（[watcher.md](architecture/watcher.md) §3 ステップ 11 参照）。原因は `cjob status <job_id>` の `last_error` で確認できる。レジストリの障害で多数のジョブが FAILED になるのを避けたい場合は、`WATCHER_IMAGE_PULL_TIMEOUT_SEC`（デフォルト 600 秒 = 10 分）を延ばす。

### 1.6 RUNNING ジョブの残り時間

```bash
cjobctl jobs remaining
```

### 1.7 クラスタリソース総量の確認

Watcher が K8s ノードから自動取得したリソース情報を確認する。

```bash
cjobctl cluster resources
```

以下の 4 つのセクションが表示される。

- **Node Resources**: ノードごとの allocatable（CPU / メモリ / GPU）と最終更新時刻
- **Cluster Totals**: 全ノードの合計値（参考値）。Dispatcher の DRF 正規化は flavor ごとの容量を使うため、この値は使わない
- **Per-Flavor Totals**: flavor ごとの合計値と DRF Weight。`cjobctl cluster set-quota` のバリデーション（§1.9）が使う値であり、CPU はノードごとに整数コアへ切り下げてから合算する
- **Per-Flavor Max Node Allocatable**: flavor ごとの最大ノード allocatable 値。Submit API のリソース超過リジェクトでは nominalQuota と合わせて `min(最大ノード allocatable, nominalQuota)` が有効上限となる

ノードの追加・撤去は Watcher が `NODE_RESOURCE_SYNC_INTERVAL_SEC`（デフォルト 300 秒）間隔で自動反映する。手動更新は不要。

テーブルが空の場合は Watcher が未起動または対象ノードが存在しない状態を示す。計算ノードに `cjob.io/flavor=<flavor名>` ラベルが付与されていることを確認すること（[deployment.md](deployment.md) §16 参照）。

### 1.8 ClusterQueue の nominalQuota 確認

Kueue ClusterQueue に設定されている現在の nominalQuota を ResourceFlavor ごとに表示する。

```bash
cjobctl cluster show-quota
```

### 1.9 ClusterQueue の nominalQuota 更新

`--flavor` で更新対象の ResourceFlavor を指定する（必須）。`--cpu`、`--memory`、`--gpu` で更新するリソースを指定する（少なくとも 1 つ必須）。

```bash
# cpu の CPU とメモリを更新
cjobctl cluster set-quota --flavor cpu --cpu 256 --memory 1000Gi

# cpu の CPU のみ更新（メモリは現在値を維持）
cjobctl cluster set-quota --flavor cpu --cpu 128

# gpu の GPU を更新
cjobctl cluster set-quota --flavor gpu --gpu 4

# gpu の CPU・メモリ・GPU をまとめて更新
cjobctl cluster set-quota --flavor gpu --cpu 64 --memory 500Gi --gpu 4

# cpu の GPU quota を削除
cjobctl cluster set-quota --flavor cpu --gpu 0
```

指定値は `node_resources` テーブルの allocatable 合計と比較してバリデーションされる。

- **allocatable 超過** → エラーで中断。`--force` を指定すると警告付きで適用を許可する（ノード追加直前に quota を先行設定する場合など）
- **極端に小さい値**（allocatable の 10% 未満） → 警告を表示するが適用は可能

更新後の確認は以下でも行える。

```bash
kubectl get clusterqueue cjob-cluster-queue -o jsonpath='{range .spec.resourceGroups[*].flavors[*].resources[*]}name={.name} nominalQuota={.nominalQuota}{"\n"}{end}'
```

## 2. コンポーネントの状態確認

### 2.1 Pod の状態

```bash
cjobctl system status
```

### 2.2 ログの確認

```bash
# Dispatcher（デフォルト: 直近50行）
cjobctl system logs dispatcher

# 表示行数を指定
cjobctl system logs watcher --tail 100

# Submit API
cjobctl system logs submit-api
```

### 2.3 ConfigMap の確認・変更

```bash
# 現在の設定値を一覧表示
cjobctl config show

# 設定値の変更
cjobctl config set DISPATCH_BATCH_SIZE 100

# JSON 値の変更（ファイルから読み込み）
cjobctl config set RESOURCE_FLAVORS --from-file flavors.json

# 現在の ConfigMap を YAML でバックアップ
cjobctl config dump > cjob-config-backup.yaml

# バックアップから復元
kubectl apply -f cjob-config-backup.yaml
```

`config set` は変更前に確認プロンプト (`[y/N]`) を表示する。`--yes` でスキップ可能。更新後は影響を受けるコンポーネントの再起動コマンドが表示されるので、それに従って `cjobctl system restart` を実行すること。

## 3. namespace の weight 管理

namespace ごとの fair sharing の重み（weight）を管理する。weight が大きい namespace ほど多くのリソースを公平に受け取れる。

テーブルに行がない namespace はデフォルト weight = 1 として扱われる。

```bash
# 現在の weight 一覧
cjobctl weight list

# 特定 namespace の weight を設定
cjobctl weight set user-alice 2

# weight をデフォルト（1）に戻す
cjobctl weight reset user-alice
```

### 特定ユーザーにクラスタを専有させる場合

K8s の namespace ラベル（`cjob.io/user-namespace=true`）を元に、専有ユーザー以外の全 namespace を weight = 0（dispatch 禁止）に設定する。

```bash
# user-alice にクラスタを専有させる
cjobctl weight exclusive user-alice

# 専有を解除（全員の weight をデフォルトに戻す）
cjobctl weight reset --all
```

専有中に新しい namespace が作成された場合は、専有コマンドを再実行して追加分を weight = 0 にする。

## 3.1 flavor の DRF weight 管理

flavor ごとの DRF への寄与を調整する重み（drf_weight）を管理する。GPU など貴重なリソースに大きい値、低スペック flavor に小さい値を設定する。

デフォルトは 1.0（全 flavor 均一）。`flavor_quotas` テーブルに行がない場合は Watcher が ClusterQueue から同期するまで待つ。

```bash
# 現在の DRF weight を確認（Per-Flavor Totals の DRF Weight 列）
cjobctl cluster resources

# GPU flavor の weight を 2.0 に設定
cjobctl cluster set-drf-weight gpu-a100 2.0

# 低スペック flavor の weight を 0.5 に設定
cjobctl cluster set-drf-weight cpu-slow 0.5

# デフォルト（1.0）に戻す
cjobctl cluster set-drf-weight gpu-a100 1.0
```

## 4. 累計リソース消費量の手動リセット

```bash
# 特定 namespace のリセット
cjobctl usage reset --namespace user-alice

# 全 namespace のリセット
cjobctl usage reset --all
```

## 5. ユーザーのアクセス制御

namespace のラベル `cjob.io/user-namespace` の値でジョブ投入の可否を制御する。このラベルは NetworkPolicy で参照されており、ラベルの値が `"true"` でない namespace からは Submit API への通信がブロックされる。

### 5.1 ユーザー一覧の確認

```bash
# 全ユーザー namespace の一覧
cjobctl user list

# 有効なユーザーのみ表示
cjobctl user list --enabled

# 無効なユーザーのみ表示
cjobctl user list --disabled
```

### 5.2 ユーザーのアクセスを停止する

```bash
# 単一 namespace を無効化
cjobctl user disable --namespace user-bob

# 複数 namespace を同時に無効化
cjobctl user disable --namespace user-alice user-bob

# 必要に応じて実行中のジョブをキャンセル
cjobctl jobs cancel --namespace <namespace> --all
```

無効化しても、既に QUEUED / DISPATCHED / RUNNING のジョブはそのまま動き続ける。HELD のジョブは無効化中には実行されないが、アクセスの再開後にユーザーが release すると実行される。完全に停止したい場合は `cjobctl jobs cancel --namespace <namespace> --all` で、HELD を含む該当 namespace の全アクティブジョブをキャンセルすること。

### 5.3 ユーザーのアクセスを再開する

```bash
# 単一 namespace を有効化
cjobctl user enable --namespace user-charlie

# 複数 namespace を同時に有効化
cjobctl user enable --namespace user-alice user-bob
```

## 6. DB スキーマの更新

バージョンアップ時に新しいテーブルやカラムを追加する場合。`CREATE TABLE IF NOT EXISTS` / `ADD COLUMN IF NOT EXISTS` により冪等に実行できる。

```bash
cjobctl db migrate
```

## 7. 既存 flavor への計算ノードの追加

### 7.1 ノードのラベル・taint の付与

新しいノードには以下のラベルと taint を付与する。taint の値は ConfigMap `cjob-config` の `JOB_NODE_TAINT` に合わせること（デフォルト: `role=computing:NoSchedule`）。

```bash
kubectl label node <node-name> cjob.io/flavor=<flavor名>
kubectl taint node <node-name> role=computing:NoSchedule
```

ラベルは ConfigMap `cjob-config` の `RESOURCE_FLAVORS` で定義された該当 flavor の `label_selector` と一致している必要がある。全 flavor で共通キー `cjob.io/flavor` を使用し、値に flavor 名を設定する。

```bash
# 現在の設定を確認（RESOURCE_FLAVORS, JOB_NODE_TAINT）
cjobctl config show
```

このラベルは以下の 2 箇所で参照される。

| 参照元 | 用途 |
|---|---|
| Kueue ResourceFlavor（`nodeLabels`） | Job Pod をラベル付きノードにのみスケジュールする |
| Watcher（`RESOURCE_FLAVORS` の `label_selector`） | ラベル付きノードの allocatable リソースを DB に同期する |

taint はジョブ以外の Pod が計算ノードにスケジュールされることを防ぐ。ConfigMap `JOB_NODE_TAINT`・Kueue ResourceFlavor の `nodeTaints`・ノードの Taint の 3 箇所は同じ値に統一する必要がある。`JOB_NODE_TAINT` が空文字列の場合は taint を付与しない。この場合も、ジョブと DaemonSet 以外の Pod が計算ノードに置かれないことを、別の方法で保証する必要がある（[deployment.md](deployment.md) §16 参照）。

### 7.2 リソース情報の反映確認

Watcher が `NODE_RESOURCE_SYNC_INTERVAL_SEC`（デフォルト 300 秒）間隔で自動的にノードを検出し、`node_resources` テーブルを更新する。

```bash
# ノードが認識されたことを確認
cjobctl cluster resources
```

### 7.3 ClusterQueue の nominalQuota 更新

ノード追加によりクラスタの総リソースが増加した場合、ClusterQueue の nominalQuota を更新する。

```bash
# 現在の quota を確認
cjobctl cluster show-quota

# 新しい総量に合わせて更新（flavor を指定する）
cjobctl cluster set-quota --flavor cpu --cpu <new-total> --memory <new-total>
```

Watcher の同期が完了する前に quota を設定したい場合は `--force` を使用する。

```bash
cjobctl cluster set-quota --flavor cpu --cpu <new-total> --memory <new-total> --force
```

### 7.4 計算ノードを保守で停止する

保守の対象のノードには、新しいジョブが割り当てられないように cordon する。

```bash
kubectl cordon <node-name>
```

**cordon しても、割り当て済みの sweep は他のノードに移らない。** 後続のタスクの Pod は、cordon したノードに割り当てられたまま配置を待つ（[kueue.md](architecture/kueue.md) §1.4 参照）。sweep は `RUNNING` のまま、残りのタスクが実行されずに制限時間に達する場合がある。このため、sweep を実行していないことを確認してから cordon するか、cordon した後の sweep を次のどちらかで扱う。

- ノードを停止する。30 秒以上 NotReady になると、Kueue が代わりのノードを探し、後続の Pod を割り当て直す。停止した時点で実行中だったタスクは失敗する
- 短時間で終わる保守であれば、`kubectl uncordon <node-name>` で戻す。配置を待っていた Pod が開始される

ノードで実行中のジョブの Pod は、次のコマンドで確認できる。

```bash
kubectl get pods -A -l kueue.x-k8s.io/podset --field-selector spec.nodeName=<node-name>,status.phase=Running
```

## 8. 新しい flavor の追加

既存の flavor に属さないノード（異なる CPU アーキテクチャや異なる GPU モデルなど）を追加する場合、新しい flavor を作成する必要がある。

### 8.1 ノードにラベルと taint を付与する

```bash
kubectl label node <node-name> cjob.io/flavor=<flavor名>
kubectl taint node <node-name> role=computing:NoSchedule
```

計算ノードは cjob 専用とし、他のワークロードとは共有しない。taint の付与を省略できるのは、`JOB_NODE_TAINT` を空文字列にしている場合だけである（条件は [deployment.md](deployment.md) §16 を参照）。

### 8.2 Kueue ResourceFlavor を作成する

```yaml
apiVersion: kueue.x-k8s.io/v1beta2
kind: ResourceFlavor
metadata:
  name: <flavor名>         # DB の flavor 値と一致させる
spec:
  nodeLabels:
    cjob.io/flavor: "<flavor名>"    # §8.1 で付与したラベルと一致させる
  topologyName: cjob-topology       # 必須（既存の flavor と同じ Topology を指定する）
  nodeTaints:               # JOB_NODE_TAINT が空文字列の場合は省略
    - key: "role"
      value: "computing"
      effect: "NoSchedule"
  tolerations:              # JOB_NODE_TAINT が空文字列の場合は省略
    - key: "role"
      operator: "Equal"
      value: "computing"
      effect: "NoSchedule"
```

taint を使う場合、ConfigMap `JOB_NODE_TAINT`・ResourceFlavor の `nodeTaints`・ノードの taint の 3 箇所は同じ値に統一する必要がある。

上記の YAML をファイルに保存し、適用する。

```bash
kubectl apply -f <flavor名>-resourceflavor.yaml
```

**`topologyName` を設定せずに §8.3 に進むと、既存の flavor のジョブもすべて admit されなくなる**（[kueue.md](architecture/kueue.md) §1.4 参照）。§8.3 の前に、全 flavor の `TOPOLOGYNAME` に値があることを確認する。

```bash
kubectl get resourceflavors -o custom-columns=NAME:.metadata.name,TOPOLOGYNAME:.spec.topologyName
```

### 8.3 ClusterQueue に flavor を追加する

```bash
kubectl edit clusterqueue cjob-cluster-queue
```

`spec.resourceGroups[0].flavors` に新しい flavor のエントリを追加する。GPU リソースを持たない flavor は `nvidia.com/gpu` の nominalQuota を `"0"` に設定する。

### 8.4 ConfigMap `RESOURCE_FLAVORS` に定義を追加する

```bash
cjobctl config set RESOURCE_FLAVORS --from-file flavors.json
```

`RESOURCE_FLAVORS` の JSON 配列に新しい flavor 定義を追加する。GPU を持つ flavor は `gpu_resource_name` を指定する。その flavor のジョブを投入 Pod とは別のイメージで実行する場合は `image` を指定する（§8.4.1 参照）。

```json
[
  {"name": "cpu", "label_selector": "cjob.io/flavor=cpu"},
  {"name": "gpu", "label_selector": "cjob.io/flavor=gpu", "gpu_resource_name": "nvidia.com/gpu", "image": "your-registry/cjob-cuda:2.1.0"},
  {"name": "<新flavor名>", "label_selector": "cjob.io/flavor=<新flavor名>"}
]
```

`cjobctl config set` は構造チェック（必須フィールド・未知フィールド・`name` の重複・`label_selector` の形式・`DEFAULT_FLAVOR` との整合）を行うため、タイポは適用前に検出される。検証項目は [resources.md](architecture/resources.md) の「`RESOURCE_FLAVORS` のスキーマ制約」を参照。

#### 8.4.1 flavor 既定イメージを設定する場合の確認事項

`image` を省略した flavor では、ジョブは投入元 User Pod と同じイメージで実行される（従来どおりの動作）。`image` を指定すると、その flavor に投入されたジョブは指定イメージで実行される（ユーザーが `cjob add --image` で明示指定した場合を除く。[api.md](architecture/api.md) §2.2）。

`image` を設定・変更する前に、次の 2 点を必ず確認する。**どちらも `cjobctl config set` の構造チェックでは検出できない。**

1. **Kyverno の許可パターンに一致すること**（[deployment.md](deployment.md) §14）

   ```bash
   # 現在の許可パターンを確認する
   kubectl get clusterpolicy restrict-job-image -o jsonpath='{.spec.rules[0].validate.pattern.spec.template.spec.containers[0].image}'
   ```

   許可パターン外のイメージを設定すると、その flavor へのジョブ投入は成功する一方、dispatch 時の admission で拒否されて FAILED になる。ユーザーからの報告があるまで管理者が気づけないため、設定前の確認が重要である。

2. **投入 Pod のイメージと同じ base から派生し、Python のバージョンとインストールパスが一致していること**（[prerequisites.md](architecture/prerequisites.md) §2.1）

   PVC 上の venv は投入元 User Pod でビルドされ、submit 時の `VIRTUAL_ENV` / `PATH` が Job Pod で再現される。base が異なると Job Pod 側で venv が壊れる。

設定後は §8.5 の再起動を行い、`cjob flavor list` の IMAGE 列に反映されていることと、実際にジョブが起動することを確認する。

### 8.5 コンポーネントを再起動する

```bash
cjobctl system restart submit-api
cjobctl system restart dispatcher
cjobctl system restart watcher
```

### 8.6 動作確認

```bash
# ノード同期の確認（次回の同期サイクルで反映される）
cjobctl cluster resources

# nominalQuota の確認
cjobctl cluster show-quota

# ジョブ投入の確認
cjob add --flavor <flavor名> -- echo hello
```

### 8.7 ResourceFlavor を作り直す

`topologyName` を設定した ResourceFlavor の `spec` は変更できない。次の変更をするときは、全 flavor の ResourceFlavor を作り直す。

- **Taint の変更**: `JOB_NODE_TAINT` は全 flavor で共通のため、全 flavor の ResourceFlavor とノードを合わせて変更する
- **Topology Aware Scheduling の無効化**: `topologyName` のない flavor が混在すると、残りの flavor のジョブが admit されなくなるため、全 flavor で外す

ノードのラベルは flavor 名と一致させるため（§8.1）、この手順では変更しない。flavor 名を変える場合は、新しい flavor として追加する。

作業中は、全 flavor の新しいジョブの admit が止まる。実行中のジョブは継続する。

1. Dispatcher を停止し、Kueue の admit を止める

   ```bash
   kubectl scale deployment dispatcher -n cjob-system --replicas=0
   kubectl patch clusterqueue cjob-cluster-queue --type=merge -p '{"spec":{"stopPolicy":"Hold"}}'
   ```

   Dispatcher を止めるだけでは、dispatch 済みで Kueue の admit を待っているジョブが、作業の途中で admit される。`HoldAndDrain` は実行中のジョブを中断するため、指定しない

2. **Taint を変更する場合だけ**、実行中のジョブがなくなるまで待つ

   ```bash
   cjobctl jobs list --status RUNNING
   ```

   実行中の sweep の後続の Pod は、変更前の Taint に対する toleration しか持たない。先にノードの Taint を変更すると、後続の Pod が配置されないまま制限時間に達する

3. ClusterQueue の flavor の設定を保存する

   ```bash
   kubectl get clusterqueue cjob-cluster-queue -o jsonpath='{.spec.resourceGroups}' > resource-groups.json
   cat resource-groups.json
   ```

   **全 flavor の `nominalQuota` が表示されることを確認してから、手順 4 に進む。** 手順 4 の後にこの手順を実行すると、保存した設定が空の内容で上書きされる。中断した作業を再開するときは、保存済みのファイルを使う

4. ClusterQueue から flavor の参照をすべて外す

   ```bash
   kubectl patch clusterqueue cjob-cluster-queue --type=merge -p '{"spec":{"resourceGroups":[]}}'
   ```

   ClusterQueue が参照している ResourceFlavor は、削除が完了しない。一部の flavor だけを外すと、Watcher がその flavor の行を `flavor_quotas` から削除し、設定済みの `drf_weight`（§3.1）が失われる。全 flavor を外した場合は、Watcher は同期を見送り、警告を記録する

5. 全 flavor の ResourceFlavor を削除し、変更後の定義で作成する

   ```bash
   kubectl delete resourceflavor <flavor名>
   kubectl apply -f <flavor名>-resourceflavor.yaml
   ```

   Taint を変更する場合は、`nodeTaints` と `tolerations` の両方を変更する。続けて、全 flavor のノードの Taint と `JOB_NODE_TAINT` も同じ値に変更する。`JOB_NODE_TAINT` は、手順 9 で Dispatcher を起動したときに反映される

   ```bash
   kubectl taint node <node-name> <変更後の Taint>
   kubectl taint node <node-name> <変更前の Taint>-
   cjobctl config set JOB_NODE_TAINT <変更後の Taint>
   ```

6. ClusterQueue の flavor を元に戻す

   ```bash
   kubectl patch clusterqueue cjob-cluster-queue --type=merge -p "{\"spec\":{\"resourceGroups\":$(cat resource-groups.json)}}"
   ```

7. kueue-controller-manager を再起動する

   ```bash
   kubectl rollout restart deployment kueue-controller-manager -n kueue-system
   kubectl rollout status deployment kueue-controller-manager -n kueue-system
   ```

   ResourceFlavor を作り直すと、Kueue は実行中のジョブに割り当てたノードの枠を忘れる（[kueue.md](architecture/kueue.md) §1.4 参照）。再起動せずに手順 8 に進むと、実行中の sweep の枠に他のジョブが admit される

8. Kueue の admit を再開し、ClusterQueue が Active になるまで待つ。再起動の直後は、反映されるまで数十秒かかる場合がある

   ```bash
   kubectl patch clusterqueue cjob-cluster-queue --type=merge -p '{"spec":{"stopPolicy":"None"}}'
   kubectl wait --for=condition=Active clusterqueue/cjob-cluster-queue --timeout=120s
   ```

9. Dispatcher を起動し、§8.6 の方法で確認する

   ```bash
   kubectl scale deployment dispatcher -n cjob-system --replicas=1
   ```

## 9. CLI バイナリの管理

新しいバージョンの `cjob` CLI バイナリをビルドし、PVC に配置する手順。配置後、ユーザーは `cjob update` でセルフアップデートできる。

### 9.1 登録済みバージョンの確認

```bash
cjobctl cli list
```

出力例:

```
VERSION            LATEST
1.3.0-beta.1
1.3.0              ← latest
1.2.0
1.1.0
```

### 9.2 安定版のデプロイ

```bash
# 1. CLI バイナリのビルド（ビルド環境の準備は build.md §3 を参照）
cargo build --release --target x86_64-unknown-linux-musl --manifest-path cli/Cargo.toml

# 2. PVC にバイナリを配置（latest は更新されない）
cjobctl cli deploy --binary ./cli/target/x86_64-unknown-linux-musl/release/cjob --version <version>

# 3. latest を更新してユーザーに公開
cjobctl cli deploy --binary ./cli/target/x86_64-unknown-linux-musl/release/cjob --version <version> --release
```

`--release` を付けない場合、バイナリは PVC に配置されるが `latest` は更新されない。動作確認後に `--release` 付きで再デプロイするか、`cjobctl cli set-latest` で latest を変更する。

### 9.3 ベータ版のデプロイ

ベータ版（バージョン文字列に `-` を含むもの）は `--release` を付けられない。latest は変更されないため、ユーザーが `cjob update` を実行しても安定版のまま維持される。

```bash
cjobctl cli deploy --binary ./cjob --version 1.3.1-beta.1
```

### 9.4 latest バージョンの変更

既にデプロイ済みのバージョンに対して latest を変更する。誤って latest を更新してしまった場合や、問題のあるバージョンからロールバックする場合に使用する。

```bash
# latest を 1.2.0 に変更（ロールバック）
cjobctl cli set-latest 1.2.0
```

プレリリース版は latest に設定できない。

### 9.5 配置後の確認

```bash
# Submit API の /v1/cli/version エンドポイントで最新バージョンが返ることを確認
kubectl exec -it -n cjob-system deploy/submit-api -- curl -s http://localhost:8080/v1/cli/version
```

### 9.6 古いバージョンの削除

```bash
# 単一バージョンの削除
cjobctl cli remove 1.1.0

# 複数バージョンの同時削除
cjobctl cli remove 1.0.0 1.1.0
```

`latest` に指定されているバージョンは削除できない。削除前に確認プロンプトが表示される。

### 9.7 内部処理の詳細

`cjobctl cli deploy` は以下を自動的に実行する（[cjobctl.md](architecture/cjobctl.md) §5.6 参照）。

1. `kubectl run` で `cli-binary` PVC をマウントした一時 Pod（busybox）を起動
2. `kubectl cp` でバイナリを `/cli-binary/<version>/cjob` にコピー
3. 一時 Pod 内で `chmod +x` を実行
4. `--release` 指定時のみ latest ファイルを更新
5. 一時 Pod を削除

## 10. システムの停止・起動

メンテナンスや K8s クラスタ停止の前に、CJob システムを安全に停止する。PostgreSQL は停止しない（データ保全のため）。

### 10.1 システムの停止

```bash
cjobctl system stop
```

以下の処理が順番に実行される。

1. Submit API を replicas=0 にスケールダウン（新規ジョブ投入を遮断）
2. Dispatcher を replicas=0 にスケールダウン（再 dispatch を防止）
3. Watcher を replicas=0 にスケールダウン（DB 状態の上書きを防止）
4. DB のジョブ状態を更新:
   - DISPATCHING / DISPATCHED → QUEUED に戻す
   - RUNNING → FAILED（`last_error: system shutdown`）
   - QUEUED → 変更なし（起動後に自動的に再 dispatch される。滞留ガードの差し戻しなどで `retry_after` が未来の時刻になっているジョブは、その時刻まで待つ）
   - HELD → 変更なし（ユーザーが `cjob release` するまで保留を維持）
5. 全ユーザー namespace の K8s Job を削除

ユーザーの `cjob.io/user-namespace` ラベルは変更されない。停止前後でアクセス権限は保持される。

確認プロンプトをスキップする場合:

```bash
cjobctl system stop --yes
```

### 10.2 システムの起動

```bash
cjobctl system start
```

Dispatcher（1）、Watcher（1）、Submit API（2）をスケールアップする。QUEUED のまま残っていたジョブは Dispatcher が自動的に再 dispatch する（`retry_after` が未来の時刻になっているジョブは、その時刻以降）。

Submit API の replicas を変更する場合:

```bash
cjobctl system start --submit-api-replicas 3
```

起動後の確認:

```bash
cjobctl system status
```

### 10.3 K8s クラスタ停止を伴う場合

1. `cjobctl system stop` で CJob を停止する
2. K8s クラスタを停止する
3. K8s クラスタを起動する
4. PostgreSQL Pod が Ready になるまで待つ
5. `cjobctl system start` で CJob を起動する

### 10.4 コンポーネントの rolling restart

コンポーネントのイメージ更新や設定変更（`cjobctl config set` 後）を反映する場合に使用する。

```bash
# 単一コンポーネントの再起動
cjobctl system restart dispatcher
cjobctl system restart watcher
cjobctl system restart submit-api
```

`kubectl rollout restart` と同等の処理を実行する。Pod が順次入れ替わるため、Submit API（replicas >= 2）ではダウンタイムなしで更新できる。

## 11. パラメータチューニング

システムの挙動を調整する主要なパラメータは ConfigMap で管理される（§2.3 参照）。変更後は影響を受けるコンポーネントの再起動が必要。

### 11.1 パラメータ一覧と設計根拠

全パラメータの設定値一覧・各レイヤーの関係・設計根拠は [リソース設計](architecture/resources.md) §2 を参照。

### 11.2 スケジューリング調整

Dispatcher のジョブ dispatch 順序・頻度・公平性に関するパラメータの詳細と調整指針は [Dispatcher 設計](architecture/dispatcher.md) §1 を参照。主要なパラメータ：

| パラメータ | 調整の目的 |
|---|---|
| `DISPATCH_BUDGET_PER_NAMESPACE` | namespace あたりの同時アクティブジョブ数の上限 |
| `DISPATCH_BATCH_SIZE` | 1 サイクルあたりの dispatch 総数の上限 |
| `DISPATCH_FETCH_MULTIPLIER` | SQL 候補取得数の倍率（`DISPATCH_BATCH_SIZE × 倍率` を取得し、フィルタ後に `DISPATCH_BATCH_SIZE` 件へ絞り込む） |
| `DISPATCH_ROUND_SIZE` | ラウンドロビンと DRF（消費量ベースの公平性）のバランス制御 |
| `FAIR_SHARE_WINDOW_DAYS` | DRF の消費量集計ウィンドウ日数（1 以上に設定する） |
| `USAGE_RETENTION_DAYS` | `namespace_daily_usage` の保持日数（`FAIR_SHARE_WINDOW_DAYS` 以上かつ 1 以上に設定する） |

### 11.3 リソース制限の調整

クラスタのリソース制限（ResourceQuota、ClusterQueue nominalQuota 等）の設定値と調整方法は [リソース設計](architecture/resources.md) §1 を参照。ClusterQueue の nominalQuota 更新手順は本ガイドの §7.3 を参照。

## 付録: ソースコード参照

各コマンドが実行する SQL クエリの詳細は `ctl/src/cmd/` 配下のソースコードを参照。

| ソースファイル | 対応コマンド |
|---|---|
| `ctl/src/cmd/jobs.rs` | `cjobctl jobs` サブコマンド全般 |
| `ctl/src/cmd/usage.rs` | `cjobctl usage list / reset` |
| `ctl/src/cmd/weight.rs` | `cjobctl weight` サブコマンド全般 |
| `ctl/src/cmd/cluster.rs` | `cjobctl cluster` サブコマンド全般 |
| `ctl/src/cmd/cli/deploy.rs` | `cjobctl cli deploy` |
| `ctl/src/cmd/cli/list.rs` | `cjobctl cli list` |
| `ctl/src/cmd/cli/remove.rs` | `cjobctl cli remove` |
| `ctl/src/cmd/cli/set_latest.rs` | `cjobctl cli set-latest` |
| `ctl/src/cmd/config/show.rs` | `cjobctl config show` |
| `ctl/src/cmd/config/set.rs` | `cjobctl config set` |
| `ctl/src/cmd/config/dump.rs` | `cjobctl config dump` |
| `ctl/src/cmd/user.rs` | `cjobctl user` サブコマンド全般 |
| `ctl/src/cmd/system/stop.rs` | `cjobctl system stop` |
| `ctl/src/cmd/system/start.rs` | `cjobctl system start` |
| `ctl/src/cmd/system/restart.rs` | `cjobctl system restart` |
| `ctl/src/cmd/system/status.rs` | `cjobctl system status` |
| `ctl/src/cmd/system/logs.rs` | `cjobctl system logs` |
| `ctl/src/cmd/db_migrate.rs` | `cjobctl db migrate` |
