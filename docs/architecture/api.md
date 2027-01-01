# API 設計

CLI はこの API を呼ぶ薄いクライアントとして実装する。
`GET /v1/flavors`、`GET /v1/cli/*`、および `/v1` 以外のパス（`/healthz`、`/metrics`）を除く全エンドポイントで、ServiceAccount JWT による認証・認可を行う（詳細は [auth_policy.md](../auth_policy.md) 参照。認証不要のエンドポイントの一覧と根拠は同 §7.3）。

## 1. 共通エラーレスポンス仕様

複数のエンドポイントで共通して発生しうるエラーを以下に定義する。401 と 403 は、認証が必要なエンドポイントだけで発生する。

| HTTP ステータス | 発生条件 | レスポンスボディ例 |
|---|---|---|
| 401 | JWT が無効・期限切れ・存在しない | `{ "detail": "Unauthorized" }` |
| 403 | namespace に CJob ユーザー設定（`cjob.io/username` annotation）がない | `{ "detail": "Namespace is not configured as a CJob user namespace" }` |
| 404 | 存在しない job_id、または他ユーザーの job_id | `{ "detail": "Job not found" }` |
| 409 | リセット処理中（`DELETING` ジョブが存在する namespace への投入） | `{ "detail": "Cannot submit jobs while reset is in progress. Please wait and try again." }` |
| 429 | namespace 内の active ジョブ数が `MAX_QUEUED_JOBS_PER_NAMESPACE` に到達（POST /v1/jobs, POST /v1/sweep） | `{ "detail": "The maximum number of submittable jobs (<MAX_QUEUED_JOBS_PER_NAMESPACE>) has been reached" }` |
| 500 | namespace の読み取り失敗など内部エラー | `{ "detail": "Internal server error" }` |
| 503 | DB 書き込み失敗など内部サービス一時不可 | `{ "detail": "Service temporarily unavailable" }` |

**404 の方針**：他ユーザーのジョブへのアクセスも 404 を返す。ジョブの存在自体を隠すことで情報漏洩を防ぐ。

**401 の方針**：TokenReview が失敗した場合（JWT 無効・期限切れ）に返す。レスポンスボディは固定文字列とし、詳細なエラー原因は含めない。

**403 の方針**：JWT 認証は成功したが、namespace に `cjob.io/username` annotation が設定されておらず CJob ユーザーとして認識できない場合に返す。

**レート制限の方針**：Submit API は認証が必要な各リクエストで K8s TokenReview API を呼ぶため、大量リクエストは K8s API サーバへの負荷につながりうる。ただし Submit API 自身の CPU/memory limit（500m / 512Mi）が事実上のスループット上限として機能するため、現在の規模（10 名程度）においては明示的なレート制限は不要と判断する。ユーザー数が数十名以上に拡大する場合は `slowapi` 等による namespace ごとのレート制限を検討すること。

## 2. POST /v1/jobs

ジョブを1件投入する。

### request

```json
{
  "command": "python main.py --alpha 0.1 --beta 16",
  "image": "your-registry/cjob-cuda:2.1.0",
  "fallback_image": "your-registry/cjob-jupyter:2.1.0",
  "cwd": "/home/jovyan/project-a/exp1",
  "env": {
    "OMP_NUM_THREADS": "4",
    "PYTHONPATH": "/home/jovyan/project-a"
  },
  "resources": {
    "cpu": "2",
    "memory": "4Gi",
    "gpu": 0,
    "flavor": "cpu"
  },
  "time_limit_seconds": 3600
}
```

`image` と `fallback_image` はいずれも省略可能で、Job Pod のイメージはこの 2 つと flavor 定義から §2.2 の順序で解決される。

| フィールド | 送信元 | 説明 |
|---|---|---|
| `image` | `cjob add --image` | ユーザーによる明示指定。最優先で採用される |
| `fallback_image` | 投入 Pod の `CJOB_IMAGE` → `JUPYTER_IMAGE` | 投入元 User Pod のイメージ。flavor 既定イメージより優先度が低い |

`resources` 内の各フィールドは省略可能。省略時のデフォルト値:

| フィールド | デフォルト | 説明 |
|---|---|---|
| `cpu` | `"1"` | CPU リソース |
| `memory` | `"1Gi"` | メモリリソース |
| `gpu` | `0` | GPU 数 |
| `flavor` | サーバ側デフォルト（ConfigMap: `DEFAULT_FLAVOR`、デフォルト `cpu`） | ResourceFlavor 名 |

### response (201 Created)

```json
{
  "job_id": 1,
  "status": "QUEUED"
}
```

### バリデーション

`resources.flavor` が `RESOURCE_FLAVORS` に存在しない場合は 400 を返す。

```json
{ "detail": "The specified flavor 'xxx' does not exist. Available flavors: cpu, gpu-a100" }
```

`resources.cpu` / `resources.memory` が数量として解釈できない場合（`nan` / `inf` を含む）、0 以下の場合、大きすぎて DB の `INTEGER` に収まらない場合は 400 を返す。`resources.gpu` が負の場合も 400 を返す（0 は GPU なしを表す）。対応する表記は [resources.md](resources.md) §3 を参照。この検証は、指定 flavor のノードが `node_resources` テーブルに存在しない場合にも行う。

```json
{ "detail": "Requested CPU (abc) has an invalid format (e.g., 2, 0.5, 500m)" }
```

```json
{ "detail": "Requested memory (4GB) has an invalid format (e.g., 4Gi, 500Mi)" }
```

```json
{ "detail": "Requested CPU (0) must be greater than 0" }
```

```json
{ "detail": "Requested memory (0Gi) must be greater than 0" }
```

```json
{ "detail": "Requested CPU (1G) is too large" }
```

```json
{ "detail": "Requested GPU (-1) must be 0 or greater" }
```

**下限を検証する理由**：使用量は要求値から計算するため（[database.md](database.md) §5.2 参照）、範囲外の値を受け付けると、リソースの制限と公平性の制御を回避できてしまう。

