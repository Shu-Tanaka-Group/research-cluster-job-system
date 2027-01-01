# Watcher / Reconciler 設計

## 1. 役割

Watcher / Reconciler は Kubernetes 側の実行状態を DB に反映する。

- Job 状態の監視
- Pod 状態の監視
- `RUNNING` / `SUCCEEDED` / `FAILED` への遷移
- 制限時間（`time_limit_seconds`）の強制
- `DISPATCHED` のまま滞留したジョブの `QUEUED` 差し戻し（配置不能ジョブのガード）。コンテナの起動に失敗し続けるジョブは `FAILED` 遷移
- コンテナイメージを取得できないジョブの `FAILED` 遷移（イメージ pull 失敗の検知）
- `CANCELLED` ジョブの K8s Job 削除
- `DELETING` ジョブの K8s Job 削除・DB レコード削除・カウンターリセット
- orphan Job 検出
- DB と Kubernetes のズレ修正
- Prometheus カウンターメトリクス（`cjob_jobs_completed_total` / `cjob_jobs_unschedulable_requeued_total`）の提供（`WATCHER_METRICS_PORT` で `/metrics` エンドポイント）

Watcher は、メインループの開始前と各スキャンサイクル完了時に `/tmp/liveness` ファイルをタッチする。開始前にもタッチするのは、停止中に処理が溜まった状態から復帰すると最初のサイクルが長くなるためである。サイクル完了時のタッチだけでは、最初のサイクルが終わるまでファイルが存在せず probe が失敗し続け、再起動を繰り返すおそれがある。Kubernetes の Liveness probe がこのファイルの最終更新時刻を確認し、ループ停止を検知して再起動できるようにする（[deployment.md](../deployment.md) §13.5 参照）。

Watcher は K8s Job の `cjob.io/namespace` ラベルから直接 namespace を取得するため、namespace の命名規則に依存しない（Watcher は既存のラベルを読み取るのみで、namespace 名の構築は行わない）。

## 1.1 ノードリソース同期

Watcher は K8s API からノードの `allocatable` リソースを定期取得し、DB の `node_resources` テーブルに書き込む（[database.md](database.md) §6 参照）。

- 取得間隔は `NODE_RESOURCE_SYNC_INTERVAL_SEC`（デフォルト 300 秒）で制御する。メインループ（`DISPATCH_BUDGET_CHECK_INTERVAL_SEC` 間隔）の N サイクルに 1 回実行する
- `RESOURCE_FLAVORS` 設定（[resources.md](resources.md) 参照）の各 flavor 定義を順にイテレーションし、`label_selector` で K8s API からノードを取得する。各ノードにはその flavor 定義の `name` を flavor 値として記録する
- GPU リソース数は flavor 定義の `gpu_resource_name` を使って `status.allocatable` から取得する。`gpu_resource_name` が未設定の flavor は GPU 数を 0 として記録する
- 各 flavor の取得結果をノード名で重複排除してマージする。複数の flavor のラベルに一致するノードは、`RESOURCE_FLAVORS` で先に定義された flavor が優先される
- DB に記録する CPU・memory は DaemonSet Pod の request 分を差し引いた effective allocatable である（CPU・memory のみ対象、GPU は差し引かない）。`list_pod_for_all_namespaces()` を `WATCHER_K8S_LIST_PAGE_SIZE` でページ取得し（§5.2 参照）、ページごとに `metadata.ownerReferences` に `kind: DaemonSet` を含みかつ `spec.nodeName` が設定済みかつ `status.phase` が `Pending` / `Running` の Pod をノード単位で集計する（ページ取得が終わった時点で生 Pod オブジェクトは破棄される）。各 Pod の `spec.containers[].resources.requests` を合計して `allocatable` から差し引く（initContainers は対象外）。requests 未設定のコンテナは 0 として扱い、差し引き結果が負になる場合は 0 にクランプする
- 初回は Watcher 起動直後に即実行し、以降は設定間隔で繰り返す
- K8s API から取得したノード一覧に存在しないが DB に残っているノード（撤去・ラベル除去）は DELETE する
- K8s API 呼び出し失敗時はログを出力してスキップし、次回サイクルで再試行する（DB の既存データはそのまま維持される）。特定 flavor のノード取得に失敗しても、他の flavor のノード同期は継続する。DaemonSet Pod 取得 API の呼び出しが失敗した場合は、当該サイクルの node 同期全体をスキップする（不正確な effective allocatable を DB に書き込まないため）

## 1.2 nominalQuota 同期

Watcher は K8s API から ClusterQueue の nominalQuota を定期取得し、DB の `flavor_quotas` テーブルに書き込む（[database.md](database.md) §7 参照）。

- ノードリソース同期（§1.1）と同じサイクルで実行する
- `CustomObjectsApi.get_cluster_custom_object()` で ClusterQueue（`CLUSTER_QUEUE_NAME`、デフォルト `cjob-cluster-queue`）を取得する
- `spec.resourceGroups[0].flavors[]` の各 flavor について、`resources[]` から nominalQuota を読み取る。リソース名 `cpu` → cpu 列、`memory` → memory 列、それ以外 → gpu 列にマッピングする
- K8s API 呼び出し失敗時はログを出力してスキップし、次回サイクルで再試行する（DB の既存データはそのまま維持される）

## 1.3 ResourceQuota 同期

Watcher は K8s API から各 user namespace の ResourceQuota 使用状況を定期取得し、DB の `namespace_resource_quotas` テーブルに書き込む（[database.md](database.md) §8 参照）。

- `RESOURCE_QUOTA_SYNC_INTERVAL_SEC`（デフォルト 10 秒）の間隔で実行する。ノードリソース同期（§1.1）や nominalQuota 同期（§1.2）とは独立したサイクルで動作する
- `CoreV1Api.list_namespace(label_selector=USER_NAMESPACE_LABEL)` で全ユーザー namespace を取得する。ジョブの有無に関わらず全ユーザー namespace を追跡対象とする（JupyterHub 等の User Pod によるリソース消費をジョブ投入前から把握するため）
- `CoreV1Api.list_resource_quota_for_all_namespaces(field_selector="metadata.name=RESOURCE_QUOTA_NAME")` で全 namespace の ResourceQuota を 1 回の API コールで取得する
- 取得結果からユーザー namespace に該当するもののみを処理し、`spec.hard` と `status.used` から `requests.cpu`、`requests.memory`、GPU リソース（`RESOURCE_FLAVORS` 設定の `gpu_resource_name` を使用）、および `count/jobs.batch` を取得する。CPU / memory / GPU 数・Job 数は、それぞれ `parse_cpu_millicores()` / `parse_memory_mib()` / `parse_count()` でパースする（[resources.md](resources.md) §3 参照）。`count/jobs.batch` は `spec.hard` に含まれている場合のみ整数値を取得し、含まれていない場合は `NULL` として UPSERT する
- ユーザー namespace に該当する ResourceQuota が取得結果に含まれない場合は DB の該当行を DELETE する。Dispatcher はその namespace に対して制限なしとして扱う
- K8s API エラーの場合はログを出力して処理をスキップし、DB の既存データを維持する
- 数値に変換できない値（[resources.md](resources.md) §3 参照）や、DB の `INTEGER` に収まらない値（約 214 万コアを超える CPU、2 PiB 以上のメモリなど）がある namespace は、エラーログを出力して更新を見送り、DB の行を前回の値のまま残す。他の namespace の同期は続ける。行を削除すると、Dispatcher が制限なしとして扱うためである。一度も同期できていない namespace は行がないため、制限なしとして扱われるが、Kubernetes 側の ResourceQuota は有効である
- ユーザー namespace でなくなった namespace（ラベル除去）の行を DELETE する

## 2. 必要性

Dispatcher が DB スキャンで Job を作成しても、その後の実行状態（RUNNING / SUCCEEDED / FAILED）は Kubernetes 側でのみ確定する。
Dispatcher だけでは K8s Job の完了・失敗を検知できないため、Watcher が必要である。

## 3. 最小アルゴリズム

