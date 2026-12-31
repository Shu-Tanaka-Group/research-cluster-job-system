# Kueue 設計

## 1. ResourceFlavor

### 1.1 命名規則

ResourceFlavor の `metadata.name` は、DB の `node_resources.flavor` / `jobs.flavor` 列の値および ConfigMap `RESOURCE_FLAVORS` 設定の `name` フィールドと一致させる。これにより Kueue API と DB クエリの間で名前変換が不要になる。

### 1.2 ResourceFlavor の定義

各 ResourceFlavor はノードのラベルセレクタで対象ノード群を識別する。flavor の追加は以下の手順で行う:

1. 対象ノードに共通キー `cjob.io/flavor` のラベル（例: `cjob.io/flavor=gpu-a100`）を付与する
2. Kueue ResourceFlavor オブジェクトを作成する（`topologyName` を必ず設定する。§1.4 参照）
3. ClusterQueue の `resourceGroups[0].flavors` リストに追加する
4. ConfigMap `RESOURCE_FLAVORS` に flavor 定義を追加する

**ResourceFlavor テンプレート:**

```yaml
apiVersion: kueue.x-k8s.io/v1beta2
kind: ResourceFlavor
metadata:
  name: <flavor名>        # DB の flavor 値と一致させる
spec:
  nodeLabels:
    cjob.io/flavor: "<flavor名>"    # 対象ノードを識別するラベル（値は flavor 名と一致させる）
  topologyName: cjob-topology       # 全 flavor に必須（§1.4）
  nodeTaints:               # JOB_NODE_TAINT と一致させる
    - key: "role"
      value: "computing"
      effect: "NoSchedule"
  tolerations:
    - key: "role"
      operator: "Equal"
      value: "computing"
      effect: "NoSchedule"
```

**注意:** `nodeTaints` と `tolerations` の値は、ConfigMap `cjob-config` の `JOB_NODE_TAINT`（デフォルト: `role=computing:NoSchedule`）およびノードに付与する Taint と一致している必要がある。3 箇所が不一致の場合、Job Pod がスケジュールされない。`JOB_NODE_TAINT` を空文字列に設定した場合は、ResourceFlavor の `nodeTaints` と `tolerations` を省略する。Taint を省略できるのは、計算ノードに cjob 以外の Pod が置かれないことを別の方法で保証できる場合に限る（[deployment.md](../deployment.md) §16 参照）。

### 1.3 設定例

#### CPU ノード用 ResourceFlavor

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

#### GPU ノード用 ResourceFlavor（例: A100）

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

GPU ノードには CPU ノードと同じ taint（`role=computing:NoSchedule`）を付与する。追加の taint は不要。Dispatcher 側の toleration 設定も変更不要であり、ノードの振り分けは Kueue の ResourceFlavor `nodeLabels` が担う。全 flavor が共通キー `cjob.io/flavor` を使用するため、Kueue は同一キー・異なる値の矛盾を検出し、cross-flavor の admit を防止できる。

### 1.4 Topology Aware Scheduling

全 flavor で Kueue の Topology Aware Scheduling（TAS）を有効にする。

**目的:** flavor ごとの合計の quota だけで admit を判定すると、どのノードにも収まらないジョブの Pod も作られ、配置待ちになる。sweep の次のタスクの Pod は前の Pod の終了後に作られるため、その間に配置待ちの Pod が枠を取り、sweep の残りの Pod が配置されないまま制限時間に達する場合がある。TAS を有効にすると、Kueue がノードごとの空きを計算し、全 Pod が収まるジョブだけを admit する。sweep の並列数分の枠は、sweep が終了するまで、割り当てたノードに確保される。

#### Topology

全 flavor で 1 つの Topology を共有する。

```yaml
apiVersion: kueue.x-k8s.io/v1beta2
kind: Topology
metadata:
  name: cjob-topology
spec:
  levels:
    - nodeLabel: "kubernetes.io/hostname"
```

階層を `kubernetes.io/hostname` だけにするのは、次の理由による。

- cjob に必要なのはノード単位の空きの判定だけで、ラックなどの単位でまとめて配置する要件はない
- 最下層が `kubernetes.io/hostname` の場合に限り、Kueue は割り当て先を選ぶときにノードの Taint を考慮する

`kubernetes.io/hostname` は kubelet が全ノードに付与するため、ラベルの追加は不要である。`levels` は作成後に変更できない。

#### ResourceFlavor の設定

**ClusterQueue に含まれる全 flavor の ResourceFlavor に `topologyName` を設定する。** 全 flavor に設定されていれば、Job に TAS 用の annotation がなくても TAS が適用される。1 つでも設定のない flavor があると、annotation のない Job は TAS の対象と見なされず、`topologyName` を設定した flavor の新しいジョブがすべて admit されなくなる。flavor を追加するときに設定を忘れると、既存の flavor のジョブも止まる。

`topologyName` を設定した ResourceFlavor の `spec` は変更できない。Taint の変更や TAS の無効化には、ResourceFlavor の作り直しが必要である（[operations.md](../operations.md) §8.7 参照）。`topologyName` のない ResourceFlavor に追加することはできる。