- CPU・メモリが `0`: コンテナに上限が設定されず、使用量も 0 と記録される
- GPU が負: GPU を要求しないジョブとして実行され、記録済みの使用量が減る

要求リソース（CPU / メモリ）が指定 flavor の有効上限を超える場合は 400 を返す。
有効上限は `min(最大ノード allocatable, nominalQuota)` で決定される。
単一ノードに収まらないジョブ、またはクォータを超えるジョブは Kueue が受理できず、DISPATCHED 状態のまま無期限に滞留することを防ぐ。
指定 flavor のノードが `node_resources` テーブルに存在しない場合（Watcher 未起動等）は、この上限のバリデーションをスキップする。
`flavor_quotas` テーブルにデータがない場合と、nominalQuota を数値に変換できない場合（[resources.md](resources.md) §3 参照）は、最大ノード allocatable のみでバリデーションする。sweep の上限（§2.1 参照）も同様に、allocatable 合計のみで判定する。

```json
{ "detail": "Requested CPU (200) exceeds the maximum node capacity (128000m) for flavor 'cpu'" }
```

```json
{ "detail": "Requested memory (2Ti) exceeds the maximum node capacity (515481Mi) for flavor 'cpu'" }
```

```json
{ "detail": "Requested CPU (128) exceeds the quota (64000m) for flavor 'gpu-a100'" }
```

```json
{ "detail": "Requested memory (2Ti) exceeds the quota (512000Mi) for flavor 'gpu-a100'" }
```

CPU・メモリ・GPU の要求がそれぞれ上限以内でも、すべてを同時に満たすノードがなければ 400 を返す。有効上限はリソースごとに最大のノードから求めるため、構成の異なるノードが混在する flavor では、CPU とメモリの上限が別々のノードの値になる場合がある。

```json
{ "detail": "Requested CPU (100), memory (800Gi), and GPU (0) do not fit together on any node for flavor 'cpu'" }
```

`resources.gpu > 0` の場合、指定 flavor の `gpu_resource_name` が未設定（GPU なし flavor）なら 400 を返す。GPU ノードが登録されていなければ 400 を返す。要求 GPU が flavor の有効上限（`min(最大ノード GPU, nominalQuota GPU)`）を超える場合も 400 を返す。

```json
{ "detail": "flavor 'cpu' does not support GPU" }
```

```json
{ "detail": "No GPU nodes registered for flavor 'gpu-a100'" }
```

```json
{ "detail": "Requested GPU (8) exceeds the maximum node capacity (4) for flavor 'gpu-a100'" }
```

```json
{ "detail": "Requested GPU (8) exceeds the quota (4) for flavor 'gpu-a100'" }
```

`time_limit_seconds` は省略可能。省略時はサーバ側デフォルト（ConfigMap: `DEFAULT_TIME_LIMIT_SECONDS`、デフォルト 86400 = 24時間）を使用する。
`MAX_TIME_LIMIT_SECONDS`（デフォルト 604800 = 7日）を超える値を指定した場合は 400 を返す。0 以下の値を指定した場合も 400 を返す。

```json
{ "detail": "time_limit_seconds must be 604800 seconds or less" }
```

```json
{ "detail": "time_limit_seconds must be 1 or greater" }
```

`command` が空文字の場合は 400 を返す。

```json
{ "detail": "command cannot be empty" }
```

`image` / flavor 既定イメージ / `fallback_image` のいずれからも Job Pod のイメージを解決できない場合は 400 を返す（§2.2 参照）。

```json
{ "detail": "Cannot resolve image. Specify it with --image, set a default image on flavor 'cpu', or set CJOB_IMAGE / JUPYTER_IMAGE" }
```

namespace のジョブ総数（QUEUED / DISPATCHING / DISPATCHED / HELD / CANCELLED の合計）が
`MAX_QUEUED_JOBS_PER_NAMESPACE`（デフォルト 500）に達している場合は 429 を返す。
RUNNING は `DISPATCH_BUDGET_PER_NAMESPACE`（flavor ごと）で上限が管理されており、無制限に蓄積しないためカウント対象外とする。DISPATCHING / DISPATCHED も同様に budget で制限されるが、ステータス遷移の過渡期に一時的に存在する状態であり滞留時間が短いため、現時点ではカウント対象に含める。
CANCELLED ジョブを含めることで、cancel → 再投入の無制限サイクルによる DB 肥大化を防ぐ。
上限に達した場合は `cjob delete` で CANCELLED ジョブを削除してから再投入すること。

```json
{ "detail": "The maximum number of submittable jobs (500) has been reached" }
```

namespace に `DELETING` 状態のジョブが1件でも存在する場合は 409 を返す（リセット処理中）。

```json
{ "detail": "Cannot submit jobs while reset is in progress. Please wait and try again." }
```

ジョブ数と `DELETING` の確認は、namespace のロックを取ってから行う（§14 参照）。

## 2.1 POST /v1/sweep

パラメータスイープジョブを 1 件投入する。K8s Indexed Job として実行され、各タスクは `$CJOB_INDEX`（0-origin）で識別される。

`parallelism` は省略可能で、デフォルトは 1。

CLI が受け付ける `_INDEX_` プレースホルダーは CLI クライアント側で `$CJOB_INDEX` に置換されてから本 API に送信される（[cli.md](cli.md) §3、[dispatcher.md](dispatcher.md) §3.3.1 参照）。したがって本 API のリクエストでは常に `$CJOB_INDEX` 形式の置換済みコマンドを受け取る。

### request

```json
{
  "command": "python main.py --trial $CJOB_INDEX",
  "image": "your-registry/cjob-cuda:2.1.0",
  "fallback_image": "your-registry/cjob-jupyter:2.1.0",
  "cwd": "/home/jovyan/project-a",
  "env": {
    "OMP_NUM_THREADS": "4"
  },
  "resources": {
    "cpu": "2",
    "memory": "4Gi",
    "gpu": 0,
    "flavor": "cpu"
  },
  "completions": 100,
  "parallelism": 10,
  "time_limit_seconds": 21600
}
```