1. Kubernetes Job 一覧を `WATCHER_K8S_LIST_PAGE_SIZE`（§5.5）で定期監視し、ページごとに軽量 dataclass（§5.1）に変換する。**API 呼び出しがいずれかのページで失敗した場合は reconcile サイクル全体をスキップする**（ステップ 2〜9 および DELETING Phase 2 は K8s Job 一覧が完全であることを前提としており、不完全な一覧で処理を続行するとステップ 8 が正常なジョブを FAILED に誤遷移させ、DELETING Phase 2 が K8s Job 残存のまま DB をクリーンアップする危険がある）
2. Job の `status.conditions` を以下のルールで解釈する

   | K8s Job の `status.conditions` | DB status | 備考 |
   |---|---|---|
   | `type: Complete, status: True` | `SUCCEEDED` | |
   | `type: Failed, status: True, reason: DeadlineExceeded` | `FAILED` | `last_error` に `"time limit exceeded"` を設定。cjob は K8s Job に `activeDeadlineSeconds` を設定しないため（制限時間は §3 ステップ 9 で強制する）、この条件が出現するのは本変更以前に作成された Job か、手動で `activeDeadlineSeconds` を付与された Job に限られる |
   | `type: Failed, status: True` | `FAILED` | Pod の exit code 非0・起動失敗を含む。コンテナが起動しなかった場合は、`last_error` に理由を設定する（後述の「起動失敗の理由の記録」を参照） |
   | 条件なし・`status.active > 0` かつ `status.ready > 0` | `RUNNING` | 初回 RUNNING 遷移時に `started_at` を記録し、全 Pod の `spec.nodeName` から `node_name` を取得して記録し、`namespace_daily_usage` に累計消費量を加算する（[database.md](database.md) §5.2 参照） |
   | 条件なし・sweep で、終了したタスクがあり、「実行の判定」（後述）に該当する | `RUNNING` | 上と同じ処理を行う。判定の詳細は §4.3 を参照 |

   **Pending Pod の扱い:** K8s Job の `status.active` は "pending and running pods which are not terminating" の数であり、ノードリソース不足等で Pod が Pending のまま留まっている Job でも `active > 0` になる。Pending Pod を RUNNING と誤判定しないため、`status.ready`（Pod の `Ready` condition が True のもの、K8s 1.26 で GA となった `JobReadyPods` 機能）の併用で「実際にコンテナが Running 中の Pod」が存在することを確認する。cjob ジョブは readiness probe を持たないため、kubelet のデフォルト挙動により全コンテナが Running になった時点で Pod Ready は True となり、`ready > 0` は「少なくとも 1 つの Pod のコンテナが Running 中」と等価になる。`status.ready` は `list_job_for_all_namespaces()` のレスポンスに既に含まれているため、追加の K8s API / etcd 負荷は発生しない（最低 K8s バージョン要件は [prerequisites.md](prerequisites.md) §1 参照）。

   **完了フォールバック（使用量記録）:** 1 スキャンサイクル以内に完了したジョブは Watcher が RUNNING を観測できず、DISPATCHED から直接 SUCCEEDED / FAILED に遷移する。この場合 `started_at` は NULL のままなので、完了遷移時に `started_at` が NULL であれば `_record_resource_usage` を呼び出して `namespace_daily_usage` に使用量を加算する。`started_at` は NULL のまま維持する（実際に RUNNING を観測していないため）。sweep ジョブにも同じフォールバックが適用される。ただし、`FAILED` に遷移するジョブが次の「未起動の判定」に該当する場合は加算しない。

   **未起動の判定:** 次の条件をすべて満たすジョブは、どのコンテナも起動していないと確認できたものとして扱う。ノードが Pod の受け入れを拒否した場合（`UnexpectedAdmissionError` / `OutOfcpu` 等）や、イメージに `/bin/bash` がない場合（`StartError`）が該当する。

   - K8s Job の `status.succeeded` が 0（未設定を含む）で、`status.failed` が 1 以上である
   - 未起動と確認できた Pod の数が `status.failed` 以上である。Pod が削除されて不足する場合は、確認できないものとして扱う
   - 実行された可能性のある Pod がない。次のどちらかに該当する Pod が 1 つでもあれば、確認できないものとして扱う
     - コンテナが起動した形跡がある（`state.running`、または `state.terminated` の `startedAt` が Unix epoch より後）。`status.phase` は問わない。kubelet は、コンテナが終了しても Pod の停止処理が終わるまで `status.phase` を更新しないため、phase だけでは見落とすためである
     - 終了している（`status.phase` が `Succeeded` または `Failed`）が、未起動と確認できない

   3 つ目の条件は、終了していないジョブの判定（sweep の `RUNNING` への遷移とステップ 11）で必要になる。Pod は K8s Job 一覧より後に取得するため、`status.failed` に数えられていない未起動の Pod が含まれうる。数の比較だけでは、実行済みのタスクがある sweep を未起動と誤判定するおそれがある。

   未起動と確認できた Pod とは、`status.phase` が `Failed` で、次のどちらかに該当するものである。

   | Pod の `status.containerStatuses` | 状況 |
   |---|---|
   | 空（未設定を含む） | ノードが Pod の受け入れを拒否した。kubelet は `phase` / `reason` / `message` だけを設定する |
   | 全コンテナが `state.terminated` で、`startedAt` が Unix epoch（`1970-01-01T00:00:00Z`）以前 | コンテナの作成後、起動に失敗した。containerd は起動時刻を記録しないため、epoch になる |

   Pod が存在しない場合、Pod の取得に失敗した場合、`startedAt` が未設定の場合は確認できないため、加算する。`startedAt` が未設定になるのは、kubelet がコンテナの状態を取得できなかったとき（`ContainerStatusUnknown`）で、実行後にも起こるためである。Pod の情報は §5.4 のキャッシュから取得する。現在の K8s Job の Pod だけを対象とし、同じ名前の以前の K8s Job の Pod は含まない。

   想定される制約:

   - 起動前のノード障害では、Pod が削除されるか `ContainerStatusUnknown` になるため、実行されていなくても加算される場合がある
   - 起動直後に kubelet が再起動し、再起動後の kubelet が Pod の受け入れを拒否すると、実行済みでも `containerStatuses` が空になりうる。`RUNNING` を観測する前に起きた場合に限り、加算されない
   - ステップ 11 で、実行済みのタスクの Pod がすでに削除されており、かつ K8s Job 一覧の取得後に別の Pod が起動に失敗すると、その Pod の数で `status.failed` が満たされ、実行済みの sweep でも加算されない。イメージ pull 失敗とも重なる必要があり、まれであるため許容する
   - コンテナランタイムが cri-dockerd の場合、起動に失敗したコンテナの `startedAt` に作成時刻が入るため、起動失敗を検出できず加算される

   **起動失敗の理由の記録:** コンテナの起動に失敗したジョブはログを残さないため、ログから原因を調べられない。そこで、`RUNNING` を観測せずに `FAILED` になるジョブが「未起動の判定」に該当し、起動に失敗した Pod（上の表の 2 行目）があれば、そのうちの 1 つから reason・メッセージ・イメージ名を `last_error` に設定する。

   - 形式: `"container failed to start: <reason>: <メッセージ> (image: <イメージ名>)"`。メッセージがなければ省略する
   - 例: `"container failed to start: StartError: failed to create containerd task: ... exec: \"/bin/bash\": stat /bin/bash: no such file or directory (image: docker.io/library/busybox:1.37.0)"`
   - 削除処理中の Pod（`metadata.deletionTimestamp` が設定済み）は使わない。起動の途中で削除された Pod の失敗は、イメージやコマンドの問題を示すとは限らないためである
   - 実行されたタスクがある sweep には設定しない。起動の失敗が全体の原因とは限らず、失敗したタスクは `failed_indexes` とログで調べられるためである
   - `DeadlineExceeded` による `"time limit exceeded"` は上書きしない

   滞留ガード（ステップ 10）が `FAILED` にするジョブにも、同じ形式で設定する。

   **実行の判定:** status が `DISPATCHED` であっても、タスクが実行済みの場合がある。実行の開始から Watcher が観測するまでに時間差があり、短時間のタスクは `RUNNING` を観測する前に終わりうるためである。そこで、次の条件のいずれかを満たせば、実行されたものとして扱う。

   - K8s Job の `status.ready` または `status.succeeded` が 1 以上である
   - 実行された可能性のある Pod がある（「未起動の判定」の 3 つ目の条件と同じ基準）
   - `status.failed` が 1 以上で、「未起動の判定」に該当しない

   判定の結果は次のように使う。

   - **sweep の状態同期（ステップ 4）**: 終了したタスクがある sweep が該当すれば `RUNNING` にする（§4.3）
   - **K8s Job の削除（ステップ 5・6・11）**: 該当するジョブには、完了フォールバックと同じ計算で使用量を加算する
   - **滞留ガード（ステップ 10）**: 該当するジョブは差し戻さない

   K8s Job の値だけでなく Pod も見るのは、値に反映される前の起動や終了を拾うためである。Pod の取得に失敗した場合は、K8s Job の値だけで判定する。すべて 0 であれば実行されていないとみなす。「確認できない場合も加算する」という原則（[database.md](database.md) §5.2）の例外とするのは、配置や pull を待っていただけのジョブに、制限時間分の全量を加算しないためである。

   想定される制約: Pod の取得から K8s Job の削除までの間に始まったタスクは検知できない。実行できる時間はごく短いため許容する。

