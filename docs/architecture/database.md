# PostgreSQL 設計

## 1. `jobs` テーブル

job_id はユーザー（namespace）ごとに 1 から始まる連番とする。
グローバルな一意性は `(namespace, job_id)` の複合主キーで保証する。

```sql
CREATE TABLE jobs (
    job_id        INTEGER NOT NULL,
    "user"        TEXT NOT NULL,
    namespace     TEXT NOT NULL,
    image         TEXT NOT NULL,           -- Submit API が解決した確定イメージ（--image > flavor 既定 > 投入 Pod）
    command       TEXT NOT NULL,
    cwd           TEXT NOT NULL,
    env_json      JSONB NOT NULL DEFAULT '{}',
    cpu           TEXT NOT NULL,
    memory        TEXT NOT NULL,
    gpu           INTEGER NOT NULL DEFAULT 0,
    flavor        TEXT NOT NULL DEFAULT 'cpu', -- ジョブ実行先の ResourceFlavor 名（例: 'cpu', 'gpu-a100'）
    time_limit_seconds INTEGER NOT NULL,   -- 実行時間上限（秒）。Watcher が started_at 起点で強制する
    status        TEXT NOT NULL,
    retry_count   INTEGER NOT NULL DEFAULT 0,
    retry_after   TIMESTAMPTZ,              -- 次回 dispatch 解禁時刻（NULL = 即時対象）
    unschedulable_count INTEGER NOT NULL DEFAULT 0,  -- DISPATCHED 滞留ガードによる差し戻し回数（Watcher が記録）
    k8s_job_name  TEXT,
    log_dir       TEXT,          -- /home/jovyan/.cjob/logs/<job_id>
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    dispatched_at TIMESTAMPTZ,
    started_at    TIMESTAMPTZ,             -- Watcher がジョブを RUNNING に更新した時刻。RUNNING を観測する前にキャンセルされた実行済みのジョブでは、使用量を加算した時刻
    finished_at   TIMESTAMPTZ,             -- SUCCEEDED / FAILED へのすべての遷移で設定する。CANCELLED への遷移では設定しない
    last_error    TEXT,
    completions       INTEGER,       -- sweep のタスク総数。NULL = 通常ジョブ
    parallelism       INTEGER,       -- sweep の同時実行数
    completed_indexes TEXT,          -- 成功インデックス（K8s 圧縮表記、例: "0-49,51-99"）
    failed_indexes    TEXT,          -- 失敗インデックス（K8s 圧縮表記、例: "50"）
    succeeded_count   INTEGER,       -- 成功タスク数
    failed_count      INTEGER,       -- 失敗タスク数
    node_name         TEXT,          -- ジョブ実行ノード名（カンマ区切りリスト）。Watcher が RUNNING 遷移時および sweep の succeeded_count/failed_count 変化時に累積記録する。RUNNING スキップ時は完了遷移時に取得。未記録の場合は K8s Job が存在する間、再取得する。通常ジョブでは単一ノード名、sweep ジョブでは使用された全ノード名が記録される
    cpu_millicores    INTEGER,       -- cpu 文字列のパース済み数値（ミリコア）。"500m" → 500, "2" → 2000。Dispatcher の in-flight CTE で使用
    memory_mib        INTEGER,       -- memory 文字列のパース済み数値（MiB）。"4Gi" → 4096, "500Mi" → 500。Dispatcher の in-flight CTE で使用
    PRIMARY KEY (namespace, job_id)
);

-- k8s_job_name による高速検索用インデックス（orphan Job 検出・API レスポンス等で使用）
-- ※ Watcher のジョブ特定には cjob.io/job-id ラベルを使用する（k8s_job_name 照合は使用しない）
CREATE INDEX idx_jobs_k8s_job_name ON jobs (k8s_job_name);

-- Dispatcher の dispatch budget 計算を効率化するためのインデックス
CREATE INDEX idx_jobs_namespace_status ON jobs (namespace, status);
```

`completions IS NULL` で通常ジョブと sweep ジョブを判別する。sweep ジョブの場合、`completed_indexes` / `failed_indexes` は K8s API の `status.completedIndexes` / `status.failedIndexes`（圧縮表記文字列）を Watcher が書き込む。`succeeded_count` / `failed_count` は `completed_indexes` のパースなしに集計値を参照するためのキャッシュカラムである。

`retry_after` は「このジョブを次に dispatch してよい時刻」であり、Dispatcher の候補取得クエリが `retry_after IS NULL OR retry_after <= NOW()` で参照する（[dispatcher.md](dispatcher.md) §1.2 参照）。設定されるのは以下の 3 経路である。

| 経路 | 設定者 | 間隔 | `retry_count` | `unschedulable_count` |
|---|---|---|---|---|
| K8s API 一時障害の再試行（`RETRY`） | Dispatcher | `DISPATCH_RETRY_INTERVAL_SEC` | +1 | 変化なし |
| ResourceQuota race の差し戻し（`DEFERRED`） | Dispatcher | `RESOURCE_QUOTA_SYNC_INTERVAL_SEC × 2`（根拠は [dispatcher.md](dispatcher.md) §2.5 参照） | 変化なし | 変化なし |
| DISPATCHED 滞留ガードの差し戻し（`UNSCHEDULABLE`） | Watcher | `min(WATCHER_DISPATCH_TIMEOUT_SEC × 2^(n-1), WATCHER_DISPATCH_BACKOFF_MAX_SEC)` | 変化なし | +1 |

`unschedulable_count` は DISPATCHED 滞留ガード（[watcher.md](watcher.md) §3 ステップ 10 参照）がジョブを `QUEUED` に差し戻した累積回数である。用途は 2 つある。