### response (201 Created)

```json
{
  "job_id": 3,
  "status": "QUEUED"
}
```

### バリデーション

`POST /v1/jobs` と共通のバリデーション（リソースの形式と下限、単一ノードリソース超過、1 台のノードに収まること、GPU バリデーション、time_limit、image 解決、ジョブ数上限、DELETING チェック）に加え、以下の sweep 固有バリデーションを行う。

- `completions` が 1 未満 → 400
- `completions` が `MAX_SWEEP_COMPLETIONS`（デフォルト 1000）を超える → 400
- `parallelism` が 1 未満 → 400
- `parallelism` が `completions` を超える → 400
- `parallelism × Pod リソース` が指定 flavor の有効上限（`min(allocatable 合計, nominalQuota)`）を超える → 400
- `parallelism` が、指定 flavor のノードに配置できる Pod の数を超える → 400

配置できる Pod の数は、ノードごとに、有効 allocatable（[database.md](database.md) §6 参照）に収まる Pod の数を求めて合計する。例えば 128 コアのノード 2 台に 80 コアの Pod は 2 つしか置けないため、`parallelism` が 3 なら、合計（240 コア）が flavor の合計（256 コア）に収まっていても拒否する。受理すると、クラスタが空いても開始できない。

指定 flavor のノードが `node_resources` テーブルに存在しない場合は、合計と Pod の数の検証をスキップする。

```json
{ "detail": "completions must be between 1 and 1000" }
```

```json
{ "detail": "parallelism must be between 1 and completions" }
```

```json
{ "detail": "parallelism × requested CPU (320000m) exceeds the total CPU (256000m) for flavor 'cpu'" }
```

```json
{ "detail": "parallelism × requested memory (1228800Mi) exceeds the total memory (1024000Mi) for flavor 'cpu'" }
```

```json
{ "detail": "parallelism × requested GPU (8) exceeds the total GPU (4) for flavor 'gpu-a100'" }
```

```json
{ "detail": "parallelism (3) exceeds the number of tasks that fit on the nodes (2) for flavor 'cpu'" }
```

## 2.2 image の解決順序

`POST /v1/jobs` と `POST /v1/sweep` は、Job Pod で使用するイメージを次の優先順位で解決し、確定値を `jobs.image` に保存する。

```
--image  >  flavor の image  >  fallback_image
└ ユーザー明示 ┘  └ 管理者定義 ┘  └ 投入 Pod のイメージ ┘
```

| # | 解決元 | 内容 |
|---|---|---|
| 1 | リクエストの `image` | ユーザーが `cjob add --image` / `cjob sweep --image` で明示指定した値 |
| 2 | flavor 定義の `image` | 解決済み flavor（`resources.flavor` 省略時は `DEFAULT_FLAVOR`）の既定イメージ（[resources.md](resources.md) の `RESOURCE_FLAVORS`） |
| 3 | リクエストの `fallback_image` | 投入 Pod の `CJOB_IMAGE` → `JUPYTER_IMAGE` から CLI が取得した値 |

いずれの段階でも解決できない場合は 400 を返す。空文字は「未指定」として扱い、次の候補にフォールバックする。

解決を CLI ではなく Submit API で行うのは、次の理由による。

- flavor の解決（`DEFAULT_FLAVOR` の適用）を CLI と Submit API で二重実装せずに済む
- 確定値が `jobs.image` に保存されるため、`cjob status` に実際のイメージが表示され、リトライや再 dispatch でも値が揺れない
- `RESOURCE_FLAVORS` の変更が投入済みジョブに遡及しない

**後方互換**: 旧 CLI は `image` を必ず送るため、優先順位 1 で常に採用され従来どおりの動作となる。ただし旧 CLI では flavor 既定イメージが適用されないため、この機能を利用するには CLI の更新が必要である（[migration/v1.16.0.md](../migration/v1.16.0.md) 参照）。

Submit API は許可イメージのリストを持たない。使用可能なイメージの制限は Kyverno の `restrict-job-image` ポリシー（[deployment.md](../deployment.md) §14）に委ね、enforcement のレイヤを二重に持たない。このため許可されないイメージや存在しないタグを指定してもジョブは受理され、dispatch 後の admission 拒否、またはイメージ pull 失敗の検知（[watcher.md](watcher.md) §3 ステップ 11）によって FAILED になる。

## 3. GET /v1/jobs

ジョブ一覧を取得する。JWT の namespace に属するジョブのみ返す。

### クエリパラメータ

| パラメータ | 型 | 省略時の挙動 |
|---|---|---|
| `status` | 文字列（任意） | 全ステータスを返す |
| `flavor` | 文字列（任意） | 全 flavor を返す |
| `time_limit_ge` | 整数（任意、秒） | フィルタしない |
| `time_limit_lt` | 整数（任意、秒） | フィルタしない |
| `limit` | 整数（任意） | 全件返す（注: CLI はデフォルトで `limit=50` を送信する。API を直接利用する場合は適切な `limit` の指定を推奨） |
| `order` | 文字列（`"asc"` or `"desc"`） | `"asc"`（JOB_ID 昇順） |

`time_limit_ge` / `time_limit_lt` は `time_limit_seconds` の範囲フィルタ。`time_limit_ge` は「以上」、`time_limit_lt` は「未満」。両方指定した場合は AND 条件。

`limit` 指定時は常に最新（JOB_ID が大きい）N 件を選択し、`order` に応じてソートして返す。

```
GET /v1/jobs
GET /v1/jobs?status=RUNNING
GET /v1/jobs?status=FAILED&limit=10
GET /v1/jobs?limit=50&order=desc
GET /v1/jobs?flavor=gpu-a100
GET /v1/jobs?status=QUEUED&time_limit_ge=21600
GET /v1/jobs?time_limit_lt=43200
GET /v1/jobs?time_limit_ge=21600&time_limit_lt=43200
```