3. `cjob.io/job-id` ラベルと `cjob.io/namespace` ラベルから対応する `job_id` を特定する（`k8s_job_name` による照合は使用しない）
4. DB 状態を更新する。ただし DB の status が `CANCELLED` または `DELETING` のジョブは上書きしない（K8s 側が完了・失敗していても DB の意図的な状態を維持する）。なお `HELD` ジョブは K8s Job が未作成のためこのステップの対象にならない。サイクルの途中で行われたキャンセルなども、「ジョブの更新とキャンセルの競合」（本節の末尾）の規則により上書きしない
5. DB の status が `CANCELLED` のジョブに対応する K8s Job が存在する場合は削除する（K8s Job 削除後も DB の status は `CANCELLED` のまま維持する）

   **削除前の使用量の記録:** `RUNNING` を観測する前にキャンセルされたジョブが加算を免れないよう、`started_at` と `finished_at` がどちらも NULL で、ステップ 2 の「実行の判定」に該当するジョブには、K8s Job を削除する前に使用量を加算する。ステップ 6 のフェーズ 1 でも同じ処理を行う。

   - **`started_at` の記録**: 加算と同じトランザクションで `started_at` に現在時刻を設定し、加算済みの印とする。K8s Job の削除に失敗して次のサイクルで再び処理しても、二重に加算しない。値は実際の開始より遅れることがある
   - **`finished_at` を見る理由**: `RUNNING` を観測せずに終了したジョブは、`started_at` が NULL のまま、終了時に加算の要否を判定済みである。`cjob reset` で `DELETING` になったときに再び加算しないよう、`finished_at` で区別する。`CANCELLED` への遷移では `finished_at` を設定しない
   - **処理順序**: ステップ 9 と違い、DB の更新を削除より先に行う。削除を先にすると、commit の前に Watcher がクラッシュした場合に、判定に使う K8s Job が失われて加算できなくなる。status は変更しないため、削除に失敗して K8s Job が残っても、ステップ 9 のような不整合は起きない
   - **更新件数が 0 の場合**: 読み込んだ後に status が変わっている（`CANCELLED` → `DELETING` など）。K8s Job を削除せず、次サイクルで判定し直す

   想定される制約: `cjob cancel` の直後に `cjob delete` でジョブを削除すると、DB の行がなくなるため、K8s Job はステップ 7 で orphan Job として削除され、使用量は加算されない。加算を免れる計算は 1 回あたり 1 スキャンサイクル（約 10 秒）× 並列数に限られ、毎回 dispatch と Pod の起動を待つ必要があるため、故意に繰り返せることを含めて許容する。
6. DB の status が `DELETING` のジョブを二フェーズで処理する

   **フェーズ 1（削除要求）：**
   対応する K8s Job が存在する場合は、ステップ 5 と同じく必要なら使用量を加算したうえで削除する（`propagation_policy="Background"` で Pod も連動削除）

   **フェーズ 2（完了確認とクリーンアップ）：**
   次以降のスキャンサイクルで、namespace 内の全 `DELETING` ジョブについて対応する K8s Job が K8s 上に存在しないことを確認する。全件の K8s Job が消滅していた場合、以下を namespace ごとに**単一トランザクション**で実行する。

   1. namespace のロックを取る（[database.md](database.md) §2 参照）
   2. `jobs` テーブルから該当 namespace の `DELETING` のレコードを削除する（`job_events` は `ON DELETE CASCADE` で連動削除される）
   3. 該当 namespace にジョブが 1 件も残っていなければ、`user_job_counters` の `next_id` を 1 にリセットする

   （トランザクション内で途中クラッシュした場合はすべてロールバックされ、次のサイクルで再実行される）

   **投入されたジョブを巻き込まないための条件:** `DELETING` のジョブがある間は投入が拒否されるため（[api.md](api.md) §14 参照）、通常は他の状態のジョブは存在しない。ただし、Watcher が `DELETING` のジョブを読み込んだ後に別の Watcher がクリーンアップを終えると、投入が受け付けられ、新しいジョブが存在しうる。Watcher は Replica 1 だが、デプロイ中は新旧の Pod が一時的に重なる。そのため、読み込んだ時点の情報に頼らず、ロックを取ってから次の 2 つを条件にする。

   - **削除の対象を `DELETING` に限定する**: 新しいジョブを削除しない
   - **ジョブが残っていれば `next_id` を戻さない**: 残ったジョブと job_id が衝突しない。このときは warning ログを出力する

   （`propagation_policy="Background"` の削除は非同期で完結するため、フェーズ 1 と同一サイクルでフェーズ 2 を実行してはならない）

7. `cjob.io/job-id` ラベルに対応する DB レコードが存在しない K8s Job（orphan Job）は削除する。加算に必要な情報が DB にないため、使用量は加算しない（ステップ 5 の制約を参照）
8. DB 上で DISPATCHED / RUNNING だが、対応する K8s Job が K8s 上に存在しないジョブを FAILED に遷移させる（`last_error` に `"K8s Job not found (TTL expired or manually deleted)"` を設定し、`finished_at` を現在時刻に設定する）。これにより `ttlSecondsAfterFinished` による K8s Job の自動削除や、手動削除によって DB と K8s の状態が乖離した場合に自動修復される

   **Dispatcher grace period:** DISPATCHED ジョブのうち `dispatched_at` が「サイクルの開始時刻 − `WATCHER_DISPATCH_GRACE_SEC`」より新しいものは対象外とする。本ステップの実行時刻ではなくサイクルの開始時刻（K8s Job 一覧の取得直後）を基準にするのは、途中の API 呼び出しに時間がかかっても猶予期間が短くならないようにするためである。Dispatcher がジョブを投入した直後に Watcher が reconcile サイクルを回すと、そのサイクルの先頭で取得した K8s Job 一覧には新しく作成された Job がまだ含まれない race が発生し、この保護が無いと新規ジョブが即座に FAILED として誤記録される。RUNNING ジョブには grace period を適用しない（1 度でも K8s Job を観測できていれば次サイクルでも観測できるため、消失は実際の削除を意味する）

9. 実行時間が制限時間を超えたジョブを終了させる（制限時間の強制）

   K8s Job の `activeDeadlineSeconds` は使用せず、Watcher が `started_at` 起点で制限時間を強制する。K8s の `.status.startTime` は Kueue が suspend を解除した時点で確定するため、その後 kube-scheduler が Pod をノードに配置するまでの Pending 滞留時間が制限時間に算入されてしまう。これを避けるため、実際に実行が始まった時刻（`started_at`）を起点とする。

   **対象:** `status = 'RUNNING'` かつ `started_at IS NOT NULL` かつ `started_at + time_limit_seconds < NOW()` のジョブ

   **処理順序:** K8s Job を `propagation_policy="Background"` で削除し（Pod も連動削除され、SIGTERM 後 grace period で終了する）、**削除成功（404 を含む）を確認してから** DB を更新する。`status` を `FAILED`、`last_error` を `"time limit exceeded"`、`finished_at` を現在時刻に設定し、`job_events` に `FAILED` を追加し、`cjob_jobs_completed_total{status="failed"}` をインクリメントする。使用量（`namespace_daily_usage`）は RUNNING 遷移時に計上済みのため加算しない

   削除の失敗は、原因によって次のように扱う。

   - **API エラー（404 を除く）**: 特定の Job に固有の場合があるため、そのジョブだけを次サイクルに回し、処理を続ける
   - **接続エラー**: そこでサイクルを終える。それまでの更新は commit 済みであり、取り消さない。残りの処理は次サイクルで行う

   残りの処理を続けないのは、接続できない API サーバーに 1 件ずつ削除を試みると liveness probe のしきい値を超えうることと、待っている間に古くなった K8s Job 一覧をもとに DB を更新しないためである。

   削除の接続のタイムアウトは 3 秒とする。クライアントは最大 3 回再試行するため、API サーバーに接続できないときは約 12 秒でサイクルを終える。応答のタイムアウトは設定しない。API サーバーが削除を受け付けていても、応答が遅いだけで失敗とみなすと、次サイクルのステップ 8 がそのジョブを「K8s Job not found」として `FAILED` にするためである。

   これらの扱いは、K8s Job を削除するすべてのステップに共通する。

   削除を先に行うのは、逆順にすると削除失敗時に K8s Job が生き残り、そのジョブが完走した際にステップ 4 が `SUCCEEDED` で DB を上書きしてしまうためである（terminal 状態復帰ガードは RUNNING への遷移しか防いでいない）。削除先行であれば、削除に失敗したジョブは RUNNING のまま次サイクルで再試行される。

   削除成功後・DB commit 前に Watcher がクラッシュした場合、次サイクルのステップ 8 がこのジョブを拾い `last_error` が `"K8s Job not found (TTL expired or manually deleted)"` になる。この間隔は削除の応答を受け取ってから直後の commit までの短い時間であり、最終状態（FAILED）は正しいため許容する。

   **実行位置:** ステップ 4 の状態同期をすべて終えた後、ステップ 8 の消失チェックより前に実行する。ステップ 4 より後にすることで、当該サイクルで自然に SUCCEEDED / FAILED へ遷移したジョブを誤って削除しない。ステップ 8 より前にすることで、本ステップで FAILED にしたジョブがステップ 8 に二重に拾われない

   **想定される制約:**

   - 検知の粒度はスキャンサイクル間隔（`DISPATCH_BUDGET_CHECK_INTERVAL_SEC`、デフォルト 10 秒）になる。24 時間の制限時間に対して無視できる誤差である
   - Watcher が長時間停止した場合、制限時間を超えたジョブが走り続ける。liveness probe によりループ停止は自動復帰するが、crash loop 等は復帰しない。影響はリソース占有に限られ、データ損失は発生しない
   - 特定の K8s Job の削除が毎回接続エラーになると、サイクルがそこで終わり、それより後の処理が進まない
   - API サーバーに接続できても応答がない、または非常に遅い状態が続くと、liveness probe がサイクルの途中で Watcher を再起動する。それまでの更新は commit 済みだが、残りの処理は進まない。削除の応答を待っていたジョブは、K8s Job が削除されていれば次サイクルのステップ 8 が `FAILED` にする
   - `started_at` は Watcher が RUNNING を観測した時刻であり、コンテナの実際の起動時刻より最大 1 スキャンサイクル遅れる。最初のタスクの実行中を観測できなかった sweep では、タスクの終了を観測した時刻になるため、終了が K8s Job に反映されるまでの時間もさらに遅れる。どちらもユーザーに有利に働くため許容する
   - 本変更以前に作成された K8s Job は `activeDeadlineSeconds` を保持したまま実行を継続するため、ロールアウト時点で実行中のジョブには旧挙動が残る（[migration](../migration.md) 参照）