- 指数バックオフの指数（上表の `n`）として `retry_after` の算出に使う
- Dispatcher の滞留ジョブ検知が「差し戻されてバックオフ待機中のジョブ」を識別するために使う（`status = 'QUEUED'` かつ `unschedulable_count > 0` かつ `retry_after > NOW()`、[dispatcher.md](dispatcher.md) §2.4.2 参照）

`retry_count` と分離しているのは、滞留がジョブ自身の失敗ではなくクラスタ側の空き不足に起因するため、`DISPATCH_MAX_RETRIES` の retry budget を消費させないためである。ジョブが実行を開始（`RUNNING` 遷移）しても値はリセットしない。差し戻しの履歴として残し、`job_events` の `UNSCHEDULABLE` 件数と一致させる。

`cpu_millicores` / `memory_mib` は `cpu` / `memory` 文字列カラムの非正規化数値表現であり、Submit API がジョブ作成時に `parse_cpu_millicores()` / `parse_memory_mib()` で設定する。Dispatcher の DRF クエリで DISPATCHING/DISPATCHED ジョブの予測消費量を SQL 内で集計するために使用する（[dispatcher.md](dispatcher.md) §1.2 参照）。

## 2. `user_job_counters` テーブル

ユーザーごとの job_id 採番カウンタ。reset 時に 1 に戻す。

```sql
CREATE TABLE user_job_counters (
    namespace   TEXT PRIMARY KEY,
    next_id     INTEGER NOT NULL DEFAULT 1
);
```

採番は Submit API がアトミックに行う。

```sql
-- 採番クエリ（競合防止のため RETURNING で採番と increment を同時に行う）
INSERT INTO user_job_counters (namespace, next_id)
VALUES (:namespace, 2)
ON CONFLICT (namespace) DO UPDATE
    SET next_id = user_job_counters.next_id + 1
RETURNING next_id - 1;   -- 発行された job_id
```

### namespace のロック

このテーブルの行ロックを、投入、reset、Watcher のリセットクリーンアップを namespace 単位で直列化するロックとしても使う（用途は [api.md](api.md) §14 と [watcher.md](watcher.md) §3 ステップ 6 参照）。値を変えない UPSERT でロックを取り、commit または rollback まで保持する。

```sql
INSERT INTO user_job_counters (namespace, next_id)
VALUES (:namespace, 1)
ON CONFLICT (namespace) DO UPDATE
    SET next_id = user_job_counters.next_id;
```

- **UPSERT を使う理由**: `SELECT ... FOR UPDATE` は、行がまだない namespace をロックできない。UPSERT は行を作ってロックする。作られる行の `next_id = 1` は、reset 完了後と同じ状態である
- **確認より先にロックを取る**: `READ COMMITTED`（PostgreSQL の既定）では文ごとに最新の commit 結果を読むため、ロック待ちの間に相手が commit した内容が、その後の確認に反映される
- **ロックの範囲**: 同じ namespace の投入どうしも、ロックの取得から commit まで直列になる。他の namespace には影響しない
- **ロックの順序**: このロックを使う処理は、`jobs` の行を変更する前に取る。逆順に取ると、デッドロックが起こりうる

## 3. `job_events` テーブル

```sql
CREATE TABLE job_events (
    id           BIGSERIAL PRIMARY KEY,
    namespace    TEXT NOT NULL,
    job_id       INTEGER NOT NULL,
    event_type   TEXT NOT NULL,
    payload_json JSONB NOT NULL DEFAULT '{}',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    FOREIGN KEY (namespace, job_id) REFERENCES jobs(namespace, job_id)
        ON DELETE CASCADE   -- jobs レコード削除時に job_events も連動削除
);
```

### 3.1 canonical `event_type` 一覧

`event_type` は以下の値を canonical として扱う。新しい種別を追加する際は本節と実装を同時に更新すること。

| event_type   | 記録タイミング | 記録者 | 典型的な `payload_json` |
|---|---|---|---|
| `SUBMITTED`  | Submit API がジョブを作成した直後 | Submit API | `{}` |
| `DISPATCHED` | Dispatcher が K8s Job を作成し `DISPATCHING` → `DISPATCHED` に遷移した直後 | Dispatcher | `{}` |
| `RETRY`      | Dispatcher が K8s API 一時障害で `DISPATCHING` → `QUEUED` に戻した（`retry_count` が増える） | Dispatcher | `{}` |
| `DEFERRED`   | Dispatcher が ResourceQuota race で `DISPATCHING` → `QUEUED` に戻した（`retry_count` は増えない、[dispatcher.md](dispatcher.md) §2.5 参照） | Dispatcher | `{}` |
| `UNSCHEDULABLE` | Watcher が DISPATCHED 滞留ガードで `DISPATCHED` → `QUEUED` に戻した（`retry_count` は増えず `unschedulable_count` が増える、[watcher.md](watcher.md) §3 ステップ 10 参照） | Watcher | `{"waited_sec": 1834, "attempt": 1, "backoff_sec": 1800}` |
| `RUNNING`    | Watcher が Pod の実行中（sweep では実行済みタスクの終了も含む）を検知し DB status を `RUNNING` に更新した | Watcher | `{}` |
| `SUCCEEDED`  | Watcher が K8s Job の complete を検知 | Watcher | `{}` |
| `FAILED`     | Watcher / Dispatcher がジョブを FAILED に遷移させた（permanent error、retry 上限到達、K8s Job 消失、制限時間超過、イメージ pull 失敗など） | Dispatcher / Watcher | `{"error": "..."}`（Dispatcher の mark_failed 経由時） |
| `CANCELLED`  | API がキャンセル要求を受理した時 | API | `{}` |
| `HELD`       | API が hold 操作を受理した時 | API | `{}` |
| `RELEASED`   | API が release 操作を受理した時 | API | `{}` |
| `SET`        | API が set 操作でパラメータを変更した時 | API | 変更内容（例: `{"cpu": {"old": "1", "new": "2"}}`）。flavor 変更に伴い image が再解決された場合は `image` も含む（[api.md](api.md) §11.1 参照） |