### response

```json
{
  "jobs": [
    {
      "job_id": 1,
      "status": "RUNNING",
      "flavor": "cpu",
      "command": "python main.py --alpha 0.1 --beta 16",
      "created_at": "2026-03-23T12:34:56Z",
      "finished_at": null,
      "time_limit_seconds": 86400,
      "completions": null,
      "parallelism": null,
      "succeeded_count": null,
      "failed_count": null
    }
  ],
  "total_count": 1,
  "log_base_dir": "/home/jovyan/.cjob/logs"
}
```

`total_count` はフィルタ条件に一致するジョブの総数（`limit` 適用前）を返す。

`log_base_dir` はサーバー側の ConfigMap で設定されたログベースディレクトリ（`LOG_BASE_DIR`）を返す。CLI は reset 時のログ一括削除にこの値を使用する。

## 4. GET /v1/jobs/{job_id}

個別ジョブの詳細を取得する。

### response

```json
{
  "job_id": 1,
  "status": "SUCCEEDED",
  "namespace": "user-alice",
  "command": "python main.py --alpha 0.1 --beta 16",
  "cwd": "/home/jovyan/project-a/exp1",
  "image": "your-registry/cjob-jupyter:2.1.0",
  "cpu": "2",
  "memory": "4Gi",
  "gpu": 0,
  "flavor": "cpu",
  "time_limit_seconds": 86400,
  "k8s_job_name": "cjob-alice-1",
  "log_dir": "/home/jovyan/.cjob/logs/1",
  "created_at": "2026-03-23T12:34:56Z",
  "dispatched_at": "2026-03-23T12:35:02Z",
  "started_at": "2026-03-23T12:35:10Z",
  "finished_at": "2026-03-23T12:37:10Z",
  "last_error": null,
  "completions": null,
  "parallelism": null,
  "succeeded_count": null,
  "failed_count": null,
  "completed_indexes": null,
  "failed_indexes": null,
  "node_name": ["worker07", "worker08"],
  "retry_count": 0,
  "retry_after": null,
  "events": [
    {"event_type": "SUBMITTED", "created_at": "2026-03-23T12:34:56Z"},
    {"event_type": "DISPATCHED", "created_at": "2026-03-23T12:35:02Z"},
    {"event_type": "RUNNING",    "created_at": "2026-03-23T12:35:10Z"},
    {"event_type": "SUCCEEDED",  "created_at": "2026-03-23T12:37:10Z"}
  ],
  "earlier_events_count": 0
}
```

`node_name` はジョブの実行に使用されたノード名のリスト（`list[str] | null`）。Watcher が RUNNING 遷移時および sweep の進行状況変化時に累積記録する。QUEUED / DISPATCHED 等の未実行ジョブでは `null`。通常ジョブでは単一要素のリスト、sweep ジョブでは使用された全ノード名のリストとなる。

`retry_count` は dispatcher の K8s API 一時障害 retry 回数（[dispatcher.md](dispatcher.md) §2.4）。`retry_after` は次回 dispatch 解禁時刻（`str | null`、RFC3339）。K8s 一時障害 retry / ResourceQuota DEFERRED / DISPATCHED 滞留ガードの差し戻し（[watcher.md](watcher.md) §3 ステップ 10）のいずれでも設定されうる。滞留ガードによる差し戻しは `events` に `UNSCHEDULABLE` として現れるため、`retry_after` が未来のジョブが「なぜ始まらないのか」は直近イベントから判別できる。

`events` は直近の job_events を時系列昇順（古い → 新しい）で最大 10 件返す。各要素は `event_type` と `created_at` のみを含み、`payload_json` はレスポンスには含めない。`earlier_events_count` は「レスポンスに含まれない、より古い events の件数」であり、0 の場合は切り捨てが発生していないことを意味する。ジョブに events が 1 件もない場合は `events=[]` / `earlier_events_count=0` を返す。

event の canonical な種類は [database.md](database.md) §3 を参照。

### エラーレスポンス

存在しない job_id または他ユーザーの job_id の場合は 404 を返す。

```json
{ "detail": "Job not found" }
```

## 5. POST /v1/jobs/{job_id}/cancel

ジョブをキャンセルする。

| 状態 | API の処理 |
|---|---|
| `QUEUED` | DB を `CANCELLED` に更新する。Dispatcher が次回スキャン時に `CANCELLED` ならスキップする |
| `HELD` | DB を `CANCELLED` に更新する。K8s Job は未作成のため削除不要 |
| `DISPATCHING` | DB を `CANCELLED` に更新する。CAS 更新の前にキャンセルが行われた場合は Dispatcher がスキップする。CAS 更新の後にキャンセルが行われた場合は K8s Job が作成されるが、Watcher が定期監視時に `CANCELLED` ジョブの K8s Job を削除する（`DISPATCHED` / `RUNNING` と同じ経路） |
| `DISPATCHED` / `RUNNING` | DB を `CANCELLED` に更新する。Watcher が定期監視時に `CANCELLED` ジョブの K8s Job を削除する |
| `SUCCEEDED` / `FAILED` / `CANCELLED` | 変更不要。`skipped` として返す |
| `DELETING` | reset 処理中のため変更不要。`skipped` として返す |

K8s Job 削除後、Watcher は DB の status が `CANCELLED` であることを確認した上で状態を維持する（`FAILED` に遷移させない）。Watcher が `RUNNING` を観測する前にキャンセルされても、タスクが実行されていれば使用量を加算する（[watcher.md](watcher.md) §3 ステップ 5 参照）。

### 他の状態変更との競合

cancel / hold / release は、Dispatcher や Watcher による同時の状態変更を上書きしないよう、対象の状態を条件にした UPDATE で行う。イベントとメトリクスは、更新が成立した場合だけ記録する。

| 操作 | UPDATE の条件 |
|---|---|
| cancel | `status IN ('QUEUED', 'DISPATCHING', 'DISPATCHED', 'RUNNING', 'HELD')` |
| hold | `status = 'QUEUED'` |
| release | `status = 'HELD'` |