10. `DISPATCHED` のまま滞留したジョブを `QUEUED` に差し戻す（配置不能ジョブのガード）。コンテナの起動に失敗し続けるジョブは、差し戻さずに `FAILED` に遷移させる

    cjob は K8s Job に `activeDeadlineSeconds` を設定しない（ステップ 9）ため、どのノードにも配置できないまま `DISPATCHED` に張り付いたジョブを終了させる仕組みが存在しない。放置すると ClusterQueue の quota と namespace の ResourceQuota を無期限に占有し、他ユーザーのジョブの admit を妨げる。Dispatcher の per-node bin-packing プレチェック（[dispatcher.md](dispatcher.md) §2.6）は滞留の発生確率を下げるが、Kueue の割り当て先とのずれや `node_resources` の同期遅延により滞留は残り得る（§2.6.5）。本ステップはその最終防衛線である。

    **対象:** 以下をすべて満たすジョブ

    - `status = 'DISPATCHED'`
    - `dispatched_at IS NOT NULL` かつ `dispatched_at + WATCHER_DISPATCH_TIMEOUT_SEC < NOW()`
    - 当該サイクルで取得した K8s Job 一覧に対応する K8s Job が存在する
    - イメージ pull 失敗の検知（ステップ 11）が除外したジョブではない
    - 実行を開始したジョブではない（後述の「実行を開始したジョブの除外」を参照）

    K8s Job が存在するものに限定するのは、K8s Job が消失しているジョブはステップ 8 の管轄（`FAILED` 遷移）であり、本ステップが差し戻してしまうとステップ 8 の自動修復が働かなくなるためである。

    **配置不能の判定は経過時間のみで行う。** Pod の `status.conditions`（`PodScheduled=False` / reason `Unschedulable`）は参照しない。Pod の状態を使うのは、イメージ pull に失敗しているジョブを除外するとき（その情報はステップ 11 から受け取る）、実行を開始したジョブを除外するとき、コンテナの起動に失敗し続けるジョブを見分けるときだけである。経過時間のみで判定する理由は次のとおり。

    - Kueue が admit していない（Pod がまだ存在しない）滞留も同じ経路で救済できる。最終防衛線としては原因を問わず拾えるほうが堅い
    - 差し戻しはジョブを失わない無害な操作であり、判定精度への要求が低い。閾値を十分に長く取ることで、時間のかかるイメージ pull や PVC の attach 待ちのような正常な起動遅延を巻き込まないようにする

    **実行を開始したジョブの除外:** Watcher が K8s Job の一覧を取得した後にジョブが始まると、DB の status は `DISPATCHED` のままである。これを差し戻すと、実行中または終了直後のジョブを削除して最初から実行し直し、使用量も 2 回加算してしまう。そこで、削除の前に Pod を確認し、ステップ 2 の「実行の判定」に該当するジョブは当該サイクルでは差し戻さない。次サイクル以降に、`RUNNING` または終了として DB に反映される。

    一部のタスクだけが終わり、残りの Pod が配置されない sweep も差し戻さない。このような sweep はステップ 4 で `RUNNING` になり、制限時間（ステップ 9）まで残りの配置を待つ（§4.3）。

    想定される制約: 停止したノードに実行済みの Pod が残っているジョブは、Pod が削除されるまで `DISPATCHED` にとどまる場合がある。`cjob cancel` でキャンセルできる。

    **コンテナの起動に失敗し続けるジョブ:** イメージに `/bin/bash` がない場合などは、どのタスクもコンテナの起動に失敗する。タスク数の多い sweep では、全タスクが失敗し終える前に閾値に達することがある。差し戻しても解消せず、失敗済みのタスクも含めて最初からやり直すだけなので、次の条件をすべて満たすジョブは、差し戻さずに `FAILED` にする。

    - 起動に失敗した Pod（ステップ 2 の「未起動と確認できた Pod」の表の 2 行目）が 1 つ以上ある。ステップ 2 の「起動失敗の理由の記録」と同じく、削除処理中の Pod は数えない
    - ノードに受け入れを拒否された Pod（同じ表の 1 行目）がない。拒否は再試行で解消しうるため、1 つでもあれば差し戻す

    実行された可能性のある Pod があるジョブは、上記の「実行を開始したジョブの除外」により、この判定の前に対象から外れている。したがって、2 つの条件を満たすジョブでは、終了した Pod がすべて起動に失敗している。まだ配置を待っている Pod があっても `FAILED` にする。

    起動の失敗は、ノードの一時的な不調でも起こりうる。それでも `FAILED` にするのは、通常ジョブも 1 回の起動失敗で `FAILED` になるためである。閾値に達する前に判定しないのは、全タスクが失敗し終えれば、ステップ 4 で `FAILED` になるためである。

    `FAILED` にするときの処理は次のとおりである。K8s Job の削除と DB の更新の順序は、差し戻しと同じである。

    - `status` を `FAILED`、`finished_at` を現在時刻に設定し、`job_events` に `FAILED` を追加し、`cjob_jobs_completed_total{status="failed"}` をインクリメントする
    - `last_error` に、起動に失敗した理由を設定する（ステップ 2 の「起動失敗の理由の記録」を参照）
    - `unschedulable_count` と `retry_after` は変更しない

    **Pod の取得に失敗したサイクルでの見送り:** ステップ 11 で Pod を取得できなかったジョブは、イメージ pull に失敗しているのか、配置できていないのかが分からない。一時的な API エラーで前者を差し戻さないよう、`dispatched_at` からの経過時間が `WATCHER_DISPATCH_TIMEOUT_SEC + WATCHER_IMAGE_PULL_TIMEOUT_SEC`（デフォルト 40 分）に達するまで差し戻しを見送る。`WATCHER_DISPATCH_TIMEOUT_SEC` 以内に配置されたジョブは、遅くともこの時刻までにステップ 11 の閾値に達する。上限を設けるのは、取得の失敗が続く場合（RBAC の設定ミスによる 403 など）にも本ステップが機能するようにするためである。`status.active` が 0 のジョブは Pod がないと分かるため、見送りの対象にならない。

    **処理順序:** ステップ 9 と同様に K8s Job を `propagation_policy="Background"` で削除し、**削除成功（404 を含む）を確認してから** DB を更新する。削除に失敗したジョブは `DISPATCHED` のまま次サイクルで再試行する。逆順にすると、削除失敗で生き残った K8s Job が後から `RUNNING` / `SUCCEEDED` に遷移し、`QUEUED` に戻したはずのジョブが二重に実行される。

    **差し戻し時の DB 更新の内容:**

    - `status` を `QUEUED` に戻す
    - `unschedulable_count` を 1 増やす（[database.md](database.md) §1 参照）
    - `retry_after` を `NOW() + min(WATCHER_DISPATCH_TIMEOUT_SEC × 2^(unschedulable_count - 1), WATCHER_DISPATCH_BACKOFF_MAX_SEC)` に設定する（指数バックオフ）
    - `job_events` に `UNSCHEDULABLE` を追加する（`payload_json` に待機秒数と差し戻し回数を記録する、[database.md](database.md) §3.1 参照）
    - `cjob_jobs_unschedulable_requeued_total` をインクリメントする

    `retry_count` は増やさない。滞留はジョブ自身の失敗ではなくクラスタ側の空き不足に起因するため、`DISPATCH_MAX_RETRIES` の retry budget を消費すべきではない（ResourceQuota race の `DEFERRED` と同じ思想、[dispatcher.md](dispatcher.md) §2.5 参照）。`k8s_job_name` / `dispatched_at` はそのまま残す（再 dispatch 時に Dispatcher が上書きする）。

    **使用量:** 差し戻しと `FAILED` のどちらでも、使用量（`namespace_daily_usage`）は加算しない。実行されたと判定したジョブは対象にならないためである。

    **無限ループの抑制:** 差し戻したジョブは次サイクルで Dispatcher の候補取得クエリの対象になるが、`retry_after` によりバックオフ期間中は候補から除外される（[dispatcher.md](dispatcher.md) §1.2）。per-node bin-packing プレチェックが「空いている」と誤判定し続ける構造的なケース（cjob 以外の Pod による占有、PVC の node affinity、max-pods 等）では dispatch → タイムアウト → 差し戻し のループになるが、バックオフが指数的に伸びるためサイクルとリソースの浪費は減衰し、事実上「クラスタが空くまで待つ」挙動になる。ジョブは `QUEUED` として生き続けるため、放置されて失われることはない。

    **新しい状態を追加しない理由:** 専用状態（例 `BLOCKED`）や `HELD` への遷移も選択肢だが、どちらも「ジョブを止める」方向であり、原因がクラスタ側にあることと釣り合わない。`QUEUED` + `retry_after` であれば Dispatcher / CLI / cjobctl / Grafana への波及がなく、状態を列挙する全レイヤの追従も不要である。運用の結果「バックオフで待ち続けるジョブが実際に溜まり、専用の可視化が必要」と判明した時点で改めて検討する。

    **実行位置:** ステップ 9 の後、ステップ 8 の消失チェックより前に実行する。ステップ 8 より前にすることで、本ステップで `QUEUED` に戻したジョブがステップ 8 の `DISPATCHED` 突合に拾われない。

    **想定される制約:**

    - 検知の粒度はスキャンサイクル間隔（`DISPATCH_BUDGET_CHECK_INTERVAL_SEC`、デフォルト 10 秒）になる。30 分の閾値に対して無視できる誤差である
    - イメージ pull（失敗ではなく、時間がかかっている場合）や PVC の attach に閾値を超える時間がかかるジョブは差し戻される。差し戻しによってジョブが失われることはなく、ノード上のイメージレイヤキャッシュも残るため再 dispatch は速い。ただしバックオフ分の待機は発生する
    - `WATCHER_DISPATCH_TIMEOUT_SEC` は隙間充填の滞留閾値（`GAP_FILLING_STALL_THRESHOLD_SEC`、デフォルト 300 秒）より十分に長く設定する必要がある。隙間充填が本来の救済（時間方向の隙間充填による大型ジョブの起動）を試みる時間を確保してから、最終防衛線として発動させるためである
    - 閾値に達する直前に始まった sweep で、最初のタスクがノードの一時的な不調で起動に失敗し、他のタスクが始まる前に閾値に達すると、正常な sweep でも `FAILED` になる。タスクが 1 つでも始まれば `RUNNING` になるため、該当する時間はごく短い。失敗したタスク数の下限を設けても、不調なノードでは失敗が続いて見分けられないため、許容する