#### 割り当ての動作

- ノードごとの空きは、Ready かつスケジュール可能なノードの allocatable から、admit 済みのジョブに割り当てた量と、TAS の対象でない Pod（DaemonSet の Pod など）の request を差し引いて求める
- 割り当て先のノードは kube-scheduler ではなく Kueue が選ぶ。Kueue は Pod の `nodeSelector` にノード名（`kubernetes.io/hostname`）を設定してから Pod を開始させる。TAS 用の annotation のないジョブには、全 Pod が 1 台に収まるノードのうち、空きが最も少ないものを選ぶ。1 台に収まらなければ、空きの少ないノードから順に割り当てる
- sweep の後続の Pod は、割り当て済みのノードのうち、枠が空いたノードに割り当てられる

#### ノードの停止に関する feature gate

次の 2 つの feature gate を無効にする（設定方法は [deployment.md](../deployment.md) §15 参照）。どちらも Kueue v0.16.4 では既定で有効であり、公式ドキュメントも有効にすることを推奨している。それでも無効にするのは、実行中のジョブを強制終了しない方針（§2）を優先するためである。

| feature gate | 有効な場合の動作 | 無効にする理由 |
|---|---|---|
| `TASFailedNodeReplacementFailFast` | 停止したノードの代わりを 1 回だけ探し、見つからなければジョブ全体を中断する | 正常なノードで実行中のタスクも止まる |
| `TASReplaceNodeOnPodTermination` | ノードが停止し、そのノードの Pod が終了処理に入ると、30 秒待たずに代わりを探す。割り当てが外れたノードに残る Pod は Kueue が失敗にする | 代わりのノードがないと、停止したノードに割り当てられた後続の Pod が失敗にされる。sweep は再試行しない（`backoffLimitPerIndex: 0`）ため、残りの全タスクが実行されないまま失敗になる |

両方を無効にすると、Kueue はノードが 30 秒以上 NotReady になるか削除されたときに代わりのノードを探し、見つかるまで続ける。失敗するのは停止したノードで実行中だったタスクだけで、正常なノードのタスクは継続し、後続の Pod は代わりのノードが見つかるまで待つ。

ただし、1 つのジョブに割り当てられた複数のノードが同時に停止した場合は、この設定でもジョブ全体が中断される。

#### 想定される制約

- **cjob 以外の Pod からは枠を保護できない**: Kueue は、TAS の対象でない Pod がノードに置かれることを止められない。計算ノードを cjob 専用とする前提（[prerequisites.md](prerequisites.md) §1）が必要である
- **sweep の終盤にノードの枠が解放されない**: 残りタスク数が並列数を下回ると flavor の合計の quota は減るが、ノードの枠は sweep が終了するまで並列数分のまま確保される。その間、空いているように見えるノードでも他のジョブは待つ。Kueue の仕様であり、設定では変えられない。影響は、残りタスク数が並列数を下回ってから最後のタスクが終わるまでに限られ、長くても残りのタスクのうち最も長いものの実行時間である
- **cordon したノードの sweep は他のノードに移らない**: cordon は代わりのノードを探す条件に含まれない。割り当て済みの sweep の後続の Pod は、cordon したノードに割り当てられたまま配置を待つ（保守の手順は [operations.md](../operations.md) §7.4 参照）
- **ResourceFlavor を作り直すと、実行中のジョブの割り当てが失われる**: Kueue はノードごとの割り当て量を ResourceFlavor ごとにメモリ上で管理し、ResourceFlavor を削除すると破棄する。同じ名前で作り直しても、実行中のジョブの分は数え直されない。kueue-controller-manager を再起動すると、Workload に記録された割り当てから計算し直す（手順は [operations.md](../operations.md) §8.7 参照）
- **Kueue のログにエラーが繰り返し記録される**: 完了数が並列数を超える sweep では、`failed to read rank information from pods` が記録される。割り当ては正しく行われるため、対処は不要である
- **Kueue の更新時に確認が必要である**: TAS と上記の feature gate は v0.16.4 では beta である。更新する前に、feature gate の名前・既定値・動作が変わっていないことを確認する

## 2. ClusterQueue

単一の ClusterQueue に全 ResourceFlavor を配置する。全 flavor のジョブは同じキューで管理され、Kueue が ResourceFlavor の `nodeLabels` に基づいてノードを自動的に振り分ける。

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
    withinClusterQueue: Never   # 実行中ジョブの強制終了を禁止
```

Kueue は同じリソース名を複数の `resourceGroups` に含めることを許可しないため、cpu / memory / nvidia.com/gpu を 1 つの `resourceGroups` にまとめ、全 flavor を配置する。GPU を持たない flavor は `nvidia.com/gpu` の nominalQuota を `"0"` に設定する。

### flavor の追加

新しい flavor を追加する場合は、`resourceGroups[0].flavors` リストに新しいエントリを追加する。先に、その ResourceFlavor に `topologyName` が設定されていることを確認する（§1.4）。各 flavor は `coveredResources` に含まれる全リソースの nominalQuota を宣言する必要がある（そのリソースを持たない場合は `"0"` に設定する）。

```yaml
# 例: H100 GPU ノードの flavor を追加
- name: gpu-h100
  resources:
    - name: cpu
      nominalQuota: "128"
    - name: memory
      nominalQuota: "1000Gi"
    - name: nvidia.com/gpu
      nominalQuota: "8"