`GET /v1/jobs/{job_id}` レスポンスの `events` フィールドはこれらを時系列順に最大 10 件返す（[api.md](api.md) §4 参照）。CLI で表示する際も同じ文字列をそのまま表示する前提のため、新しい event_type は英大文字の短いトークンを使い、既存 event_type のリネームは避けること（CLI の後方互換を壊す）。

## 4. `namespace_weights` テーブル

namespace ごとの fair sharing の重み（weight）を管理する。weight が大きい namespace ほど、同じ累計消費量でも DRF の dominant share が小さく評価され、dispatch 優先度が高くなる。

```sql
CREATE TABLE namespace_weights (
    namespace TEXT PRIMARY KEY,
    weight    REAL NOT NULL DEFAULT 1.0
);
```

Dispatcher の DRF ソートでは `dominant_share / weight` でソートする。テーブルに行がない namespace は weight = 1 として扱う（`COALESCE(w.weight, 1)`）。

- **weight = 0**: dispatch 対象から除外される（使用禁止）。ジョブは QUEUED に留まり、weight を 0 より大きい値に戻すと dispatch が再開される。管理者が特定ユーザーにクラスタ全体を専有させたい場合に、他ユーザーの weight を 0 に設定することで実現できる
- **weight > 0**: weight が大きい namespace ほど、同じ累計消費量でも dominant share が小さく評価され、dispatch 優先度が高くなる。例えば weight = 2 の namespace は、weight = 1 の namespace より多くのリソースを使い切るまで優先的に dispatch される。実数値（例: 1.5）を指定可能

## 5. `namespace_daily_usage` テーブル

namespace ごとの日別リソース消費量を記録する。Dispatcher の fair sharing（dispatch 優先度の調整）に使用する。直近 `FAIR_SHARE_WINDOW_DAYS` 日分の合計をスライディングウィンドウで計算し、DRF の dominant share を求める。

`jobs` テーブルとは独立しており、`cjob reset` による jobs レコード削除の影響を受けない。

```sql
CREATE TABLE namespace_daily_usage (
    namespace              TEXT NOT NULL,
    usage_date             DATE NOT NULL,
    flavor                 TEXT NOT NULL DEFAULT 'cpu',
    cpu_millicores_seconds BIGINT NOT NULL DEFAULT 0,
    memory_mib_seconds     BIGINT NOT NULL DEFAULT 0,
    gpu_seconds            BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (namespace, usage_date, flavor)
);
```

### 5.1 カラム説明

| カラム | 型 | 説明 |
|---|---|---|
| `namespace` | TEXT | ユーザーの namespace |
| `usage_date` | DATE | 消費が記録された日（UTC） |
| `flavor` | TEXT | ResourceFlavor 名。DRF 計算時に `flavor_quotas.drf_weight` を乗じるために記録する |
| `cpu_millicores_seconds` | BIGINT | `time_limit_seconds × cpu（ミリコア換算）` のその日の合計。"2" → 2000, "0.5" → 500 |
| `memory_mib_seconds` | BIGINT | `time_limit_seconds × memory（MiB 換算）` のその日の合計。"4Gi" → 4096, "500Mi" → 500 |
| `gpu_seconds` | BIGINT | `time_limit_seconds × gpu（個数）` のその日の合計 |

### 5.2 加算処理

**加算の原則:** 実行されたジョブに加算する。実行の有無を確認できない場合も加算する。確認できないジョブを加算しないと、実行済みのジョブが加算を免れるためである。

| ジョブの経過 | 加算 | 理由 |
|---|---|---|
| RUNNING になった | する | 実行中の Pod を観測したか、sweep で実行されたタスクが終了している（[watcher.md](watcher.md) §4.3） |
| RUNNING を観測せず SUCCEEDED になった | する | 完了したので、実行されている |
| RUNNING を観測せず FAILED になった | 未起動と確認できた場合だけしない | 短時間で失敗した場合と、コンテナが起動しなかった場合がある |
| RUNNING を観測する前にキャンセルされた（その後の reset を含む） | 実行されたと判定した場合だけする | 実行が始まっても、Watcher が観測するまで status は DISPATCHED のままである |
| イメージ pull 失敗で FAILED になった | 実行されたと判定した場合だけする | pull に失敗した Pod は実行されていないが、sweep の他のタスクは実行済みの場合がある |
| 滞留ガードで QUEUED に差し戻された、または FAILED になった | しない | 実行されたと判定したジョブは対象にならない（[watcher.md](watcher.md) §3 ステップ 10） |
| RUNNING を観測する前にキャンセルされ、直後に `cjob delete` で削除された | しない（原則の例外） | 加算に必要な情報が DB に残らない。1 回あたりの計算が短いため許容する（[watcher.md](watcher.md) §3 ステップ 5） |
| DISPATCHED のまま K8s Job が消失して FAILED になった | しない（原則の例外） | 実行の有無を確認できないが、発生がまれである（[watcher.md](watcher.md) §3 ステップ 8） |