11. イメージを取得できないジョブを `FAILED` に遷移させる（イメージ pull 失敗の検知）

    存在しないタグや不正なイメージ名を指定したジョブは、Pod がコンテナを起動できないまま `Pending` に留まる。K8s Job には Complete / Failed condition が付かないため、ステップ 2 の判定では検知できない。滞留ガード（ステップ 10）に任せると、待っても解消しないジョブが差し戻しと再 dispatch を繰り返す。本ステップは Pod の状態を検査し、これらのジョブを滞留ガードより前に `FAILED` で確定させる。

    **対象:** `status = 'DISPATCHED'` かつ、K8s Job の `status.active > 0` かつ `status.ready == 0`（未設定を含む）のジョブ。Kueue の admit 待ちのジョブは `active` が 0 であり Pod がないため、対象にしない。`RUNNING` のジョブも対象にせず、制限時間の強制（ステップ 9）に任せる。1 つでも Pod が動いていればイメージ名は正しく、一部のノードでの pull 失敗を理由に sweep 全体を止めるべきではないためである。実行されたタスクが終了している sweep も、ステップ 4 で `RUNNING` になるため対象にならない。

    K8s Job 一覧を取得してから Pod を取得するまでの間に Pod が動き始めると、一覧の `status.ready` は 0 のままである。このため、取得した Pod に `Ready` condition が True のもの（削除処理中の Pod を除く）があるジョブは対象から外し、当該サイクルでは滞留ガードの対象からも除外する。次サイクルの状態同期で `RUNNING` になる。

    **判定:** 対象ジョブの Pod を取得し（§5.4）、`status.containerStatuses[].state.waiting.reason` を検査する。

    | reason | 判定 |
    |---|---|
    | `InvalidImageName` | 検知した時点で `FAILED`。イメージ名の形式が不正であり、待っても解消しない |
    | `ErrImagePull` / `ImagePullBackOff` / `RegistryUnavailable` / `SignatureValidationFailed` | Pod がノードに配置されてから `WATCHER_IMAGE_PULL_TIMEOUT_SEC`（デフォルト 600 秒）以上経過している場合に `FAILED`。レジストリの一時障害でも発生するため、即座に `FAILED` にすると、待てば動くジョブまで失敗させる |

    `RegistryUnavailable` と `SignatureValidationFailed` は、コンテナランタイムが返すエラーの種類に応じて、kubelet が `ErrImagePull` の代わりに設定する reason である。次の試行を待つ間は、どの場合も `ImagePullBackOff` になる。

    - 経過時間の起点は、Pod の `PodScheduled` condition（`status: True`）の `lastTransitionTime` とする。waiting reason には発生時刻がないが、この時刻は Pod から直接読めるため、検知時刻を保存する DB の列が要らない
    - sweep のように Pod が複数あるジョブは、いずれか 1 つの Pod が条件を満たした時点で、ジョブ全体を `FAILED` にする。同じ sweep の Pod はすべて同じイメージを使うため、イメージ名の間違いであれば全 Pod が失敗する
    - 削除処理中の Pod（`metadata.deletionTimestamp` が設定済み）は検査しない。ノード障害などで削除が完了しない Pod には、失敗した時点の状態が残り続ける。これを検査すると、sweep の別のタスクが正常に pull を続けていても、ジョブ全体を誤って `FAILED` にするおそれがある
    - 検査するのは、現在の K8s Job の Pod だけである（§5.4）。同じ名前の以前の K8s Job の Pod が削除処理中のまま残っていても、新しいジョブの判定には影響しない

    **処理順序:** ステップ 9 と同様に K8s Job を `propagation_policy="Background"` で削除し、**削除成功（404 を含む）を確認してから** DB を更新する。削除に失敗したジョブは `DISPATCHED` のまま次サイクルで再試行する。

    **DB 更新の内容:**

    - `status` を `FAILED`、`finished_at` を現在時刻に設定する
    - `last_error` にイメージ名と reason を設定する（例: `"image pull failed: ErrImagePull (image: your-registry/cjob-cuda:9.9.9)"`）
    - `job_events` に `FAILED` を追加する
    - `cjob_jobs_completed_total{status="failed"}` をインクリメントする

    **使用量:** ジョブが実行されていなければ、使用量（`namespace_daily_usage`）は加算しない。ただし、ステップ 2 の「実行の判定」に該当する sweep には加算する。タスクの開始や終了が K8s Job に反映される前に本ステップが処理すると、実行済みのタスクがあっても status は `DISPATCHED` のままだからである。

    **滞留ガードとの関係:** 本ステップは `PodScheduled` の時刻、滞留ガードは `dispatched_at` を起点とする。このため Kueue の admit 待ちとノードの空き待ちが長いと、本ステップの閾値に達する前に滞留ガードが発動し、再 dispatch のたびに経過時間が最初から数え直しになる。これを防ぐため、次のジョブを滞留ガードの対象から除外する。

    - イメージ pull に失敗しているが、閾値に達していないジョブ。pull が成功して `RUNNING` になるか、閾値に達して `FAILED` になるため、`DISPATCHED` のまま残り続けることはない。`PodScheduled` の時刻を取得できない Pod は閾値の判定ができないため、除外の根拠にしない
    - `FAILED` の条件を満たしたが、K8s Job の削除に失敗したジョブ。除外しないと、滞留ガードが同じサイクルで `QUEUED` に差し戻しうる

    Pod がまだ存在しないジョブと、Pod が未配置のジョブは、滞留ガードの対象のままとする。この除外により、`WATCHER_IMAGE_PULL_TIMEOUT_SEC` を `WATCHER_DISPATCH_TIMEOUT_SEC` より短くする必要はない。

    Pod の取得に失敗した namespace のジョブは、本ステップでは何もせず、滞留ガードが差し戻しを見送る（ステップ 10）。

    **無効化:** `WATCHER_IMAGE_PULL_TIMEOUT_SEC` を 0 以下にすると、`InvalidImageName` 以外の reason の検知を無効にする。このとき、滞留ガードからの除外と差し戻しの見送りも行わない（除外したままにすると `DISPATCHED` に残り続けるため）。`InvalidImageName` は設定によらず、検知した時点で `FAILED` にする。

    **実行位置:** ステップ 9 の後、ステップ 10 より前に実行する。ステップ 4 より後にすることで、当該サイクルで `RUNNING` や終了状態に遷移したジョブを対象にしない。

    **想定される制約:**

    - 測るのは「配置されてからの時間」であり、「pull の失敗が続いた時間」ではない。PVC の attach に閾値以上の時間がかかった後や、大きなイメージの pull が閾値以上続いた後で pull に失敗すると、一時的な失敗であっても 1 回の検知で `FAILED` になる
    - sweep の最初のタスクの終了が K8s Job に反映される前に、別の Pod の pull 失敗が閾値に達すると、イメージ名が正しくても sweep 全体が `FAILED` になる。該当する時間はごく短いため許容する
    - K8s Job の削除後、DB の commit 前に Watcher がクラッシュするか commit に失敗すると、次サイクルのステップ 8 がジョブを `FAILED` にする。このとき `last_error` にはイメージ名と reason が残らず、タスクが実行済みの sweep の使用量も加算されない。発生はまれであるため許容する（ステップ 9 と同じ）