更新件数が 0 の場合は状態を読み直し、行がなければ `not_found`（単一操作では 404）、あれば `skipped` として現在の状態を返す。`job_ids` を省略した hold / release（`--all` 相当）は、対象を選ぶ条件と更新を 1 つの UPDATE で行うため、`skipped` と `not_found` は常に空になる。

直前に読み込んだ状態との一致を条件にしないのは、cancel の処理中に `QUEUED` から `DISPATCHING` に進んだだけでキャンセルが失敗するのを避けるためである。

### response

```json
{
  "job_id": 1,
  "status": "CANCELLED"
}
```

### エラーレスポンス

存在しない job_id または他ユーザーの job_id の場合は 404 を返す。

```json
{ "detail": "Job not found" }
```

## 6. POST /v1/jobs/cancel

複数ジョブを一括キャンセルする。範囲指定・個別複数指定はCLI側で展開してから送る。

### request

```json
{
  "job_ids": [1, 2, 3, 4, 5]
}
```

### response

```json
{
  "cancelled":  [1, 2, 3],
  "skipped":    [4, 5],
  "not_found":  []
}
```

`skipped` は対象ジョブがすでに SUCCEEDED / FAILED / CANCELLED / DELETING の場合。

## 7. POST /v1/jobs/{job_id}/hold

ジョブを保留にする。保留中のジョブは Dispatcher の dispatch 対象から除外される。

| 状態 | API の処理 |
|---|---|
| `QUEUED` | DB を `HELD` に更新する。Dispatcher は `status = 'QUEUED'` のジョブのみ取得するため、`HELD` ジョブは自動的にスキップされる |
| `DISPATCHING` / `DISPATCHED` / `RUNNING` | 既にディスパッチ処理中または実行中のため保留不可。`skipped` として返す。Dispatcher の CAS 更新と競合して先を越された場合も同じ（§5 参照） |
| `HELD` | 既に保留中。`skipped` として返す |
| `SUCCEEDED` / `FAILED` / `CANCELLED` | 完了済み。`skipped` として返す |
| `DELETING` | reset 処理中。`skipped` として返す |

### response

```json
{
  "job_id": 1,
  "status": "HELD"
}
```

### エラーレスポンス

存在しない job_id または他ユーザーの job_id の場合は 404 を返す。

```json
{ "detail": "Job not found" }
```

## 8. POST /v1/jobs/hold

複数ジョブを一括保留にする。範囲指定・個別複数指定は CLI 側で展開してから送る。

`job_ids` を省略した場合（`--all` 相当）は namespace 内の全 `QUEUED` ジョブを保留対象とする。

### request（個別指定）

```json
{
  "job_ids": [1, 2, 3, 4, 5]
}
```

### request（全件保留）

```json
{}
```

### response

```json
{
  "held":      [1, 2, 3],
  "skipped":   [4, 5],
  "not_found": []
}
```

`skipped` は対象ジョブが QUEUED 以外の状態（HELD / DISPATCHING / DISPATCHED / RUNNING / SUCCEEDED / FAILED / CANCELLED / DELETING）の場合。

## 9. POST /v1/jobs/{job_id}/release

保留中のジョブをキューに戻す。

| 状態 | API の処理 |
|---|---|
| `HELD` | DB を `QUEUED` に更新する。Dispatcher が次回スキャン時に dispatch 対象として選択する |
| `QUEUED` / `DISPATCHING` / `DISPATCHED` / `RUNNING` | 保留中ではない。`skipped` として返す |
| `SUCCEEDED` / `FAILED` / `CANCELLED` | 完了済み。`skipped` として返す。cancel と競合して先を越された場合も同じ（§5 参照） |
| `DELETING` | reset 処理中。`skipped` として返す |

### response

```json
{
  "job_id": 1,
  "status": "QUEUED"
}
```

### エラーレスポンス

存在しない job_id または他ユーザーの job_id の場合は 404 を返す。

```json
{ "detail": "Job not found" }
```

## 10. POST /v1/jobs/release

複数ジョブの保留を一括解除する。範囲指定・個別複数指定は CLI 側で展開してから送る。

`job_ids` を省略した場合（`--all` 相当）は namespace 内の全 `HELD` ジョブを解除対象とする。

### request（個別指定）

```json
{
  "job_ids": [1, 2, 3, 4, 5]
}
```

### request（全件解除）

```json
{}
```

### response

```json
{
  "released":  [1, 2, 3],
  "skipped":   [4, 5],
  "not_found": []
}
```

`skipped` は対象ジョブが HELD 以外の状態の場合。

## 11. POST /v1/jobs/{job_id}/set

QUEUED / HELD ジョブのパラメータを変更する。指定されたフィールドのみ更新し、未指定のフィールドは現在値を維持する。

| 状態 | API の処理 |
|---|---|
| `QUEUED` | 指定パラメータを更新する。Dispatcher が次回スキャン時に更新後の値で dispatch する |
| `HELD` | 指定パラメータを更新する。release 後に更新後の値で dispatch される |
| `DISPATCHING` / `DISPATCHED` / `RUNNING` | K8s Job が作成済みのため変更不可。`skipped` として返す |
| `SUCCEEDED` / `FAILED` / `CANCELLED` | 完了済み。`skipped` として返す |
| `DELETING` | reset 処理中。`skipped` として返す |

### request

```json
{
  "flavor": "cpu-sub",
  "cpu": "4",
  "memory": "16Gi",
  "time_limit_seconds": 43200
}
```

全フィールドは省略可能。ただし、1つ以上のフィールドを指定する必要がある。全フィールドが省略された場合は 400 を返す。

| フィールド | 型 | 説明 |
|---|---|---|
| `cpu` | `string \| null` | CPU リソース（例: `"2"`, `"500m"`） |
| `memory` | `string \| null` | メモリリソース（例: `"4Gi"`, `"500Mi"`） |
| `gpu` | `int \| null` | GPU 数 |
| `flavor` | `string \| null` | ResourceFlavor 名 |
| `image` | `string \| null` | Job Pod のイメージ（§11.1 参照） |
| `time_limit_seconds` | `int \| null` | 実行時間上限（秒） |