判定条件は [watcher.md](watcher.md) §3 ステップ 2 の「未起動の判定」と「実行の判定」を参照。Pod の取得に失敗した場合、「実行の判定」は K8s Job の値だけで行う（原則の例外）。エラーの種類ではなくコンテナが起動したかどうかで判定するのは、種類を列挙すると想定外の起動失敗が漏れるためである。

Watcher がジョブを RUNNING に遷移させる際に、`started_at` の記録と同じトランザクション内で当日分の消費量を加算する。

加算量の計算: `time_limit_seconds × リソース量`（方式 C: 予約のみ、返却なし）。sweep ジョブの場合は `time_limit_seconds × リソース量 × parallelism`（同時に使用するリソースの最大量を反映）。ジョブが `time_limit_seconds` より早く完了しても返却しない。これにより、ユーザーが `time_limit_seconds` を適切に見積もるインセンティブが生まれ、隙間充填（gap filling）の推定精度も向上する。

RUNNING を観測した後のキャンセルは、加算済みであり、返却しない。

RUNNING を観測しないまま終了またはキャンセルになったジョブには、上記の表に従って同じ計算で加算する（[watcher.md](watcher.md) §3 ステップ 2 の完了フォールバック、およびステップ 5・6・11 参照）。

```sql
INSERT INTO namespace_daily_usage (namespace, usage_date, flavor, cpu_millicores_seconds, memory_mib_seconds, gpu_seconds)
VALUES (:namespace, CURRENT_DATE, :flavor, :delta_cpu, :delta_mem, :delta_gpu)
ON CONFLICT (namespace, usage_date, flavor) DO UPDATE SET
    cpu_millicores_seconds = namespace_daily_usage.cpu_millicores_seconds + EXCLUDED.cpu_millicores_seconds,
    memory_mib_seconds     = namespace_daily_usage.memory_mib_seconds + EXCLUDED.memory_mib_seconds,
    gpu_seconds            = namespace_daily_usage.gpu_seconds + EXCLUDED.gpu_seconds;
```

アトミックな UPSERT により、その日の初回は INSERT、以降は加算。

### 5.3 ウィンドウ集計

Dispatcher が `fetch_dispatchable_jobs()` で DRF の dominant share を計算する際に、直近 `FAIR_SHARE_WINDOW_DAYS` 日分の消費量を集計する。

```sql
-- window_days=7 の場合: CURRENT_DATE - 7 より後 = 6日前〜当日の 7 日分が集計対象
-- （ちょうど 7 日前の行は §5.4 で削除済みかつ本条件でも対象外）
-- (namespace, flavor) 単位で集計する（drf_weight は Dispatcher 側で GREATEST 計算後に適用する）
SELECT u.namespace, u.flavor,
       SUM(u.cpu_millicores_seconds) AS cpu_millicores_seconds,
       SUM(u.memory_mib_seconds) AS memory_mib_seconds,
       SUM(u.gpu_seconds) AS gpu_seconds
FROM namespace_daily_usage u
WHERE u.usage_date > CURRENT_DATE - :window_days
GROUP BY u.namespace, u.flavor
```

ウィンドウの外側にある古い日は自然に集計対象から外れる。毎日、最も古い日が脱落するため、一括リセットの断崖が生じない。

### 5.4 古い行の削除

Dispatcher が `fetch_dispatchable_jobs()` を実行する直前に、保持期間外の古い行を削除する。保持期間は `USAGE_RETENTION_DAYS`（デフォルト 7）で制御する。DRF 計算ウィンドウ（`FAIR_SHARE_WINDOW_DAYS`）とは別のキーで設定するため、将来 DRF 以外の用途で消費量データを参照する場合に、より長い期間のデータを保持できる。

`USAGE_RETENTION_DAYS >= FAIR_SHARE_WINDOW_DAYS` が必須である（等号可）。破ると DRF ウィンドウ内のデータが先に削除され、スコアが過小評価される。また、両キーとも 1 以上でなければならない（[resources.md](resources.md) §2 参照）。

```sql
DELETE FROM namespace_daily_usage
WHERE usage_date <= CURRENT_DATE - :retention_days;
```

### 5.5 設計判断

- **jobs テーブルと独立**: FK を持たないため、`cjob reset` の `DELETE FROM jobs` に影響されない
- **日別に分割**: スライディングウィンドウにより、一括リセットの断崖（リセット直後に全員の消費量が 0 になる問題）を解消する。毎日、最も古い日が自然に脱落するため、消費量の変化が滑らかになる
- **リソース種別ごとにカラムを分離**: CPU・メモリ・GPU の消費パターンが異なるため、Dispatcher が重み付けを柔軟に設定できるよう分離する
- **BIGINT の十分性**: `time_limit_seconds`（最大 604800）× `cpu_millicores`（最大 360000）でも 1 日あたり最大約 2.2 × 10^11。BIGINT（最大 9.2 × 10^18）で十分
- **flavor 列**: DRF 計算で flavor ごとに独立して dominant share を算出するため、flavor 単位で消費量を分離して記録する。`drf_weight` は記録時ではなく計算時に適用することで、weight 変更が既存の履歴データに即座に反映される
- **保持期間の分離**: `USAGE_RETENTION_DAYS` を `FAIR_SHARE_WINDOW_DAYS` と別のキーにすることで、DRF 以外の用途（利用統計等）で消費量データを参照する際に、より長い期間のデータを保持できる。ただし `USAGE_RETENTION_DAYS >= FAIR_SHARE_WINDOW_DAYS` を満たす必要がある（§5.4 参照）
- **行数の見積もり**: namespace 数 × ウィンドウ日数 × flavor 数。20 namespace × 7 日 × 3 flavor = 420 行程度であり、集計クエリのコストは無視できる