**滞留ガードと隙間充填の関係:**

本ステップが滞留ジョブを `QUEUED` に差し戻すと、Dispatcher の滞留ジョブ検知（`status = 'DISPATCHED'` かつ `dispatched_at` が閾値より古い）から当該ジョブが外れる。そのままでは、バックオフ待機中は隙間充填が発動せず、同一 `(namespace, flavor)` の小さいジョブが大型ジョブを追い越し続ける（starvation 対策の退行）。これを防ぐため、Dispatcher の滞留ジョブ検知は本ステップで差し戻されバックオフ待機中のジョブ（`status = 'QUEUED'` かつ `unschedulable_count > 0` かつ `retry_after > NOW()`）も滞留ジョブとして扱う（[dispatcher.md](dispatcher.md) §2.4.2 参照）

**Grace period とスキャンサイクル間隔の関係:**

`WATCHER_DISPATCH_GRACE_SEC` は Watcher のスキャンサイクル間隔（`DISPATCH_BUDGET_CHECK_INTERVAL_SEC`）の 2 倍以上に設定する必要がある。これにより、Dispatcher がサイクル中に K8s Job を作成した場合でも、次サイクルの先頭で取得する K8s Job 一覧に必ず含まれるようになる。現在の設定（grace 30 秒 vs サイクル間隔 10 秒）で 3 倍の余裕を確保している

**`ttlSecondsAfterFinished` と Watcher の停止時間の関係:**

Watcher の停止中に完了した K8s Job が、復帰後の最初の一覧取得より前に TTL で削除されると、ステップ 8 により正常完了したジョブが FAILED として記録される。これを避けるため、次の関係を維持する必要がある。

```
TTL > liveness 検知最大時間 + Pod 再起動時間 + 1 サイクルの処理時間

liveness 検知最大時間 = しきい値 + periodSeconds × failureThreshold
```

現在の設定での値は次のとおりである（probe のパラメータは [deployment.md](../deployment.md) §13.5 参照）。

| 項目 | 値 |
|---|---|
| TTL（`TTL_SECONDS_AFTER_FINISHED`） | 300 秒 |
| liveness 検知最大時間 | 120 + 10 × 3 = 150 秒 |
| Pod 再起動時間（停止猶予 30 秒を含む見込み） | 60〜120 秒 |
| 余裕（1 サイクルの処理時間を引く前） | 300 − 150 − 60〜120 = 30〜90 秒 |

1 サイクルの処理時間（サイクル間の待機を除く）を含めるのは、停止直前のサイクルで一覧を取得した後、タッチするまでの間に完了したジョブも、復帰後まで検知されないためである。

TTL、probe のパラメータ、または `DISPATCH_BUDGET_CHECK_INTERVAL_SEC` を変更する場合は、この関係を維持すること。

**残リスク:** Watcher が停止してから復帰するまでの時間が TTL を超えた場合、その間に完了したジョブは、正常完了していても FAILED として記録されうる。再起動に想定以上の時間がかかった場合（ノード障害、イメージ pull の遅延、crash loop 等）に起こりうる。TTL を延ばせば余裕は増えるが、完了済みの K8s Job が残る時間も延びるため、クラスタリソース削減の観点から 300 秒を維持し、このリスクを許容する

**ジョブの更新とキャンセルの競合:**

Watcher がジョブの行を読み込んでから更新するまでの間に、Submit API や `cjobctl` がジョブを `CANCELLED` や `DELETING` にしたり、行を削除したりする場合がある。Watcher がこれを上書きすると、キャンセルしたジョブが動き続けたり、再実行されたりする。これを防ぐため、ステップ 4〜6・8〜11 と sweep の進捗（§4.1）の更新は、すべて次の規則に従う。

- **条件付き更新**: `UPDATE jobs ... WHERE namespace = ... AND job_id = ... AND status = <読み込んだ status>` とし、読み込んだ後に状態が変わったジョブを更新しない
- **付随する記録**: 使用量（`namespace_daily_usage`）と `job_events` は、更新が成立した場合だけ、同じトランザクションで記録する。Prometheus カウンターは commit の後にインクリメントする
- **1 ジョブごとの commit**: 更新のたびに commit する。PostgreSQL の `UPDATE` は、条件付きであっても commit まで行ロックを保持するためである。サイクルの最後にまとめて commit すると、残りの K8s API 呼び出しが終わるまで、更新したジョブへの `cjob cancel` が待たされる。複数の行をロックしたままにすると、一括キャンセルとのデッドロックも起こりうる。更新件数が 0 の場合も、ロックが残ることがあるため commit する
- **ロック中に K8s API を呼ばない**: Pod の取得と K8s Job の削除は `UPDATE` の前に済ませる

更新件数が 0 の場合は遷移を中止し、そのジョブを当該サイクルの以降のステップでも扱わない。中止した後の状態は次のとおりであり、追加の処理は要らない。

| 中止したステップ | その後の処理 |
|---|---|
| ステップ 4 | 次サイクルのステップ 5・6 が K8s Job を削除する。行が削除されていれば、ステップ 7 が orphan Job として削除する |
| ステップ 5・6 | K8s Job を削除せずに残す。次サイクルのステップ 5・6 が判定し直して削除する。行が削除されていれば、ステップ 7 が orphan Job として削除する |
| ステップ 8 | K8s Job はすでに存在しない |
| ステップ 9・10・11 | K8s Job は削除済みである。対象の `RUNNING` / `DISPATCHED` を Watcher 以外が変更するのは、キャンセルと `cjobctl system stop` だけであり、どちらも K8s Job を削除する操作なので、状態は変わらない。ただし、ステップ 10・11 で実行済みと判定したジョブの使用量は加算されない。K8s Job の削除から更新までの短い間に限られるため許容する |

ステップ 4 は `DISPATCHING` のジョブも対象にするため、Dispatcher が `DISPATCHED` に更新した場合にも中止する。このときは次サイクルのステップ 4 が改めて同期する。

**Terminal 状態復帰ガード:**

ステップ 4 の DB 状態更新では、DB の status がすでに `SUCCEEDED` または `FAILED` のジョブに対して `RUNNING` への上書きを行わない。通常のフローで terminal 状態から RUNNING に戻ることはないが、ステップ 8 の race 等で不整合が発生した場合に `finished_at` と `status` が矛盾する状態を防ぐための defense-in-depth である。ブロックした場合は warning ログを出力する

## 4. sweep ジョブの監視

### 4.1 インデックス追跡

ポーリングサイクルごとに K8s API から `status.completedIndexes` / `status.failedIndexes` / `status.succeeded` / `status.failed` を取得し、DB の対応カラムを更新する。

```sql
UPDATE jobs
SET completed_indexes = :completed_indexes,
    failed_indexes = :failed_indexes,
    succeeded_count = :succeeded_count,
    failed_count = :failed_count
WHERE namespace = :namespace
  AND job_id = :job_id
  AND status = :status;   -- 読み込んだ時点の status（§3「ジョブの更新とキャンセルの競合」）
```

同じサイクルで状態も遷移する場合は、1 つの `UPDATE` にまとめる。

### 4.2 状態遷移の判定