```

**異なる GPU ベンダーの場合:** AMD GPU（`amd.com/gpu`）など、異なるリソース名の GPU を使用する場合は、そのリソース名を `coveredResources` に追加する必要がある。この場合、既存の全 flavor にもそのリソースの nominalQuota（`"0"`）を追加する。

### flavor 間のリソース分離

Dispatcher は Job Pod の `nodeSelector` にユーザーが指定した flavor の `nodeLabels`（`cjob.io/flavor: <flavor名>`）を必ず設定する。Kueue は workload の `nodeSelector` と ResourceFlavor の `nodeLabels` を照合し、一致しない flavor を admission 候補から除外する。したがって、ある flavor 向けに投入されたジョブが別の flavor の quota を消費することはない。

単一 ClusterQueue 構成では cohort 間の貸借は発生しないため、`cohortName` および `lendingLimit` は設定しない。将来、複数の ClusterQueue を cohort に所属させてリソースを共有する構成に変更する場合は、そのタイミングで `cohortName` と必要に応じた `lendingLimit` を設定する。

### 設計判断

各 flavor の `nominalQuota` はその flavor に属するノードの allocatable に合わせて設定する。`cjobctl cluster set-quota` で更新できる。

`BestEffortFIFO` を採用する理由：空きリソースがあれば他ユーザーの idle quota を利用できる（1ユーザーが全コアを使える）ため、かつ `StrictFIFO` では1ユーザーの大量投入が全体を止める可能性があるため。単一 ClusterQueue 内でのユーザー間リソース共有はこの `queueingStrategy` が担う。

preemption を禁止する理由：研究計算ではジョブが途中で強制終了されると結果が失われるケースが多いため。

以上の設定により：`BestEffortFIFO` により空きリソースは他ユーザーが利用できる。`preemption.withinClusterQueue: Never` により実行中のジョブは強制終了されない。Dispatcher が Job Pod に設定する `nodeSelector` により、Kueue は対応する flavor の ResourceFlavor のみを admission 候補とし、ノードへの振り分けも `nodeLabels` に従って行われる。各 flavor の中では、TAS が割り当て先のノードを決める（§1.4）。

## 3. LocalQueue

各 user namespace に作成する。

```yaml
apiVersion: kueue.x-k8s.io/v1beta2
kind: LocalQueue
metadata:
  name: default
  namespace: user-alice
spec:
  clusterQueue: cjob-cluster-queue
```

ResourceQuota およびリソース制限の設定については [resources.md](resources.md) を参照。

## 4. Kubernetes Job テンプレート

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  namespace: user-alice
  name: cjob-alice-1    # cjob-<username>-<job_id> 形式
  labels:
    kueue.x-k8s.io/queue-name: default   # Dispatcher が KUEUE_LOCAL_QUEUE_NAME の値を動的に設定
    cjob.io/job-id: "1"          # job_id（Dispatcher が動的に設定）
    cjob.io/namespace: user-alice  # namespace（Dispatcher が動的に設定）
spec:
  ttlSecondsAfterFinished: 300      # 完了後 5分で Job / Pod を削除
  template:
    spec:
      restartPolicy: Never
      nodeSelector:                           # RESOURCE_FLAVORS の label_selector から Dispatcher が動的に設定
        cjob.io/flavor: "cpu"
      tolerations:                            # JOB_NODE_TAINT の値から Dispatcher が動的に生成（空の場合は省略）
        - key: "role"
          operator: "Equal"
          value: "computing"
          effect: "NoSchedule"
      containers:
        - name: worker
          image: your-registry/cjob-jupyter:2.1.0   # Dispatcher が DB から取得した image を動的に設定
          workingDir: /home/jovyan/project-a/exp1
          command: ["/bin/bash", "-lc"]
          args:
            - |
              # LOG_DIR は jobs.log_dir の値から設定する。以下は LOG_BASE_DIR が既定値の場合の例
              # 通常ジョブ: LOG_DIR=/home/jovyan/.cjob/logs/<job_id>
              # sweep ジョブ: LOG_DIR=/home/jovyan/.cjob/logs/<job_id>/$CJOB_INDEX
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
              # nvidia.com/gpu: "1"   # GPU ジョブの場合のみ Dispatcher が動的に追加
            limits:
              cpu: "2"
              memory: "4Gi"
              # nvidia.com/gpu: "1"   # GPU ジョブの場合のみ Dispatcher が動的に追加
      volumes:
        - name: workspace
          persistentVolumeClaim:
            claimName: alice   # Dispatcher が DB から取得した user を動的に埋め込む
```