## 6. `node_resources` テーブル

クラスタ内の計算ノードごとの effective allocatable リソース（`allocatable` から DaemonSet Pod の request 分を差し引いた値）を記録する。Watcher が K8s API からノード情報を定期取得（`NODE_RESOURCE_SYNC_INTERVAL_SEC`、デフォルト 300 秒）し、UPSERT で更新する。

```sql
CREATE TABLE node_resources (
    node_name           TEXT PRIMARY KEY,
    cpu_millicores      INTEGER NOT NULL,    -- effective allocatable CPU（ミリコア、DaemonSet Pod の request を差し引き済み）
    memory_mib          INTEGER NOT NULL,    -- effective allocatable memory（MiB、DaemonSet Pod の request を差し引き済み）
    gpu                 INTEGER NOT NULL DEFAULT 0,  -- allocatable GPU（nvidia.com/gpu）
    flavor              TEXT NOT NULL DEFAULT 'cpu', -- ResourceFlavor 名（RESOURCE_FLAVORS 設定の name と一致）
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

CPU・memory は DaemonSet Pod（calico-node、kube-proxy 等）の request 分を差し引いた effective allocatable を格納する。これにより Submit API のリジェクト判定、Dispatcher の DRF 正規化、cjobctl の `set-quota` バリデーションがすべて「実際にジョブ用に使える量」で動作する。GPU は DaemonSet 由来の消費が想定されないため差し引きは行わない。

`flavor` 列は Watcher がノードの取得元セレクタに基づいて設定する。`RESOURCE_FLAVORS` 設定（[resources.md](resources.md) 参照）の各 flavor 定義の `label_selector` で取得したノードに、その flavor の `name` を設定する。`DEFAULT 'cpu'` により、既存データとの後方互換性を確保する。

### 6.1 同期処理

Watcher が `RESOURCE_FLAVORS` 設定（[resources.md](resources.md) 参照）の各 flavor 定義の `label_selector` に一致するノードの `status.allocatable` を取得し、`list_pod_for_all_namespaces()` で取得した DaemonSet Pod の CPU/memory request を差し引いた effective allocatable を計算してノードごとに UPSERT する。DB に存在するが K8s から消えたノード（撤去・ラベル除去）は DELETE する。詳細は [watcher.md](watcher.md) §1.1 を参照。

```sql
-- UPSERT（ノードごと）
INSERT INTO node_resources (node_name, cpu_millicores, memory_mib, gpu, flavor, updated_at)
VALUES (:name, :cpu, :mem, :gpu, :flavor, NOW())
ON CONFLICT (node_name) DO UPDATE SET
    cpu_millicores = :cpu,
    memory_mib = :mem,
    gpu = :gpu,
    flavor = :flavor,
    updated_at = NOW();

-- K8s から消えたノードの削除
DELETE FROM node_resources WHERE node_name != ALL(:current_node_names);
```

### 6.2 参照パターン

**Submit API（リソース超過リジェクト判定）**: 指定された flavor のノードの行をすべて取得し、各リソースの最大値を求める。`flavor_quotas` テーブルの nominalQuota と合わせて、有効上限を `min(最大ノード allocatable, nominalQuota)` で決定する。要求リソースが有効上限を超える場合と、すべての要求を同時に満たすノードがない場合は、400 でリジェクトする。sweep では、allocatable の合計と、ノードごとに置ける Pod の数の合計も判定する（[api.md](api.md) §2・§2.1 参照）。

```sql
SELECT cpu_millicores, memory_mib, gpu
FROM node_resources
WHERE flavor = :flavor;
```

**Dispatcher（DRF 正規化）**: flavor ごとの allocatable 合計を取得し、`flavor_quotas` テーブル（§7）の nominalQuota と比較して、`MIN(allocatable, nominalQuota)` をその flavor の容量とする。flavor をまたいだ合算はしない。これにより、nominalQuota が allocatable より小さい場合に、実際に使用可能なリソース量で正規化される。`flavor_quotas` に存在しない flavor は quota 制約なしとして、allocatable 合計をそのまま容量とする（`flavor_quotas` が空の場合は全 flavor が該当する）。

```sql
-- flavor ごとの allocatable 合計
SELECT flavor,
       COALESCE(SUM(cpu_millicores), 0) AS total_cpu,
       COALESCE(SUM(memory_mib), 0) AS total_memory,
       COALESCE(SUM(gpu), 0) AS total_gpu
FROM node_resources
GROUP BY flavor;

-- nominalQuota（§7.2 と同じクエリ）
SELECT flavor, cpu, memory, gpu FROM flavor_quotas;
```

Python 側で flavor ごとに `MIN(allocatable, nominalQuota)` を計算し、`drf_weight` と合わせて per-flavor 容量として保持する（`_fetch_flavor_caps()` 関数）。nominalQuota の TEXT 値は `parse_cpu_millicores()` / `parse_memory_mib()` / `parse_count()` でパースする。変換できない場合は allocatable をそのまま容量とする（[resources.md](resources.md) §3 参照）。

**cjobctl（flavor 別 allocatable 合計）**: `set-quota` のバリデーションで、指定 flavor に対応するノード群の allocatable 合計を取得する。flavor 名は Kueue ResourceFlavor 名と統一されているため、変換処理なしでそのままクエリに使用する。

CPU は bin-packing 制約を反映して、ノードごとに整数コア単位で切り下げてから合算する。各ノードの端数コア（例: DaemonSet Pod 差し引き後の 0.633 cores の余剰）は整数コアジョブから消費できず、nominalQuota を端数を含めた合計まで許容すると「cluster-wide quota には余裕があるが、どのノードにも配置できず DISPATCHED で待機するジョブ」が発生するため。メモリと GPU は単純合算する（memory は MiB 単位で既に十分細かく、GPU は元から整数）。

```sql
SELECT COALESCE(SUM((cpu_millicores / 1000) * 1000), 0) AS total_cpu,
       COALESCE(SUM(memory_mib), 0) AS total_memory,
       COALESCE(SUM(gpu), 0) AS total_gpu