K8s Job の `status.conditions` に従う（通常ジョブと同じロジック）。`Complete` または `Failed` の condition が出現した時点で最終ステータスを決定する。

- K8s が `Complete` を返した場合: `failed_count > 0` なら **FAILED**、`failed_count == 0` なら **SUCCEEDED**
- K8s が `Failed` を返した場合: **FAILED**。一部のタスクが失敗した sweep では、K8s は全タスクの終了後に `Failed`（reason は `FailedIndexes`）を返す

制限時間の超過は K8s の `activeDeadlineSeconds` ではなく Watcher が強制する（§3 ステップ 9）。sweep ジョブも通常ジョブと同じ扱いで、`started_at`（最初のタスクの実行を観測した時刻、§4.3）を起点に Job 全体へ 1 つの制限時間が適用される。最初のタスクが始まってから全タスクが終わるまでの経過時間に対する上限であり、残りのタスクがノードの空きを待つ時間も含む。

これにより、部分的に失敗したタスクがある sweep は常に FAILED として扱われる。

### 4.3 RUNNING への遷移

次のどちらかを観測した時点で DB を RUNNING に更新する。通常ジョブと同様に `started_at` と `node_name` を記録し、使用量を加算する。

- **実行中の Pod がある**: K8s Job の `status.active >= 1` かつ `status.ready >= 1`（§3 と同じ判定）
- **実行されたタスクが終了している**: K8s Job の `status.succeeded` または `status.failed` が 1 以上で、§3 ステップ 2 の「実行の判定」に該当する

2 つ目の条件は、ごく短いタスクが続く sweep のためにある。タスクが次のスキャンまでに終わると、何度スキャンしても `status.ready` が 1 以上の時点を観測できない場合がある。`DISPATCHED` のままにすると、制限時間が適用されず、滞留ガード（§3 ステップ 10）が進行中の sweep を差し戻して、完了済みのタスクも最初から実行し直してしまう。

`status.failed` が 1 以上であるだけでは遷移させない。ノードに拒否された Pod など、コンテナが起動しなかった失敗も数えられるためである。何も実行されていないうちに制限時間の計測と使用量の加算を始めないよう、「実行の判定」で除く。Pod の取得に失敗した場合など、未起動と確認できない場合は、実行されたものとして遷移させる。

**残りの Pod が配置されない場合:** sweep の並列数分の枠は、Kueue の Topology Aware Scheduling が終了まで確保する（[kueue.md](kueue.md) §1.4）。他のジョブに枠を取られることはないが、割り当てられたノードが停止または cordon された場合と、cjob 以外の Pod が枠を使った場合は、残りの Pod が配置を待つ。このような sweep も、一部のタスクが終わっていれば `RUNNING` になる。滞留ガードの対象から外れるため、配置されなければ制限時間まで待って `FAILED`（`time limit exceeded`）になり、その間は ClusterQueue の quota と namespace の ResourceQuota を占有する。差し戻さないのは、制限時間を「最初のタスクの開始から全タスクの終了まで」の上限として扱うためである（§4.2）。差し戻すと、完了済みのタスクを再実行し、計測もやり直すことになる。

**想定される制約:**

- コンテナの起動前に Pod が削除された場合（ノードの drain など）も、`status.failed` に数えられる。未起動とは確認できないため、何も実行されていなくても `RUNNING` になる。イメージ名も誤っていると、イメージ pull 失敗の検知（§3 ステップ 11）の対象から外れ、制限時間まで待つことになる。起動前の削除と重なる場合に限られるため許容する
- 未起動の失敗だけがある sweep で Pod の取得に失敗すると、一時的な失敗であっても `RUNNING` になり、次のサイクルで取得できても戻らない。実行済みの sweep が加算を免れないことを優先し、許容する
- `RUNNING` の sweep は、残りの Pod が配置されていなくても、隙間充填の滞留ジョブとして扱われない（[dispatcher.md](dispatcher.md) §2.4.7 参照）

### 4.3.1 node_name の記録

`node_name` はジョブの実行期間を通じて使用された全ノード名の累積リストである。DB 上ではカンマ区切りの TEXT（例: `"node-1,node-2"`）として格納される。通常ジョブでは Pod が1つなので結果的に単一ノード名となり、sweep ジョブとの分岐は不要である。

**記録のトリガー条件:**

1. **RUNNING 遷移時**: `CoreV1Api().list_namespaced_pod()` で Job の全 Pod を取得し、各 Pod の `spec.nodeName` を `node_name` にマージする
2. **sweep の `succeeded_count` / `failed_count` 変化時**: Pod リストを取得し、新しいノード名があれば `node_name` に追加する。毎サイクルではなくカウンタ変化時のみ API を呼ぶことで K8s API（etcd）への追加負荷を最小限に抑える
3. **`node_name` が未記録の場合**: 当該サイクルの状態遷移を反映した status が `RUNNING` / `SUCCEEDED` / `FAILED` で、`node_name` が NULL のジョブは、K8s Job が存在する間、記録できるまで毎サイクル取得を試みる。RUNNING を経由せず直接 SUCCEEDED/FAILED に遷移したジョブと、以前のサイクルで Pod の取得に失敗したジョブが該当する（完了したジョブの Pod は `ttlSecondsAfterFinished` の間は残存している）

累積記録（append-only）方式を採用し、一度記録したノード名は削除しない。Pod が reconcile 間隔より短い時間で起動・完了・削除された場合、そのノード名を取りこぼす可能性がある。

**Pod の取得に失敗した場合:** `node_name` を記録しないまま、状態と sweep の進捗を更新する。取得の成功を待って更新を遅らせると、失敗が続く場合（RBAC の設定ミスによる 403 など）に状態が更新されなくなり、`RUNNING` を対象とする制限時間の強制（§3 ステップ 9）も働かないためである。一方、`RUNNING` のジョブの `node_name` は Dispatcher の per-node 残量の算出に使われるため（[dispatcher.md](dispatcher.md) §2.6 参照）、NULL の期間を短く抑える必要がある。このため、条件 3 により次のサイクルから再取得する。API 呼び出しは §5.4 のキャッシュを共有するため、該当するジョブの数によらず、namespace ごとに 1 サイクル最大 1 回である。

**想定される制約:**

- 完了したジョブの再取得は、`ttlSecondsAfterFinished` により K8s Job が削除されるまでに限られる。それまでに取得できなければ `node_name` は NULL のままとなる
- 完了したジョブの Pod だけが先に削除されている場合は、記録できないまま、K8s Job が削除されるまで毎サイクル取得を繰り返す
- sweep で一部のノードを記録した後に取得が失敗した場合、`node_name` は NULL ではないため再取得しない。欠けたノード名は、次に `succeeded_count` / `failed_count` が変化したときに補完される。最後の変化で失敗した場合は欠けたままとなる

### 4.4 リソース使用量の加算

RUNNING 遷移時に `time_limit_seconds × リソース量 × parallelism` を加算する。同時に使用するリソースの最大量を反映し、DRF の公平性計算で sweep ジョブが適切に重く評価される。RUNNING を観測しなかった場合の加算の条件は [database.md](database.md) §5.2 を参照。計算は同じである。一部のタスクだけが未起動の場合は、減額せず全量を加算する。

### 4.5 CANCELLED 時の処理

通常ジョブと同じ流れで処理する。部分的に完了したタスクの `completed_indexes` / `failed_indexes` は、直前のポーリングサイクルで更新済みの値が DB に残る。使用量の扱いも通常ジョブと同じである（§3 ステップ 5 参照）。

## 5. メモリ使用量の制御

Watcher の reconcile サイクルと node_sync サイクルは K8s API のレスポンスと DB クエリ結果をメモリ上に保持する。ジョブ数・Pod 数に比例してメモリ消費が増大するため、規模が大きくなると OOMKilled を起こしやすい。以下の方針でピークメモリを抑制する。

### 5.1 K8s Job 取得のページネーションと軽量表現

`BatchV1Api.list_job_for_all_namespaces()` は `limit` / `continue` パラメータによるページネーションに対応している。Watcher は `WATCHER_K8S_LIST_PAGE_SIZE`（デフォルト 500）でページ取得し、各ページから reconcile に必要な最小限のフィールドだけを軽量 dataclass（`LightK8sJob`）に抽出して保持する。生の `V1Job` オブジェクトは抽出直後に参照を解放し、ページ単位でガベージコレクションされるようにする。

`LightK8sJob` が保持するフィールド:
- `namespace`, `job_id`（`cjob.io/namespace` / `cjob.io/job-id` ラベルから抽出）
- `name`（`metadata.name`）、`uid`（`metadata.uid`。Pod との対応付けに使う、§5.4 参照）
- `conditions`（`status.conditions` を `(type, status, reason)` の tuple に変換）
- `active`, `ready`, `succeeded`, `failed`, `completed_indexes`, `failed_indexes`