### response

```json
{
  "job_id": 1,
  "status": "QUEUED",
  "image": "your-registry/cjob-cuda:2.1.0"
}
```

`status` はジョブの現在のステータス。変更成功時は `QUEUED` または `HELD`、`skipped` 時は実際のステータスを返す。

`image` は image が変更された場合のみ変更後の値を返す。変更されなかった場合と `skipped` 時は `null` を返す。

### 11.1 image の再解決規則

`flavor` を変更すると Job Pod のイメージが暗黙に変わりうるため、次の規則で再解決する。

| `image` | `flavor` | image の扱い |
|---|---|---|
| あり | あり / なし | 指定された値に更新する。自動再解決は行わない |
| なし | あり | 変更後 flavor に既定イメージがあればそれに更新し、なければ据え置く |
| なし | なし | 据え置く |

「変更後 flavor に既定イメージがあれば無条件で再解決する」という単純な規則を採る。「現在の image が flavor 既定由来かユーザーの明示指定か」を推定する案もあるが、変更前 flavor に既定がない場合（既定なしの flavor から既定ありの flavor への変更）に判定材料がなく、flavor 既定イメージが最も必要とされるケースが漏れる。推定に必要な情報を持つには `jobs` への列追加が必要になる。

このため `cjob add --image` で明示指定したジョブの flavor を変更すると明示指定が失われる。`--image` を同時に指定すれば回避できる。

image が変更された場合、`SET` イベントの `payload_json` にも `image` の変更前後が記録される（[database.md](database.md) §3 参照）。

### バリデーション

バリデーションは指定フィールドと未指定フィールドの現在値をマージした状態に対して行う。バリデーションルールは §2（POST /v1/jobs）と同じ（flavor 存在チェック、リソースの形式と下限、CPU/メモリ上限、1 台のノードに収まること、GPU 互換性、time_limit 範囲）。未指定フィールドの現在値も検証の対象になる。

sweep の場合は、変更後のリソースと現在の `parallelism` に対して、§2.1 の合計と Pod の数の検証も行う。`completions` と `parallelism` は変更できない。

```json
{ "detail": "Please specify at least one parameter to modify" }
```

### エラーレスポンス

存在しない job_id または他ユーザーの job_id の場合は 404 を返す。

```json
{ "detail": "Job not found" }
```

### Race condition 対策

set は、ジョブの現在値を読み込み、指定された値とマージしてから更新する。読み込みと更新の間に別の set が commit されると、未指定のフィールドを古い値に書き戻してしまう。これを防ぐため、次の条件で行をロックして読み込み、マージ・バリデーション・更新・イベントの記録が commit されるまでロックを保持する。

```sql
SELECT ... FROM jobs
WHERE namespace = :namespace AND job_id = :job_id
  AND status IN ('QUEUED', 'HELD')
FOR NO KEY UPDATE;
```

- **ロック待ちの後の再評価**: `READ COMMITTED`（PostgreSQL の既定）では、ロックを待った場合、相手が commit した最新の行に対して条件を評価し直し、その行を返す。後から実行された set は、先に行われた変更を含む値に対してマージとバリデーションを行う
- **状態を条件に含める理由**: Dispatcher の CAS（`UPDATE ... WHERE status = 'QUEUED'`）などで先に状態が変わったジョブを変更しないためである。すでに変更できない状態のジョブはロックしないため、一括変更（§12）の間も、実行中のジョブに対する Watcher の更新を待たせない
- **`FOR NO KEY UPDATE` を使う理由**: 主キーを変更しない `UPDATE` が取るロックと同じ強さであり、set どうしと、他の状態変更との直列化に十分である。`FOR UPDATE` は、`job_events` の追加時に行われる外部キーの確認も待たせる

行が返らない場合は、cancel / hold / release で更新件数が 0 の場合と同じ規則（§5「他の状態変更との競合」参照）で `not_found` または `skipped` を返す。一括変更では、該当するジョブだけを `not_found` または `skipped` とし、同じリクエストの他のジョブの変更は維持する。

## 12. POST /v1/jobs/set

複数ジョブのパラメータを一括変更する。全ジョブに同じ変更を適用する。範囲指定・個別複数指定は CLI 側で展開してから送る。

### request

```json
{
  "job_ids": [1, 2, 3],
  "flavor": "cpu-sub",
  "cpu": "4"
}
```

指定可能なフィールドは §11 と同じ（`image` を含む）。image の再解決規則も §11.1 と同じ。

### response

```json
{
  "modified":  [1, 2],
  "skipped":   [3],
  "not_found": [],
  "image":     "your-registry/cjob-cuda:2.1.0"
}
```

`image` は image が変更された場合のみ変更後の値を返す。全ジョブに同じ `flavor` / `image` を適用するため、image が変更される場合その値は全ジョブで同一になる。変更が発生しなかった場合は `null` を返す。

`skipped` は対象ジョブが QUEUED / HELD 以外の状態の場合。

バリデーションは、ジョブごとに現在値とマージした状態に対して行う（§11 参照）。このため、全ジョブに同じパラメータを適用しても、エラーになるジョブとならないジョブが混在しうる。1 件でもエラーになった場合は 400 を返し、全ジョブの変更を取り消す。

エラーが見つかっても残りのジョブの検証を続け、エラーになった全ジョブの job_id を理由ごとにまとめて `detail` に含める。ユーザーが 1 回の実行で原因のジョブをすべて特定できるようにするためである。`detail` は改行区切りの文字列とし、理由は最初に見つかった順に並べる。`skipped` / `not_found` になるジョブは含めない。

```json
{
  "detail": "No jobs were modified because of validation errors\nJobs 3, 7: flavor 'cpu' does not support GPU\nJob 12: Requested CPU (200) exceeds the maximum node capacity (128000m) for flavor 'cpu'"
}
```