FROM node_resources
WHERE flavor = :flavor;
```

### 6.3 設計判断

- **ノードごとに行を持つ理由**: Submit API のリジェクト判定には「要求がどのノードに収まるか」の判定が必要であり、クラスタ合計だけでは不十分。ノードごとのデータを保持することで、ノード単位のリジェクト判定と SUM() による DRF 正規化の両方を単一テーブルで実現する
- **updated_at**: cjobctl でノード情報の鮮度を確認するために使用する。Watcher が停止した場合に古いデータを検知可能にする
- **行数の見積もり**: 計算ノード数と同数。10〜50 ノード程度を想定しており、クエリのコストは無視できる
- **テーブルが空の場合のフォールバック**: Watcher 未起動時は `node_resources` が空となる。Submit API はバリデーションをスキップし、Dispatcher は DRF ソートを無効化して namespace 名順にフォールバックする。これにより Watcher 起動前でもシステムが動作する
- **flavor 名の統一**: `node_resources.flavor` と `jobs.flavor` の値は Kueue ResourceFlavor の `metadata.name` と一致させる。これにより DB クエリと Kueue API の間で名前変換が不要になる
- **DaemonSet Pod の request を差し引く理由**: `status.allocatable` は DaemonSet Pod（calico-node、kube-proxy 等）の request を含んだ値であり、そのままでは「ジョブ用に実際に使える量」を上回る。Submit API のリソース上限バリデーション（単一ノードの最大 allocatable）と cjobctl の `set-quota` バリデーション（flavor ごとの allocatable 合計）を実態に合わせるため、Watcher 側で差し引いた effective allocatable を記録する。これにより「上限表示では投入できるはずなのに Kubernetes スケジューラに配置できない」状態を防ぐ

## 7. `flavor_quotas` テーブル

ClusterQueue の各 ResourceFlavor に対する nominalQuota を記録する。Watcher が K8s API から ClusterQueue を定期取得（`node_resources` と同じサイクル）し、UPSERT で更新する。

```sql
CREATE TABLE IF NOT EXISTS flavor_quotas (
    flavor      TEXT PRIMARY KEY,
    cpu         TEXT NOT NULL,
    memory      TEXT NOT NULL,
    gpu         TEXT NOT NULL DEFAULT '0',
    drf_weight  REAL NOT NULL DEFAULT 1.0,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

`cpu`・`memory`・`gpu` は nominalQuota の値を K8s リソース量文字列のまま保存する（例: `"256"`、`"1000Gi"`、`"4"`）。CLI でそのまま表示に使用するため、パース→復元による情報損失を避ける。

`drf_weight` は DRF 計算時にこの flavor の dominant share に乗じる重み係数である（消費量や容量には乗じない。§7.2 参照）。デフォルト 1.0。GPU など貴重なリソースには大きい値（例: 2.0）、低スペック flavor には小さい値（例: 0.5）を設定する。Watcher の sync は `cpu`・`memory`・`gpu`・`updated_at` のみを更新するため、`drf_weight` は干渉されない。`cjobctl cluster set-drf-weight` で設定する。

### 7.1 同期処理

Watcher が `CustomObjectsApi.get_cluster_custom_object()` で ClusterQueue を取得し、`spec.resourceGroups[0].flavors[]` の各 flavor について `resources[]` から nominalQuota を読み取り、UPSERT する。DB に存在するが ClusterQueue にない flavor は DELETE する。

```sql
-- UPSERT（flavor ごと）
INSERT INTO flavor_quotas (flavor, cpu, memory, gpu, updated_at)
VALUES (:flavor, :cpu, :memory, :gpu, NOW())
ON CONFLICT (flavor) DO UPDATE SET
    cpu = :cpu,
    memory = :memory,
    gpu = :gpu,
    updated_at = NOW();

-- ClusterQueue から消えた flavor の削除
DELETE FROM flavor_quotas WHERE flavor != ALL(:current_flavors);
```

### 7.2 参照パターン

**Submit API（リソース超過リジェクト判定）**: ジョブ投入時に指定 flavor の nominalQuota を取得し、`node_resources` の MAX 値と合わせて有効上限を `min(max_node_allocatable, nominalQuota)` で決定する。sweep ではクラスタ全体チェックの上限を `min(allocatable 合計, nominalQuota)` で決定する。

```sql
SELECT cpu, memory, gpu
FROM flavor_quotas
WHERE flavor = :flavor;
```

**Submit API（`GET /v1/flavors`）**: 各 flavor の nominalQuota を取得し、CLI に返す。CLI は `node_resources` の MAX 値と合わせて、タスクあたりのリソース上限（`min(max_node_allocatable, nominalQuota)`）を計算・表示する。

```sql
SELECT flavor, cpu, memory, gpu
FROM flavor_quotas;
```

**Dispatcher（DRF flavor weight）**: flavor ごとの容量（`MIN(allocatable, nominalQuota)`）と `drf_weight` を取得し、flavor 単位の dominant share 計算に使用する。`drf_weight` は消費量や容量に直接乗じるのではなく、flavor ごとの dominant share（`GREATEST(cpu_share, mem_share, gpu_share)`）に乗じてから全 flavor で合算する。

```sql
SELECT flavor, cpu, memory, gpu, drf_weight FROM flavor_quotas;
```

**cjobctl（DRF weight 設定）**: 指定 flavor の `drf_weight` を更新する。

```sql
UPDATE flavor_quotas SET drf_weight = :weight WHERE flavor = :flavor;
```

### 7.3 設計判断

- **TEXT 保存**: nominalQuota を K8s リソース量文字列のまま保存する。CLI の表示で "1000Gi" をそのまま使用でき、数値パース→復元の情報損失（例: 1000Gi → 1024000 MiB → 復元不可）を回避する。DB 上でのリソース量演算は不要
- **テーブルが空の場合のフォールバック**: Watcher 未同期時は `flavor_quotas` が空となる。Submit API のリソースバリデーションは `node_resources` の allocatable のみで判定する。`GET /v1/flavors` は `quota: null` を返し、CLI は `(Resource information is not available yet)` と表示する
- **drf_weight の分離**: `drf_weight` は Kueue から取得する値ではなく管理者が設定する値であるため、Watcher の sync 対象外とし、`cjobctl cluster set-drf-weight` で個別に設定する。Watcher が flavor を DELETE した場合は `drf_weight` も削除され、INSERT した場合はデフォルト 1.0 が適用される
- **行数の見積もり**: flavor 数と同数。2〜5 flavor 程度を想定しており、クエリのコストは無視できる

## 8. `namespace_resource_quotas` テーブル

各 user namespace の ResourceQuota 使用状況を記録する。Watcher が K8s API から ResourceQuota を定期取得し、UPSERT で更新する。取得間隔は `RESOURCE_QUOTA_SYNC_INTERVAL_SEC`（デフォルト 10 秒）で、`node_resources` の同期とは独立している。Dispatcher が dispatch 前に残リソースを確認し、不足時はジョブを QUEUED に留めるために使用する。

```sql
CREATE TABLE namespace_resource_quotas (
    namespace            TEXT PRIMARY KEY,
    hard_cpu_millicores  INTEGER NOT NULL,
    hard_memory_mib      INTEGER NOT NULL,
    hard_gpu             INTEGER NOT NULL DEFAULT 0,
    hard_count           INTEGER,              -- count/jobs.batch の hard 値。NULL = 制限なし
    used_cpu_millicores  INTEGER NOT NULL,
    used_memory_mib      INTEGER NOT NULL,
    used_gpu             INTEGER NOT NULL DEFAULT 0,
    used_count           INTEGER,              -- count/jobs.batch の used 値。NULL = 制限なし
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

`hard_*` は `spec.hard` の値、`used_*` は `status.used` の値をパース済み数値で保存する。CPU はミリコア、メモリは MiB、GPU は個数。`node_resources` と同じく数値で保存する理由は、Dispatcher が Python 側で残リソース（hard - used）を算出し、ジョブのリソース要求と比較するためである。

`hard_count` / `used_count` は `count/jobs.batch` ResourceQuota の値を格納する。ResourceQuota に `count/jobs.batch` が設定されていない場合は両カラムとも `NULL` とし、Dispatcher は Job 数制限なしとして扱う。CPU/memory/GPU が未設定時に `0` を格納するのとは異なり、`count/jobs.batch` は ResourceQuota で任意設定であるため `NULL` で「未設定」を明示する。

### 8.1 同期処理

Watcher が K8s API から `USER_NAMESPACE_LABEL` ラベルを持つ全ユーザー namespace を取得する。ResourceQuota は、全 namespace 分を 1 回の list で取得し、ユーザー namespace のものだけを UPSERT する。ジョブの有無に関わらず全ユーザー namespace を追跡対象とする（JupyterHub 等の User Pod によるリソース消費をジョブ投入前から把握するため）。ユーザー namespace でなくなった namespace の行は DELETE する。

```sql
-- UPSERT（namespace ごと）
INSERT INTO namespace_resource_quotas
(namespace, hard_cpu_millicores, hard_memory_mib, hard_gpu, hard_count,
 used_cpu_millicores, used_memory_mib, used_gpu, used_count, updated_at)
VALUES (:ns, :h_cpu, :h_mem, :h_gpu, :h_count, :u_cpu, :u_mem, :u_gpu, :u_count, NOW())
ON CONFLICT (namespace) DO UPDATE SET
    hard_cpu_millicores = :h_cpu, hard_memory_mib = :h_mem, hard_gpu = :h_gpu,
    hard_count = :h_count,
    used_cpu_millicores = :u_cpu, used_memory_mib = :u_mem, used_gpu = :u_gpu,
    used_count = :u_count,
    updated_at = NOW();

-- active でなくなった namespace の削除
DELETE FROM namespace_resource_quotas WHERE namespace NOT IN (:active_namespaces);
```

ResourceQuota が存在しないユーザー namespace（list の結果に含まれない場合）は行を DELETE する。これにより Dispatcher はその namespace を制限なしとして扱う。K8s API のエラーで namespace または ResourceQuota の一覧を取得できない場合は、全 namespace の既存データを保持し、次回の同期で再試行する。数値に変換できない値や `INTEGER` に収まらない値がある namespace も、その行だけを更新せずに残す（[watcher.md](watcher.md) §1.3 参照）。

GPU の値は `RESOURCE_FLAVORS` 設定（[resources.md](resources.md) 参照）の各 flavor 定義の `gpu_resource_name` を使用して ResourceQuota から `requests.{gpu_resource_name}` を取得する。複数の GPU リソース名が設定されている場合は、最初に見つかった非ゼロの値を使用する。

`count/jobs.batch` は `spec.hard` から直接取得する。`spec.hard` に `count/jobs.batch` が含まれている場合は `hard_count` に整数値を、`status.used` から `used_count` に整数値を格納する。`spec.hard` に含まれていない場合は両カラムとも `NULL` を格納する。

### 8.2 参照パターン

**Dispatcher（ResourceQuota プレチェック）**: dispatch 候補の namespace に対して残リソースを取得し、ジョブのリソース要求と比較する。

```sql
SELECT namespace, hard_cpu_millicores, hard_memory_mib, hard_gpu,
       used_cpu_millicores, used_memory_mib, used_gpu,
       hard_count, used_count
FROM namespace_resource_quotas
WHERE namespace IN (:candidate_namespaces);
```

テーブルに行がない namespace は ResourceQuota が存在しないか Watcher が未同期であり、制限なしとして dispatch する。

**Usage API（ResourceQuota 表示）**: `GET /v1/usage` で自 namespace の ResourceQuota 使用状況を返す。

```sql
SELECT hard_cpu_millicores, hard_memory_mib, hard_gpu, hard_count,
       used_cpu_millicores, used_memory_mib, used_gpu, used_count
FROM namespace_resource_quotas
WHERE namespace = :namespace;
```

行がない場合はレスポンスの `resource_quota` を `null` とする。

**cjobctl（管理者向け ResourceQuota 一覧）**: `cjobctl usage quota` で全ユーザー namespace の ResourceQuota 使用状況を一覧表示する。K8s API からユーザー namespace 一覧を取得し、DB と突き合わせる。

```sql
SELECT namespace, hard_cpu_millicores, hard_memory_mib, hard_gpu,
       used_cpu_millicores, used_memory_mib, used_gpu, updated_at,
       hard_count, used_count
FROM namespace_resource_quotas
ORDER BY namespace;
```

DB に行がない namespace は ResourceQuota 未設定として `-` 表示する。

### 8.3 設計判断

- **数値パース済み保存**: `node_resources` と同じ理由。Dispatcher が Python 側で hard - used の残リソースを算出し、ジョブの `cpu_millicores` / `memory_mib` / `gpu` と比較する
- **hard/used 両方を保持**: remaining（hard - used）だけでなく元の値を保持することで、cjobctl での表示やデバッグ時に使用状況を確認できる
- **行なし = 制限なし**: ResourceQuota が存在しない namespace や Watcher 未同期時はテーブルが空となる。Dispatcher はこれらの namespace に対して制限なしとして dispatch する。`node_resources` / `flavor_quotas` のフォールバックパターンと一貫する
- **行数の見積もり**: active な namespace 数と同数。20 namespace 程度を想定しており、クエリのコストは無視できる

## 9. 状態遷移

```text
QUEUED
  ├─ HELD（ユーザーが保留 → Dispatcher がスキップ。release で QUEUED に戻る）
  │    ├─ QUEUED（ユーザーが release で保留解除）
  │    └─ CANCELLED（ユーザーがキャンセル）
  ├─ CANCELLED（ユーザーがキャンセル → Dispatcher が次回スキャン時にスキップ）
  └─ DISPATCHING（Dispatcher が DB スキャンで選択し DISPATCHING に更新した時点）
       ├─ CANCELLED（ユーザーがキャンセル → CAS 前ならスキップ、CAS 後なら Watcher が K8s Job 削除）
       ├─ DISPATCHED（Kubernetes Job 作成成功）
       │    ├─ CANCELLED（ユーザーがキャンセル → Watcher が K8s Job を削除）
       │    ├─ QUEUED（滞留ガード：Watcher が配置不能を検知し K8s Job 削除後に retry_after バックオフ付きで差し戻し）
       │    ├─ FAILED（滞留ガード：Watcher がコンテナの起動に失敗し続けるジョブを検知し K8s Job 削除後に遷移）
       │    ├─ FAILED（イメージ pull 失敗：Watcher がイメージを取得できない Pod を検知し K8s Job 削除後に遷移）
       │    ├─ SUCCEEDED / FAILED（RUNNING を観測する前に K8s Job が完了・失敗した場合）
       │    ├─ FAILED（K8s Job 消失：TTL による自動削除や手動削除で K8s Job が存在しない場合）
       │    └─ RUNNING（Watcher が Pod 実行中、または sweep の実行済みタスクの終了を検知）
       │         ├─ SUCCEEDED
       │         ├─ FAILED（ジョブの失敗・制限時間超過・K8s Job 消失）
       │         └─ CANCELLED（ユーザーがキャンセル → Watcher が K8s Job を削除）
       ├─ QUEUED（再試行時：Dispatcher 再起動・K8s 一時障害・ResourceQuota race 後の retry_after 差し戻し）
       └─ FAILED（バリデーションエラー・最大 retry 超過）
CANCELLED（QUEUED / HELD / DISPATCHING / DISPATCHED / RUNNING の任意タイミングでユーザーがキャンセル）
CANCELLED / SUCCEEDED / FAILED
  └─ DELETING（POST /v1/reset 受付後、これら3状態から一括で遷移する・Watcher による K8s Job 削除と DB クリーンアップ待ち）
       └─ （削除完了後、Watcher が DB レコードを削除・カウンターをリセット）
```