上記以外の `V1Job` 情報（Pod template、ラベル全体、annotations 等）は reconcile で参照しないため、軽量表現への変換時点で破棄する。これにより保持オブジェクトあたりのメモリは 1/10 程度に削減できる。

reconcile サイクル中、軽量表現の全 Job リストと `k8s_map` はサイクル完了まで保持されるため、ページネーションだけではピーク削減の効果が限定的である。軽量化との組み合わせで、API レスポンスのパース時のピークも reconcile サイクル中の常駐量も抑制できる。

**ページネーションとサイクル全体の失敗扱い:** ページの途中で `ApiException` が発生した場合（`continue` トークンの期限切れや API Server 一時エラーを含む）、reconcile サイクル全体をスキップする（§3 ステップ 1 と同じ扱い）。部分的な Job リストで処理を続行するとステップ 8 が正常なジョブを FAILED に誤遷移させる危険があるため、ページ単位の失敗は許容しない。

### 5.2 DaemonSet Pod 取得のページネーションとページ単位集計

`CoreV1Api.list_pod_for_all_namespaces()`（ノードリソース同期 §1.1 で使用）もページネーションに対応する。Watcher は同じ `WATCHER_K8S_LIST_PAGE_SIZE` でページ取得し、各ページから DaemonSet Pod の CPU / memory request をノード単位で集計する。集計結果のみを残し、生の Pod オブジェクトはページごとに破棄する。

K8s API には ownerReference による直接フィルタがないため API レベルで DaemonSet Pod のみを取得することはできないが、ページ単位で集計・破棄するピークメモリは全 Pod 一覧を保持する場合と比べて大幅に削減される。

ページの途中で API 呼び出しが失敗した場合は、node_sync サイクル全体をスキップし DB の既存データを維持する（§1.1 の既存のエラーハンドリング方針と一致）。

### 5.3 DB クエリの軽量化

reconcile サイクルの DB 読み込みは以下の方針でメモリ常駐量を抑える。

- **K8s Job に対応する DB Job の取得**: `k8s_map` のキー `(namespace, job_id)` の集合に限定して取得する（`tuple_(Job.namespace, Job.job_id).in_(...)`）。namespace 単位で全 Job を取得する従来方式と比べ、HELD / QUEUED / CANCELLED など reconcile で使わない Job のロードを回避できる
- **DELETING ジョブの取得**: DELETING Phase 2 の namespace 単位のクリーンアップ判定で必要なため、namespace 指定の全件取得を維持する（DELETING ジョブ数は通常少ないためメモリ影響は小さい）
- **ステップ 8 の DISPATCHED / RUNNING 突合**: `(namespace, job_id, status)` だけを SELECT する。`k8s_map` に存在しない Job は、この値だけで条件付き更新を行えるため、行全体は読み込まない
- **ステップ 10 の DISPATCHED 滞留判定**: 対象は「K8s Job を観測できた DISPATCHED ジョブ」に限られるため、上記で取得済みの `(namespace, job_id) -> Job` マップをそのまま走査する。専用の DB クエリは発行しない
- **ステップ 11 のイメージ pull 失敗の検知**: ステップ 10 と同じく、取得済みのマップを走査する
- **必要な列だけの取得**: ジョブは ORM オブジェクトではなく、reconcile で使う列だけの行として読み込む。`env_json` や `command` を保持せずに済み、1 ジョブごとの commit（§3）で読み込み済みの値が無効になって読み直されることもない

### 5.4 Pod 取得の namespace 単位バッチング

reconcile 中の `node_name` 記録、未起動の判定・起動失敗の理由の記録・実行の判定（§3 ステップ 2）、起動に失敗し続けるジョブの判定（§3 ステップ 10）、イメージ pull 失敗の検知（§3 ステップ 11）は、`CoreV1Api.list_namespaced_pod()` で取得した Pod の情報を使用する。Job 単位で `label_selector=job-name=...` を指定して呼び出すと Job 数 × API 呼び出しの N+1 になるため、namespace 単位のキャッシュに統合する。

- reconcile サイクル内で初めてその namespace の Pod が必要になった時点で `list_namespaced_pod(namespace, label_selector="job-name")` を 1 回だけ呼び出し、K8s Job の UID から、ノード名のリスト、イメージ pull 失敗の情報（reason・イメージ名・`PodScheduled` の時刻）のリスト、`Ready` の Pod の有無、未起動と確認できた Pod の数、ノードに受け入れを拒否された Pod の有無、コンテナの起動に失敗した理由（削除処理中の Pod を除く 1 件だけ）、実行された可能性のある Pod の有無をまとめた情報へのマップを構築する。生の Pod オブジェクトは構築後に破棄する
- Pod と K8s Job は、名前ではなく UID で対応付ける。Pod の `metadata.ownerReferences` のうち `controller: true` のものの `uid` を、K8s Job の `metadata.uid` と照合する。K8s Job 名は、滞留ガードによる再 dispatch や、`cjob reset` でジョブ番号が 1 に戻った後の投入で再利用される。以前の K8s Job の Pod は終了猶予の間残るため、名前で対応付けると、以前の Pod のノード名や状態を新しいジョブのものとして扱ってしまう
- 同じ namespace の以降の Job はキャッシュから解決する
- サイクル終了時にキャッシュは破棄される

これにより API 呼び出し回数は namespace 数に比例するだけとなり、同時に保持する `V1PodList` の個数も最大 1 個となる。Pod 取得の失敗（API エラーと接続エラー）では reconcile を継続する。失敗したこともキャッシュし、同じサイクルでは再取得しない。接続のタイムアウトは 3 秒とする。応答のタイムアウトは、Pod の多い namespace で一覧の取得に時間がかかっても失敗にしないため、設定しない。

接続エラーが起きた場合は、そのサイクルではまだ取得していない namespace の Pod も取得せず、取得に失敗したものとして扱う。クライアントは最大 3 回再試行するため、API サーバーに接続できないときは 1 回の取得に約 12 秒かかる。namespace ごとに繰り返すと、liveness probe のしきい値を超えうるためである。API エラー（403 など）はすぐに返り、特定の namespace に固有の場合もあるため、他の namespace の取得を続ける。この扱いにより、特定の namespace の取得が毎回接続エラーになると、それより後の namespace では `node_name` の記録とイメージ pull 失敗の検知が進まない（K8s Job の削除の接続エラーと同じ制約、§3 ステップ 9 参照）。

取得に失敗した場合、`node_name` の記録では該当 Job のノード名を空として扱い、次サイクル以降に再取得する（§4.3.1 参照）。未起動の判定では確認できないものとして扱い、使用量を加算する。実行の判定では K8s Job の値だけで判定する。イメージ pull 失敗の検知では「Pod が存在しない」と区別し、滞留ガードの差し戻しを見送る（§3 ステップ 10 参照）。

### 5.5 設定

| 設定項目 | デフォルト | 用途 |
|---|---|---|
| `WATCHER_K8S_LIST_PAGE_SIZE` | 500 | `list_job_for_all_namespaces()` と `list_pod_for_all_namespaces()` のページサイズ。値を大きくするとページ数が減り API 往復コストが下がるが、1 ページのレスポンスサイズが増える |
| `WATCHER_DISPATCH_GRACE_SEC` | 30 | ステップ 8 で DISPATCHED ジョブを FAILED に遷移させるまでの猶予秒数。`dispatched_at` からこの時間が経過するまでは K8s Job 不在でも FAILED に遷移しない。Dispatcher と Watcher の reconcile サイクル間 race の保護用。`DISPATCH_BUDGET_CHECK_INTERVAL_SEC` の 2 倍以上を推奨 |
| `WATCHER_DISPATCH_TIMEOUT_SEC` | 1800 (30分) | ステップ 10 で DISPATCHED ジョブを QUEUED に差し戻すまでの滞留許容秒数。`dispatched_at` からこの時間が経過しても RUNNING に遷移しないジョブは配置不能とみなす。コンテナの起動に失敗し続けるジョブは、差し戻さずに FAILED に遷移させる。`GAP_FILLING_STALL_THRESHOLD_SEC`（デフォルト 300 秒）より十分に長く設定する |
| `WATCHER_DISPATCH_BACKOFF_MAX_SEC` | 7200 (2時間) | ステップ 10 の指数バックオフの上限秒数。差し戻し回数が増えても `retry_after` はこの値以上先には設定されない |
| `WATCHER_IMAGE_PULL_TIMEOUT_SEC` | 600 (10分) | ステップ 11 で、イメージ pull に失敗しているジョブを FAILED に遷移させるまでの秒数。Pod がノードに配置された時刻から数える。0 以下にすると、`InvalidImageName` 以外の検知を無効にする |

これらの設定は `cjob-config` ConfigMap の標準キーとして登録されており、`cjobctl config set <key> <value>` で更新できる（[cjobctl.md](cjobctl.md) §`cjobctl config set` 参照）。更新後は `cjobctl system restart watcher` で反映する。