**エラーのジョブだけを除いて残りを変更しない理由**：指定を誤った変更が一部のジョブにだけ適用されると、変更前の値がジョブごとに異なるため元に戻しにくく、戻す前に dispatch される可能性もある。全ジョブを取り消せば、指定を直すか、エラーのジョブを除いて再実行するだけで済む。`skipped` / `not_found` は指定した値の誤りではないため、該当するジョブだけを除いて残りを変更する。

## 13. POST /v1/jobs/delete

完了済みジョブを削除する。範囲指定・個別複数指定は CLI 側で展開してから送る。

CANCELLED / SUCCEEDED / FAILED 状態のジョブのみ削除対象とする。
QUEUED / DISPATCHING / DISPATCHED / RUNNING / HELD 状態のジョブは削除せず `skipped` として返す。
DELETING 状態のジョブは Watcher によるリセットクリーンアップが進行中のため削除せず `skipped` として返す。

`job_ids` を省略した場合（`--all` 相当）は namespace 内の全完了済みジョブを削除対象とする。
カウンタのリセットは行わない。

状態は DELETE 文の条件に含めて確認し、削除できた行だけを `deleted` として返す。同時に行われた reset が `DELETING` にした行を削除しないためである。この行が Watcher のクリーンアップより先に消えると、リセットの完了前に投入が受け付けられ、job_id の採番が 1 に戻らない。

指定された job_id は 1 件ずつ処理する。1 文にまとめると、PostgreSQL のパラメータ数の上限（65,535 個）を超えうるためである。指定された job_id のうち削除できなかったものは状態を読み直し、行がなければ `not_found`、あれば `skipped` として返す。削除を試みた後に完了したジョブは、試みた時点の状態に合わせて `"running"` とする。

### request（個別指定）

```json
{
  "job_ids": [1, 2, 3]
}
```

### request（全件削除）

```json
{}
```

### response

```json
{
  "deleted":   [1, 2],
  "log_dirs":  ["/home/jovyan/.cjob/logs/1", "/home/jovyan/.cjob/logs/2"],
  "skipped":   [
    { "job_id": 3, "reason": "running" },
    { "job_id": 4, "reason": "deleting" }
  ],
  "not_found": []
}
```

`log_dirs` は削除されたジョブの `log_dir` をリストで返す。CLI はこの値を使って PVC 上のログディレクトリを削除する。`deleted` と同じ順序で対応する。

`skipped` は対象ジョブが QUEUED / DISPATCHING / DISPATCHED / RUNNING / HELD / DELETING の場合。
`reason` の値は `"running"`（QUEUED / DISPATCHING / DISPATCHED / RUNNING）、`"held"`（HELD）、`"deleting"`（DELETING）の3種類。
CLI は `reason` に基づいてメッセージを分岐する。QUEUED / DISPATCHING / DISPATCHED / RUNNING の場合は先に `cjob cancel` するよう促し、HELD の場合は `cjob release` または `cjob cancel` するよう促し、DELETING の場合はリセット処理中である旨を表示する（[cli.md](cli.md) §10 参照）。

**§6（cancel）との設計上の違い：**
§6 の `skipped` は「すでに終了済み・処理済み」という単一の意味しか持たないため job_id のフラットなリストで十分である。一方 §11 の `skipped` は「実行中（cancel を促すべき）」と「保留中（release か cancel を促すべき）」と「DELETING（何もできない）」で CLI が取るべきアクションが根本的に異なる。また、CLI が事前に `GET /v1/jobs/{job_id}` で状態を確認してから分岐する方式はレース条件を生じさせるため採用しない。`reason` をレスポンスに含めることで、スキップ判定と理由取得を 1 回のリクエストで行える。

## 14. POST /v1/reset

ユーザーの全ジョブ履歴をリセットし、job_id の採番を 1 に戻す。

リセット可能条件：全ジョブが CANCELLED / SUCCEEDED / FAILED のいずれかであること。
以下のいずれかに該当する場合は 409 を返す。

- QUEUED / DISPATCHING / DISPATCHED / RUNNING / HELD のジョブが1件でも存在する（未完了ジョブあり）
- DELETING のジョブが1件でも存在する（前回の reset 処理がまだ完了していない）

条件を満たした場合、Submit API は全ジョブのステータスを `DELETING` に変更して即座に返す。
実際の K8s Job 削除・DB レコード削除・カウンターリセットは Watcher が非同期で実行する。
そのため、レスポンスが返った時点ではリセットはまだ完了していない。

job_id カウンターのリセット（`next_id = 1`）は Watcher が全 `DELETING` レコードの処理を完了した後に行う。
これにより reset 完了前に新規ジョブを投入しても job_id=1 は発行されず、K8s Job 名の衝突が起きない。

### 投入との競合

reset と投入（`POST /v1/jobs` / `POST /v1/sweep`）は、どちらも「確認してから書き込む」処理である。確認と書き込みの間に相手の commit が入ると、`DELETING` のジョブと投入したジョブが共存し、job_id の採番を 1 に戻せなくなる。これを防ぐため、どちらも確認の前に namespace のロック（[database.md](database.md) §2 参照）を取る。後からロックを取った側は、相手の結果を見て判定する。

| 先にロックを取った側 | 結果 |
|---|---|
| 投入 | 投入は成功し、reset は未完了ジョブありとして 409 を返す |
| reset | reset は受け付けられ、投入はリセット処理中として 409 を返す |

### response（成功時・202 Accepted）

```json
{
  "status": "accepted"
}
```

### response（実行中ジョブあり・409）

```json
{
  "message": "Cannot reset because there are incomplete jobs",
  "blocking_job_ids": [3, 7, 12]
}
```

### response（リセット処理進行中・409）

```json
{
  "message": "Cannot re-run reset because a reset is in progress. Please wait and try again."
}
```

## 15. GET /v1/usage

自身の namespace の直近 `FAIR_SHARE_WINDOW_DAYS` 日分のリソース使用状況を取得する。`namespace_daily_usage` テーブルから日別の消費量を集計して返す。

### response

```json
{
  "window_days": 7,
  "daily": [
    {
      "date": "2026-03-23",
      "cpu_millicores_seconds": 86400000,
      "memory_mib_seconds": 176947200,
      "gpu_seconds": 0
    },
    {
      "date": "2026-03-24",
      "cpu_millicores_seconds": 45000000,
      "memory_mib_seconds": 92160000,
      "gpu_seconds": 0
    }
  ],
  "total_cpu_millicores_seconds": 131400000,
  "total_memory_mib_seconds": 269107200,
  "total_gpu_seconds": 0
}
```

`daily` は `usage_date` 昇順でソートされる。ウィンドウ内に使用実績がない場合は `daily` が空配列、各 total が 0 となる。

### resource_quota

`namespace_resource_quotas` テーブルから自 namespace の ResourceQuota 情報を取得し、`resource_quota` フィールドとして返す。ResourceQuota が設定されていない、または Watcher が未同期でテーブルに行がない場合は `null` を返す。

`hard_count` / `used_count` は K8s ResourceQuota の `count/jobs.batch` に対応する。ResourceQuota に `count/jobs.batch` が含まれていない場合は `null` となる。

```json
{
  "window_days": 7,
  "daily": [...],
  "total_cpu_millicores_seconds": 131400000,
  "total_memory_mib_seconds": 269107200,
  "total_gpu_seconds": 0,
  "resource_quota": {
    "hard_cpu_millicores": 360000,
    "hard_memory_mib": 1792000,
    "hard_gpu": 4,
    "hard_count": 50,
    "used_cpu_millicores": 280000,
    "used_memory_mib": 819200,
    "used_gpu": 1,
    "used_count": 12
  }
}
```

ResourceQuota が存在しない場合:

```json
{
  "window_days": 7,
  "daily": [...],
  "total_cpu_millicores_seconds": 0,
  "total_memory_mib_seconds": 0,
  "total_gpu_seconds": 0,
  "resource_quota": null
}
```

## 16. GET /v1/flavors

利用可能な ResourceFlavor の一覧とリソース情報を返す。認証不要。

### response

```json
{
  "flavors": [
    {
      "name": "cpu",
      "has_gpu": false,
      "image": null,
      "nodes": [
        {"node_name": "worker07", "cpu_millicores": 128000, "memory_mib": 515481, "gpu": 0},
        {"node_name": "worker08", "cpu_millicores": 128000, "memory_mib": 515481, "gpu": 0}
      ],
      "quota": {"cpu": "256", "memory": "1000Gi", "gpu": "0"}
    },
    {
      "name": "gpu-a100",
      "has_gpu": true,
      "image": "your-registry/cjob-cuda:2.1.0",
      "nodes": [
        {"node_name": "gworker02", "cpu_millicores": 128000, "memory_mib": 515686, "gpu": 4}
      ],
      "quota": {"cpu": "64", "memory": "500Gi", "gpu": "4"}
    }
  ],
  "default_flavor": "cpu"
}
```

各 flavor の `nodes` には `node_resources` テーブルからその flavor に属するノードの一覧が含まれる。Watcher 未起動でノード情報がない flavor は `nodes` が空配列となる。

`quota` には `flavor_quotas` テーブルから取得した ClusterQueue の nominalQuota が含まれる。Watcher 未同期で quota 情報がない flavor は `quota` が `null` となる。

`image` は `RESOURCE_FLAVORS` に定義された flavor 既定イメージ（[resources.md](resources.md) 参照）。設定されていない flavor では `null` となり、その flavor ではジョブ投入時に投入 Pod のイメージが使われる（§2.2 参照）。

`default_flavor` は ConfigMap `DEFAULT_FLAVOR` の値。

## 17. GET /v1/cli/version

PVC 上に配置された CLI バイナリの最新バージョンを返す。認証不要。

Submit API は PVC（`cli-binary`）の `latest` ファイルを読み取り、最新バージョン文字列を返す。

### response

```json
{
  "version": "1.2.0"
}
```

### エラーレスポンス

PVC に `latest` ファイルが存在しない場合（バイナリ未配置）は 404 を返す。

```json
{ "detail": "CLI binary not found" }
```

## 18. GET /v1/cli/versions

PVC 上に配置された CLI バイナリの全バージョン一覧を返す。認証不要。

Submit API は PVC（`cli-binary`）のディレクトリエントリをスキャンし、利用可能なバージョンの一覧を返す。`latest` ファイルおよびディレクトリ以外のエントリは除外する。バージョンは semver 降順でソートされる（`packaging.version.Version` によるパース。パース不能なエントリは除外）。

### response

```json
{
  "versions": ["1.3.1-beta.2", "1.3.1-beta.1", "1.3.0", "1.2.0", "1.1.0"],
  "latest": "1.3.0"
}
```

### エラーレスポンス

PVC に `latest` ファイルが存在しない場合は 404 を返す。

```json
{ "detail": "CLI binary not found" }
```

## 19. GET /v1/cli/download

PVC 上に配置された CLI バイナリを返す。認証不要。

### クエリパラメータ

| パラメータ | 型 | 省略時の挙動 |
|---|---|---|
| `version` | 文字列（任意） | `latest` ファイルが指すバージョンのバイナリを返す |

`version` 指定時はそのバージョンの `<version>/cjob` バイナリを返す。省略時は `latest` ファイルからバージョンを読み取る（後方互換）。

`Content-Type: application/octet-stream` で返す。

```
GET /v1/cli/download
GET /v1/cli/download?version=1.3.1-beta.1
```

### エラーレスポンス

バージョン文字列の形式が不正な場合は 400 を返す。

```json
{ "detail": "Invalid version format" }
```

バイナリが存在しない場合は 404 を返す。

```json
{ "detail": "CLI binary not found" }
```
