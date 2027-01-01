# Dispatcher 設計

## 1. スケジューリング設計

### 1.1 スケジューリング方針

Dispatcher は PostgreSQL を定期的にスキャンし、以下の基準で dispatch するジョブを選択する。

1. **budget に余裕のある (namespace, flavor) のみ対象とする**（同一 (namespace, flavor) の DISPATCHING + DISPATCHED + RUNNING < dispatch_limit）
2. **対象 namespace の QUEUED ジョブを `created_at` 昇順で取得する**
3. **1サイクルあたりの取得数を `DISPATCH_BATCH_SIZE`（デフォルト 50）で固定する**
4. **namespace 間を公平にラウンドロビンする**（各 namespace から `DISPATCH_ROUND_SIZE` 件ずつ交互に取得）
5. **累計リソース消費量の dominant share が小さい namespace を優先する**（DRF による公平性）

この方式により：
- budget を使い切ったユーザーのジョブが他ユーザーをブロックしない
- 同一ユーザーの投入順（`created_at` 昇順）は常に保証される
- 複数ユーザーが同時に QUEUED 状態でも公平に処理される
- `DISPATCH_ROUND_SIZE` の設定により、ラウンドロビンによる均等配分から DRF による消費量ベースの優先制御まで調整できる（§1.2 調整指針参照）
- 1サイクルあたりの dispatch 数が固定されるため K8s API への負荷が予測可能になる

**Fair sharing（DRF）：** namespace ごとの直近 `FAIR_SHARE_WINDOW_DAYS` 日分のリソース消費量（[database.md](database.md) §5 の `namespace_daily_usage` テーブル）を参照し、Dominant Resource Fairness（DRF）に基づいて dispatch 優先度を決定する。flavor ごとに各リソース（CPU・メモリ・GPU）をその flavor の容量で正規化して最大値（dominant share）を求め、全 flavor で合算した値を namespace の weight（[database.md](database.md) §4）で割った値が小さい namespace を優先的に dispatch する。これにより、リソースを多く消費した namespace の優先度が下がり、消費の少ない namespace にリソースが行き渡る。weight が大きい namespace はより多くのリソースを消費するまで優先され続ける。日別の消費量をスライディングウィンドウで集計するため、一括リセットの断崖が生じない。

**Flavor DRF weight：** DRF スコアは flavor ごとに dominant share を計算し、`flavor_quotas` テーブルの `drf_weight`（[database.md](database.md) §7）を乗じてから全 flavor で合算する。これにより、flavor ごとのリソースの「価値」の違いを正確に反映する。GPU など貴重なリソースに大きい weight（例: 2.0）、低スペック flavor に小さい weight（例: 0.5）を設定することで、高価値 flavor の逼迫がスコアに適切に反映される。デフォルトは 1.0（全 flavor 均一）。`cjobctl cluster set-drf-weight` で設定する。

```
dominant_share = Σ_f ( GREATEST(consumed_cpu_f / capacity_cpu_f,
                                consumed_mem_f / capacity_mem_f,
                                consumed_gpu_f / capacity_gpu_f) × drf_weight_f )
```

この方式により、小さい flavor のリソース消費が大きい flavor の容量に希釈されることなく、flavor 単位の資源逼迫が DRF スコアに正確に反映される。

DRF 正規化に使用する flavor ごとの容量は、`node_resources` テーブル（[database.md](database.md) §6）の allocatable 合計と `flavor_quotas` テーブル（[database.md](database.md) §7）の nominalQuota の小さい方を取る（weight は乗じない。weight は dominant share 計算後に乗じる）。Watcher がノードの `allocatable` と ClusterQueue の nominalQuota を定期的に同期するため、ノードの追加・撤去や quota 変更が自動的に反映される。`flavor_quotas` テーブルが空の場合（Watcher 未同期時）は `node_resources` の allocatable 合計をそのまま使用し（weight 1.0 扱い）、nominalQuota を数値に変換できない flavor も allocatable 合計をそのまま使用し（weight は設定値。[resources.md](resources.md) §3 参照）、`node_resources` テーブルも空の場合は DRF ソートを無効化して namespace 名順にフォールバックする。

**消費量データの保持：** `namespace_daily_usage` の古い行の削除は `USAGE_RETENTION_DAYS`（デフォルト 7）で制御する。DRF 計算ウィンドウ（`FAIR_SHARE_WINDOW_DAYS`）とは別のキーで設定するため、将来 DRF 以外の用途で消費量データを参照する場合に、より長い期間のデータを保持できる。ただし、両キーとも 1 以上であることと、`USAGE_RETENTION_DAYS >= FAIR_SHARE_WINDOW_DAYS` が必須である（[resources.md](resources.md) §2 参照）。

### 1.2 DB スキャンのクエリ方針

```sql
-- flavor_caps CTE: Python 側で算出した flavor ごとの容量と weight を VALUES 句で注入
WITH flavor_caps(flavor, cap_cpu, cap_mem, cap_gpu, w) AS (
  VALUES (:f_0::TEXT, :cpu_0::FLOAT, :mem_0::FLOAT, :gpu_0::FLOAT, :w_0::FLOAT),
         (:f_1::TEXT, :cpu_1::FLOAT, :mem_1::FLOAT, :gpu_1::FLOAT, :w_1::FLOAT)
         -- ... flavor 数分のパラメータ行
),
-- active CTE: (namespace, flavor) ごとの active ジョブ数を集計（budget 制御用）
active AS (
  SELECT namespace, flavor, COUNT(*) AS active_count
  FROM jobs
  WHERE status IN ('DISPATCHING', 'DISPATCHED', 'RUNNING')
  GROUP BY namespace, flavor
),
-- queued CTE: QUEUED ジョブに namespace 内の投入順（rn）と (namespace, flavor) 内の投入順（flavor_rn）を付与
queued AS (
  SELECT *,
    ROW_NUMBER() OVER (PARTITION BY namespace ORDER BY created_at ASC) AS rn,
    ROW_NUMBER() OVER (PARTITION BY namespace, flavor ORDER BY created_at ASC) AS flavor_rn
  FROM jobs
  WHERE status = 'QUEUED'            -- HELD ジョブはディスパッチ対象外
    AND (retry_after IS NULL OR retry_after <= NOW())
),
-- usage CTE: 直近 N 日のウィンドウ集計（flavor ごとに分離、drf_weight 乗算なし）
usage AS (
  SELECT u.namespace, u.flavor,
    SUM(u.cpu_millicores_seconds) AS cpu_ms,
    SUM(u.memory_mib_seconds) AS mem_ms,
    SUM(u.gpu_seconds) AS gpu_s
  FROM namespace_daily_usage u
  WHERE u.usage_date > CURRENT_DATE - :window_days
  GROUP BY u.namespace, u.flavor
),
-- in_flight CTE: DISPATCHING/DISPATCHED ジョブの予測消費量を集計（flavor ごとに分離、drf_weight 乗算なし）
in_flight AS (
  SELECT j.namespace, j.flavor,
    SUM(j.time_limit_seconds * j.cpu_millicores
        * CASE WHEN j.completions IS NOT NULL THEN j.parallelism ELSE 1 END
    ) AS cpu_ms,
    SUM(j.time_limit_seconds * j.memory_mib
        * CASE WHEN j.completions IS NOT NULL THEN j.parallelism ELSE 1 END
    ) AS mem_ms,
    SUM(j.time_limit_seconds * j.gpu
        * CASE WHEN j.completions IS NOT NULL THEN j.parallelism ELSE 1 END
    ) AS gpu_s
  FROM jobs j
  WHERE j.status IN ('DISPATCHING', 'DISPATCHED')
  GROUP BY j.namespace, j.flavor
),
-- drf_scores CTE: flavor ごとに dominant share を計算し、weight を乗じて namespace ごとに合算
drf_scores AS (
  SELECT nfc.namespace,
    SUM(
      GREATEST(
        nfc.total_cpu / NULLIF(fc.cap_cpu, 0),
        nfc.total_mem / NULLIF(fc.cap_mem, 0),
        nfc.total_gpu / NULLIF(fc.cap_gpu, 0)
      ) * fc.w
    ) AS drf_score
  FROM (
    SELECT COALESCE(u.namespace, inf.namespace) AS namespace,
           COALESCE(u.flavor, inf.flavor) AS flavor,
           COALESCE(u.cpu_ms, 0) + COALESCE(inf.cpu_ms, 0) AS total_cpu,
           COALESCE(u.mem_ms, 0) + COALESCE(inf.mem_ms, 0) AS total_mem,
           COALESCE(u.gpu_s, 0) + COALESCE(inf.gpu_s, 0) AS total_gpu
    FROM usage u
    FULL OUTER JOIN in_flight inf ON u.namespace = inf.namespace AND u.flavor = inf.flavor
  ) nfc
  JOIN flavor_caps fc ON nfc.flavor = fc.flavor
  GROUP BY nfc.namespace
)
SELECT q.* FROM queued q
  LEFT JOIN active a ON q.namespace = a.namespace AND q.flavor = a.flavor
  LEFT JOIN drf_scores d ON q.namespace = d.namespace
  LEFT JOIN namespace_weights w ON q.namespace = w.namespace
WHERE COALESCE(a.active_count, 0) < :dispatch_limit              -- budget に余裕がある (namespace, flavor) のみ
  AND q.flavor_rn <= :dispatch_limit - COALESCE(a.active_count, 0)  -- 残り budget 分だけ取得（flavor 単位）
  AND COALESCE(w.weight, 1) > 0                                   -- weight=0 の namespace は dispatch 対象外
ORDER BY CEIL(q.rn * 1.0 / :round_size) ASC,  -- ラウンドロビン（各 namespace から round_size 件ずつ交互）
         COALESCE(d.drf_score, 0)              -- DRF: flavor 単位 dominant share の重み付き合算
           / COALESCE(w.weight, 1)             -- namespace weight で割る
           ASC NULLS FIRST,                    -- 消費量レコードなし(NULL)の namespace が最優先
         q.namespace ASC,                      -- 同率の場合は namespace 名で決定的に順序付け
         q.rn ASC                              -- 同じ namespace の中では投入順
LIMIT :fetch_limit;                            -- 候補を余剰取得（DISPATCH_BATCH_SIZE × DISPATCH_FETCH_MULTIPLIER）
```

このクエリは `idx_jobs_namespace_status` インデックスにより効率化される。`flavor_caps` CTE は Python 側で `_fetch_flavor_caps()` により算出した per-flavor 容量を VALUES 句のバインドパラメータとして注入する（flavor 数分の行を動的に構築）。`usage` CTE と `in_flight` CTE は (namespace, flavor) 単位で集計し、`drf_weight` の乗算は行わない（weight は `drf_scores` CTE 内で GREATEST 計算後に適用する）。`drf_scores` CTE は `usage` と `in_flight` を FULL OUTER JOIN で統合し、`flavor_caps` と JOIN して flavor ごとの dominant share を求め、`w` を乗じて namespace ごとに SUM する。消費データの行数は 20 namespace × 7 日 × 3 flavor = 420 行程度であり、FULL OUTER JOIN と GREATEST の追加コストは無視できる。

**budget の flavor 分離：** `active` CTE は `(namespace, flavor)` 単位で active ジョブ数を集計し、`queued` CTE には namespace 単位の `rn` に加えて `(namespace, flavor)` 単位の `flavor_rn` を付与する。`active` との JOIN は `(namespace, flavor)` でマッチし、WHERE 句の budget 条件には `flavor_rn` を使用する。これにより、ある flavor の active ジョブが budget を占有しても、同じ namespace の別 flavor のジョブは独立した budget で dispatch される。ラウンドロビン用の `rn` は namespace 単位のままであり、flavor 数が多い namespace がラウンドロビン枠を多く占有する問題は発生しない。

**ラウンドロビンの仕組み：** `ROW_NUMBER()` を QUEUED ジョブのみに振り、`CEIL(rn / round_size)` でグループ化することで、各 namespace から `DISPATCH_ROUND_SIZE` 件ずつ交互に取得する。`rn` は namespace 単位の連番であり、flavor ごとの分離は budget 条件（`flavor_rn`）のみで行う。デフォルト（`round_size = 1`）では各 namespace から 1 件ずつ交互に並び、`round_size = 5` なら 5 件ずつまとめて並ぶ。1 サイクルあたりの dispatch 数は後段のフィルタ通過後に `DISPATCH_BATCH_SIZE` 件へ絞り込まれる（後述の「候補の余剰取得」参照）。

**候補の余剰取得：** SQL の `LIMIT` は `DISPATCH_BATCH_SIZE × DISPATCH_FETCH_MULTIPLIER`（デフォルト 50 × 10 = 500）で取得する。取得した候補は §2.4 の隙間充填フィルタと §2.5 の ResourceQuota プレチェックを通過した後、Python 側で先頭 `DISPATCH_BATCH_SIZE` 件に絞り込んで dispatch する。余剰取得は、DRF 優先で取得される namespace のジョブが全滅（現在の残リソースで実行不可能）した場合に、後続の他 namespace の候補が dispatch されるようにするためである。これにより、リソースに空きがあるにもかかわらず 0 dispatch が継続して均衡が進まない事象を防ぐ。倍率は namespace 数・ジョブサイズの分布に応じて調整できる。候補数は WHERE 句の `q.flavor_rn <= :dispatch_limit - active_count` により `namespace数 × flavor数 × DISPATCH_BUDGET_PER_NAMESPACE` が上限となるため無制限にはならず、DB → Dispatcher のネットワーク転送量と Python 側のフィルタ iteration 回数のみが増加する。

**公平性の保証（DRF）：** flavor ごとに独立して dominant share を計算し、`drf_weight` を乗じてから全 flavor で合算する。具体的には、`usage` CTE と `in_flight` CTE の消費量を FULL OUTER JOIN で (namespace, flavor) 単位に統合し、`flavor_caps` CTE の容量で正規化して `GREATEST` で dominant share を求め、`w`（drf_weight）を乗じて namespace ごとに `SUM` する。この合算値を namespace の weight（`namespace_weights` テーブル、デフォルト 1）で割ってソートする。flavor ごとの容量は `node_resources` テーブルの allocatable 合計と `flavor_quotas` テーブルの nominalQuota の小さい方を取る（[database.md](database.md) §6.2・§7.2 参照）。この方式により、小さい flavor のリソース逼迫が大きい flavor の容量に希釈されることなく、flavor 単位の資源使用状況が正確にスコアに反映される。`namespace_daily_usage` にレコードがない namespace は消費量 0 として扱われ（`COALESCE` + `NULLS FIRST`）、最優先で dispatch される。`node_resources` テーブルが空の場合は DRF ソートを無効化し、namespace 名順にフォールバックする。

**容量が 0 のリソースの扱い：** GPU を持たない flavor や、nominalQuota を `0` にした flavor では、容量が 0 のリソースを DRF の計算から除外する。全 flavor のスコアを 1 つのクエリで計算するため、0 で割ると全 flavor の dispatch が止まる。`NULLIF` によりそのリソースの項が NULL となり、`GREATEST` は NULL の引数を無視する。CPU・メモリ・GPU の容量がすべて 0 の flavor は、dominant share 自体が NULL となって `SUM` で無視されるため、その flavor の消費量はスコアに影響しない。

CPU またはメモリの nominalQuota を `0` にした flavor の QUEUED ジョブも、候補からは除外しない。dispatch しても Kueue に admit されず、滞留ガード（[watcher.md](watcher.md) §3 ステップ 10）による差し戻しを繰り返すが、他の flavor の dispatch は続き、nominalQuota を戻せばこれらのジョブも実行されるため、専用の判定は設けない。

**in-flight CTE による予測消費量の反映：** DISPATCHING/DISPATCHED ジョブの現在の実行は `namespace_daily_usage` に未記録（Watcher が RUNNING 遷移時に記録するため）であるが、in_flight CTE により `time_limit_seconds × リソース量` の予測消費量が (namespace, flavor) 単位で DRF スコアに加算される。RUNNING に遷移したジョブは `namespace_daily_usage` に記録済みであり、かつ `status IN ('DISPATCHING', 'DISPATCHED')` の条件から除外されるため、二重計上は発生しない。PostgreSQL の MVCC（スナップショット分離）により、同一トランザクション内でのステータス遷移の一貫性が保証される。in_flight CTE は `jobs.cpu_millicores` / `jobs.memory_mib` カラム（Submit API が `parse_cpu_millicores()` / `parse_memory_mib()` で設定する数値カラム）を使用する（[database.md](database.md) §1 参照）。`drf_weight` は in_flight CTE 内では乗じず、`drf_scores` CTE 内で `GREATEST` 計算後に適用する。

**古い行の削除：** `fetch_dispatchable_jobs()` の実行前に、保持期間（`USAGE_RETENTION_DAYS`）外の古い行を削除する（[database.md](database.md) §5.4 参照）。

**`DISPATCH_ROUND_SIZE` の調整指針：** `DISPATCH_ROUND_SIZE` はラウンドロビン（primary sort）と DRF（secondary sort）のバランスを制御する。クエリの `ORDER BY` は以下の優先度で並べ替える。

1. `CEIL(rn / round_size)` — ラウンドロビングループ
2. DRF dominant share / weight — グループ内の namespace 優先度
3. namespace 名 — 同率タイブレイク
4. `rn` — 同じ namespace の中の投入順。`round_size` が 2 以上の場合も、候補を投入順に並べる。§2.6.7 の保護は、この順序を前提とする

DRF が dispatch 結果を実質的に変えるのは、1 つのラウンドロビングループ内のジョブ数が `DISPATCH_BATCH_SIZE` を超え、`DISPATCH_BATCH_SIZE` への切り詰めが発生するときである。`round_size` が小さいと各グループの件数が少なくなり、DRF は順序の調整にとどまる。`round_size` が大きいと各グループの件数が多くなり、DRF が dispatch 枠の配分自体を左右する。

| 設定 | 挙動 | 特性 |
|---|---|---|
| `round_size = 1`（デフォルト） | 各 namespace から 1 件ずつ交互に取得。DRF はグループ内の順序のみ決定 | namespace 数が `DISPATCH_BATCH_SIZE` 以下の場合、全 namespace が均等に dispatch される。DRF の影響は namespace 数が `DISPATCH_BATCH_SIZE` を超えた場合にのみ現れる |
| `round_size = DISPATCH_BUDGET_PER_NAMESPACE` | 各 namespace の budget 内の全ジョブが同一グループに入り、DRF が namespace 間の配分を完全に決定 | リソース消費量の少ない namespace が優先的に dispatch され、消費量の多い namespace の dispatch が抑制される。dispatch が進むたびに in_flight CTE が更新され、特定 namespace への集中は数サイクル（数十秒）で均衡に戻る。DRF 優先の namespace のジョブがフィルタで全滅しても、候補の余剰取得により他 namespace の dispatch が継続するため、0 dispatch による均衡停止は発生しない |

中間値は `DISPATCH_BATCH_SIZE mod (namespace 数 × round_size)` の剰余に依存して DRF の影響度が変動し、namespace 数の増減で挙動が不安定になるため推奨しない。DRF による消費量ベースの優先制御を意図する場合は `round_size = DISPATCH_BUDGET_PER_NAMESPACE` を設定する。DRF を使用せずラウンドロビンのみで運用する場合はデフォルトの `round_size = 1` を維持する。

### 1.3 再試行の管理

K8s API 一時障害時の再試行は `jobs.retry_after` タイムスタンプで管理する。
RabbitMQ の DLQ・TTL は不要。

```sql
-- 一時障害時: retry_after を設定して QUEUED に戻す
-- AND status = 'DISPATCHING' により CANCELLED を上書きしない
UPDATE jobs
SET retry_count = retry_count + 1,
    retry_after = NOW() + INTERVAL '30 seconds',  -- DISPATCH_RETRY_INTERVAL_SEC 秒後
    status = 'QUEUED'
WHERE namespace = :namespace
  AND job_id    = :job_id
  AND status    = 'DISPATCHING';   -- CANCELLED を上書きしない
```

`retry_after IS NULL OR retry_after <= NOW()` の条件で次回スキャン時に自動的に再試行される。

## 2. Dispatcher 詳細設計

### 2.1 役割

Dispatcher は PostgreSQL をスキャンして QUEUED ジョブを選択し、Kubernetes Job を作成する。

- DB を定期スキャンして dispatch 対象ジョブを選択する
- namespace 間の公平なスケジューリングを行う
- dispatch budget を確認して K8s Job を作成する
- 成功・失敗時に DB 状態を更新する
- 起動時の DISPATCHING 状態リセット

Dispatcher のメインループは、各ジョブの dispatch 後と各スキャンサイクル完了時に `/tmp/liveness` ファイルをタッチする。Kubernetes の Liveness probe がこのファイルの最終更新時刻を確認し、ループ停止を検知して再起動できるようにする（[deployment.md](../deployment.md) §13.4 参照）。

ジョブごとにタッチするため、1 サイクルで dispatch する件数（`DISPATCH_BATCH_SIZE`）は probe のしきい値に影響しない。タッチの間隔が最も長くなるのは、サイクル完了から次のサイクルの最初のジョブを dispatch し終えるまで（`DISPATCH_BUDGET_CHECK_INTERVAL_SEC` の待機 + 候補の取得とフィルタ + dispatch 1 件）である。このため `DISPATCH_BUDGET_CHECK_INTERVAL_SEC` は probe のしきい値（120 秒）より十分に短く設定する。

```text
dispatch_budget(namespace, flavor) = dispatch_limit - active_jobs_in_db(namespace, flavor)

dispatch_limit   = 32 （ConfigMap: DISPATCH_BUDGET_PER_NAMESPACE で設定、flavor ごとに適用）
batch_size       = 50 （ConfigMap: DISPATCH_BATCH_SIZE で設定）
fetch_multiplier = 10 （ConfigMap: DISPATCH_FETCH_MULTIPLIER で設定）

active_jobs_in_db(namespace, flavor) は PostgreSQL から (namespace, flavor) 単位で取得する。
K8s API は参照しない。

対象ステータス:
  - DISPATCHING（Dispatcher が処理中）
  - DISPATCHED（K8s Job 作成済み・Kueue 待ち）
  - RUNNING（Pod 実行中）
```

**DB ベースを採用する理由：**

- Dispatcher が budget 計算のたびに K8s API を叩くと、K8s API の障害が Dispatcher 全体に波及するリスクがある
- Dispatcher 自身が DISPATCHING に更新してから Job を作るため、自分が投入したジョブは必ず DB に反映される
- Watcher の同期遅延により DB の状態が実態と数件ズレる場合があるが、研究計算の実行時間（数分〜数時間）に対して数秒〜10秒のズレは実用上無視できる
- ズレの方向は常に budget の過小評価（控えめに投入）であり、過大評価（投入しすぎ）にはならない

DB クエリは `idx_jobs_namespace_status` インデックスにより効率化される。

### 2.2 再試行ポリシー

失敗シナリオごとに対処を分ける。

| シナリオ | 対処 | 再試行間隔 | 上限 |
|---|---|---|---|
| K8s API 一時障害 | `retry_after` を設定して `QUEUED` に戻す | `DISPATCH_RETRY_INTERVAL_SEC` 秒後 | 初回を含めて `DISPATCH_MAX_RETRIES` 回の試行 |
| ResourceQuota race（`DEFERRED`、§2.5 参照） | `retry_after` を設定して `QUEUED` に戻す（`retry_count` は増やさない） | `RESOURCE_QUOTA_SYNC_INTERVAL_SEC × 2` 秒後 | なし（ResourceQuota の空きが回復するまで） |
| dispatch budget 不足 | 次回スキャンで再評価（自然に再試行） | `DISPATCH_BUDGET_CHECK_INTERVAL_SEC` 秒ごと | なし（budget 回復まで） |
| バリデーションエラー | 即 FAILED | なし | なし |
| 永続的 K8s エラー | 即 FAILED | なし | なし |

#### K8s API 一時障害の処理

```python
# ※ 概念説明のための擬似コードである。

except TemporaryK8sError:
    # 現在の retry_count を取得して上限チェック（アトミック UPDATE の前に判断）
    # これにより FAILED 遷移が先行し、QUEUED を経由しなくなる
    current_count = db.get_retry_count(namespace, job_id)
    if current_count + 1 >= max_retries:
        # AND status='DISPATCHING' 条件により CANCELLED を上書きしない
        updated_rows = db.update_status(
            namespace, job_id, "FAILED",
            error="max retries exceeded", condition_status="DISPATCHING"
        )
        # updated_rows == 0 は cancel API が CANCELLED に更新済みのためスキップ
        return
    # 上限内なら retry_count・retry_after・status をアトミックに更新する（§1.3 参照）
    # AND status='DISPATCHING' 条件により CANCELLED を上書きしない
    updated_rows = db.increment_retry_and_set_queued(
        namespace, job_id,
        retry_after=now + int(os.environ["DISPATCH_RETRY_INTERVAL_SEC"])
    )
    if updated_rows == 0:
        return   # cancel API が CANCELLED に更新済み → スキップ
    db.record_event(namespace, job_id, "RETRY")   # payload_json は {}（database.md §3.1 参照）
```

`retry_after <= NOW()` になった時点で次回スキャン時に自動的に再 dispatch 対象となる。

### 2.3 dispatch ループ

```python
# ※ 概念説明のための擬似コードである。

class Dispatcher:
    def __init__(self):
        self.check_interval = int(os.environ["DISPATCH_BUDGET_CHECK_INTERVAL_SEC"])
        self.batch_size = int(os.environ["DISPATCH_BATCH_SIZE"])
        self.fetch_multiplier = int(os.environ["DISPATCH_FETCH_MULTIPLIER"])
        self.node_waits = NodeWaitTracker()   # §2.6.7 の待ち時間の記録

    def run(self):
        while True:
            # QUEUED でなくなったジョブの待ち時間の記録を消す（§2.6.7）
            self.node_waits.prune(session)
            # §1.2 のクエリ（期間リセット → ラウンドロビン・DRF 優先・LIMIT fetch_limit で余剰取得）
            candidates = db.fetch_dispatchable_jobs()
            # §2.4 の隙間充填フィルタ（滞留ジョブがある namespace の候補を制限）
            candidates = apply_gap_filling(session, candidates, settings)
            # §2.5 の ResourceQuota プレチェック（namespace の残リソースで候補を制限）
            candidates = filter_by_resource_quota(session, candidates)
            # §2.6 の per-node bin-packing プレチェック（どのノードにも配置できない候補を制限）
            candidates = filter_by_node_capacity(session, candidates, settings, self.node_waits)
            # フィルタ通過後の先頭 DISPATCH_BATCH_SIZE 件に絞り込む（1サイクルの dispatch 数上限）
            candidates = candidates[:self.batch_size]
            # 行が処理中に削除されても参照できるように、キーだけを先に取り出す
            keys = [(job.namespace, job.job_id) for job in candidates]
            for namespace, job_id in keys:
                self.dispatch(namespace, job_id)
                touch("/tmp/liveness")   # §2.1 参照
            touch("/tmp/liveness")
            time.sleep(self.check_interval)

    def dispatch(self, namespace, job_id):
        # WHERE status='QUEUED' 条件付き UPDATE で CAS（Compare And Swap）
        # スキャン後・UPDATE 前に cancel API が CANCELLED に更新していた場合や、
        # 続けて delete API が行を削除していた場合は、
        # WHERE status='QUEUED' にマッチしないため updated_rows=0 となりスキップできる
        updated_rows = db.execute("""
            UPDATE jobs SET status = 'DISPATCHING'
            WHERE namespace = :namespace
              AND job_id    = :job_id
              AND status    = 'QUEUED'
        """, namespace=namespace, job_id=job_id)

        if updated_rows == 0:
            return   # スキップ

        # CAS をコミットしてから K8s Job を作成する。
        # これにより、create_job() が例外を投げた際の rollback で
        # DISPATCHING が巻き戻らず、後続の mark_failed / increment_retry の
        # WHERE status='DISPATCHING' 条件が正しくマッチする。
        db.commit()

        # DISPATCHING への更新が確定したので続行
        try:
            # K8s Job の作成に使う行を読み込む
            job = db.get_job(namespace, job_id)
            if job is None:
                # CAS のコミット後にキャンセルと削除が行われた → スキップ
                return
            k8s.create_job(job)
            # AND status='DISPATCHING' 条件により CANCELLED を上書きしない
            # updated_rows == 0 の場合は status が CANCELLED のまま維持され、
            # Watcher が次のサイクルで CANCELLED ジョブの K8s Job を削除する（watcher.md §3 Step 5）
            db.update_status(
                namespace, job_id, "DISPATCHED", condition_status="DISPATCHING"
            )
        except TemporaryK8sError:
            # §2.2 の再試行処理
            ...
        except PermanentK8sError:
            # AND status='DISPATCHING' 条件により CANCELLED を上書きしない
            # updated_rows == 0 は cancel API が CANCELLED に更新済みのためスキップ
            db.update_status(
                namespace, job_id, "FAILED", condition_status="DISPATCHING"
            )
        except Exception:
            # build_k8s_job() の ValueError やネットワーク例外等の未捕捉例外でも
            # ジョブを FAILED に遷移させ、DISPATCHING のまま滞留することを防ぐ
            db.update_status(
                namespace, job_id, "FAILED", condition_status="DISPATCHING"
            )
```

**処理中に行が削除された場合:** dispatch は 1 件ずつコミットしながら進むため、後の候補ほど、取得から処理までの間にユーザーがキャンセルと削除（`cjob cancel` → `cjob delete`）を終えている可能性がある。これはユーザーの正常な操作であるため、エラーとして扱わず、そのジョブだけをスキップして残りの候補の dispatch を続ける。

| 行が削除された時点 | 動作 |
|---|---|
| CAS の前 | CAS の更新件数が 0 になり、キャンセルされた場合と同じくスキップする |
| CAS のコミット後、行の読み込み前 | 行がないため、K8s Job を作成せずにスキップする |
| 行の読み込み後 | K8s Job は作成されるが、`DISPATCHED` への更新は 0 件になる。残った K8s Job は Watcher が orphan Job として削除する（[watcher.md](watcher.md) §3 ステップ 7） |

候補の ORM オブジェクトをループ内で参照してはならない。SQLAlchemy はコミットのたびに読み込み済みのオブジェクトを無効にし、次の参照時に行を読み直す。行が削除されていると例外（`ObjectDeletedError`）が発生し、サイクル全体が中断して残りの候補が次のサイクルまで dispatch されない。

### 2.4 隙間充填（Gap Filling）

#### 2.4.1 背景と目的

Kueue の `BestEffortFIFO` は、先頭のジョブが admit できない場合に後続の小さなジョブを先に admit する。`preemption: Never` の制約下では、小さなジョブが継続的に投入される環境でノード丸ごと使うような巨大ジョブが starvation される可能性がある。

この問題に対し、Dispatcher が time_limit を活用して時間方向の隙間充填を行う。空間方向のパッキング（ノード配置）は Kueue の Topology Aware Scheduling（[kueue.md](kueue.md) §1.4）に任せ、Dispatcher は「大きなジョブのためにリソースが空くまで、隙間に収まるジョブだけを dispatch する」制御に専念する。

#### 2.4.2 滞留ジョブの検知

DISPATCHED 状態のまま `GAP_FILLING_STALL_THRESHOLD_SEC`（デフォルト 300 秒 = 5 分）以上経過したジョブ、および DISPATCHED 滞留ガードで差し戻されバックオフ待機中のジョブを「滞留ジョブ」とみなす。

```sql
SELECT namespace, job_id
FROM jobs
WHERE (status = 'DISPATCHED'
       AND dispatched_at <= NOW() - MAKE_INTERVAL(secs => :threshold))
   OR (status = 'QUEUED'
       AND unschedulable_count > 0
       AND retry_after > NOW())
```

滞留ジョブは「Kueue に渡されたがリソース不足で admit されていないジョブ」を意味する。通常のジョブは DISPATCHED から数秒〜数十秒で RUNNING に遷移するため、閾値を超えた場合はリソース不足で待機していると判断できる。

**バックオフ待機中のジョブを含める理由:** Watcher の DISPATCHED 滞留ガード（[watcher.md](watcher.md) §3 ステップ 10）は、`WATCHER_DISPATCH_TIMEOUT_SEC` を超えて DISPATCHED に留まったジョブを K8s Job 削除の上で `QUEUED` に差し戻し、`retry_after` に指数バックオフを設定する。差し戻されたジョブは `status = 'DISPATCHED'` の条件から外れるため、第 1 の条件だけでは滞留の検知が途切れる。その結果、バックオフ待機中は隙間充填が発動せず、同一 `(namespace, flavor)` の小さいジョブが大型ジョブを追い越し続ける（§2.4.1 で対策した starvation の退行）。第 2 の条件により、滞留の実体が続いている間は差し戻し後も隙間充填が継続する。

`unschedulable_count > 0` を条件に含めるのは、`retry_after` が K8s API 一時障害の `RETRY` や ResourceQuota race の `DEFERRED` でも設定されるためである（[database.md](database.md) §1 参照）。これらは数十秒で解消する一時的な差し戻しであり、リソース不足による滞留とは意味が異なるため、隙間充填のトリガーには含めない。

**プレチェックで待っているジョブは含めない:** per-node bin-packing プレチェック（§2.6）で除外されたジョブは dispatch されず、`QUEUED` のまま `unschedulable_count` も 0 であるため、このクエリには該当しない。これらのジョブは、プレチェックの中で保護する（§2.6.7）。

閾値が短すぎると Kueue の通常処理中のジョブも滞留扱いになる。閾値が長すぎると対策の発動が遅れる。5 分はクラスタの通常動作を考慮した保守的な値である。

**滞留のスコープ:** 滞留ジョブの影響は `(namespace, flavor)` 単位に限定する。GPU flavor のジョブが滞留しても、同一 namespace の CPU flavor のジョブの dispatch は制限しない。flavor ごとにリソースプールが独立しているため、ある flavor のリソース不足が他の flavor の dispatch を阻害する理由はない。

**前提:** 本検知はノードのリソース不足（Kueue の ClusterQueue レベル）による滞留を想定している。namespace の ResourceQuota 枠不足による DISPATCHED 滞留は §2.5 の ResourceQuota プレチェックで防止される。ResourceQuota の CPU・メモリ・GPU は ClusterQueue の nominalQuota より緩く設定する運用を前提としており、通常は nominalQuota が先に効く（[resources.md](resources.md) §1 参照）。一方、`count/jobs.batch` は、flavor ごとの dispatch_budget の合計（`DISPATCH_BUDGET_PER_NAMESPACE × flavor 数`）より厳しくなりうる（[resources.md](resources.md) §2 参照）。その分は §2.5 のプレチェックが抑制する。

#### 2.4.3 リソース空き推定

滞留ジョブが検知された場合、時間とリソースの2軸で空き状況を推定する。

##### 時間方向の推定

同一 `(namespace, flavor)` の RUNNING ジョブから「リソースが空くまでの推定残り時間」を計算する。

```sql
SELECT MIN(
  EXTRACT(EPOCH FROM
    (started_at + MAKE_INTERVAL(secs => time_limit_seconds)) - NOW()
  )
) AS min_remaining
FROM jobs
WHERE namespace = :namespace
  AND flavor = :flavor
  AND status = 'RUNNING'
  AND started_at IS NOT NULL
```

同一 `(namespace, flavor)` の全 RUNNING ジョブの最遅終了時刻（started_at + time_limit_seconds）から現在時刻を引き、最小値を T とする。T が負の場合は 0 にクランプする。RUNNING ジョブが存在しない場合は NULL（None）を返す。

T は「少なくともあと T 秒後には、同一 flavor のいずれかの RUNNING ジョブが終了する」ことを意味する。実際にはジョブが time_limit より早く完了する場合が多いため、T は保守的な（長めの）推定となる。

flavor 単位でスコープを限定する理由: CPU ジョブの終了は GPU リソースを解放しないため、異なる flavor の RUNNING ジョブの残り時間を参照すると不合理な時間推定になる。例えば GPU flavor が滞留し RUNNING が CPU ジョブのみ（残り 5 分）の場合、namespace 単位の推定では T = 5 分となり CPU の残り時間で GPU 候補をフィルタしてしまう。flavor 単位の推定では T = None となり時間条件が免除され、リソース条件のみが適用される。

##### リソース方向の推定

ClusterQueue の利用可能リソースを flavor ごとに推定する。

```
available[flavor] = flavor_quotas[flavor] - SUM(RUNNING jobs の resource[flavor])
```

- `flavor_quotas` テーブル（[database.md](database.md) §7 参照）から ClusterQueue の nominalQuota を取得する
- クラスタ全体の RUNNING ジョブを flavor 別に集計し、消費中のリソースを算出する
- DISPATCHED ジョブは集計に含めない。滞留ジョブを含む DISPATCHED ジョブは Kueue に admit されていない可能性があり、ClusterQueue のリソースを消費していないため
- sweep ジョブの場合は `parallelism` 倍のリソースを消費しているものとして計算する
- `flavor_quotas` テーブルに行がない flavor と、nominalQuota を数値に変換できない flavor（[resources.md](resources.md) §3 参照）は制限なしとして扱う

#### 2.4.4 隙間充填ロジック

滞留ジョブが存在する `(namespace, flavor)` について、同一 `(namespace, flavor)` の QUEUED ジョブの dispatch 対象を時間とリソースの両面で制限する。

```
dispatch サイクル:
  1. 通常の fetch_dispatchable_jobs() で候補を取得する
  2. 各 (namespace, flavor) について滞留ジョブの有無を確認する
  3. 滞留が発生していない (namespace, flavor) → 候補をそのまま dispatch
  4. ClusterQueue の利用可能リソースを flavor ごとに推定する
  5. 滞留ジョブが存在する (namespace, flavor) → 同一 (namespace, flavor) の候補をフィルタリング:
     a. 同一 (namespace, flavor) の RUNNING ジョブの最短残り時間 T を計算する
     b. T = None（同一 (namespace, flavor) の RUNNING ジョブなし）→ 時間条件を免除（デッドロック防止）
     c. T が値を持つ場合 → time_limit_seconds ≤ T のジョブのみ通過（時間条件）
     d. 時間条件を通過したジョブに対し、リソース条件を適用:
        - 候補の flavor に対応する利用可能リソースと比較する
        - CPU・メモリ・GPU の全てが利用可能リソース以内であれば通過する
        - sweep ジョブは parallelism 倍のリソースとして計算する
        - 通過したジョブのリソースを利用可能リソースから差し引く（累積追跡）
     e. 両条件を満たさないジョブは dispatch を保留する（次サイクルで再評価）
```

**RUNNING ジョブが存在しない場合**（同一 `(namespace, flavor)` の全ジョブが DISPATCHED で待機中）: T = None となり、時間条件を免除する。リソース条件は引き続き適用する。ClusterQueue に空きがなければ dispatch しても Kueue に admit されないため、リソース条件の維持はデッドロックを悪化させない。ClusterQueue に空きがある場合は dispatch が許可され、ジョブが RUNNING に遷移すれば次のサイクルで T が計算可能になり通常の制御に戻る。

**設計判断: (namespace, flavor) スコープに限定する理由**

滞留ジョブの影響は同一 `(namespace, flavor)` 内のみに適用し、他の namespace や同一 namespace の他 flavor の dispatch は制限しない。理由は以下の通り。

- 他ユーザーの dispatch を制限すると、巨大ジョブを投入したユーザーが他ユーザーの実行を妨げることになり、公平性に反する
- flavor ごとにリソースプール（ClusterQueue の ResourceFlavor）が独立しているため、ある flavor のリソース不足は他の flavor に影響しない
- Kueue の ClusterQueue レベルのリソース管理は Kueue 自身に委ねる
- `(namespace, flavor)` 内であれば、同一ユーザーの同一リソースプールのジョブ同士の調整であり、妥当な制御範囲である

**設計判断: 既存の fetch_dispatchable_jobs を変更せず、後段でフィルタリングする理由**

`fetch_dispatchable_jobs` の SQL クエリを直接変更する方式は、隙間充填ロジックを SQL に組み込む必要があり複雑になる。代わりに、取得した候補リストを Python 側でフィルタリングする方式を採用する。これにより：

- 既存のラウンドロビン・budget 制御ロジックに影響しない
- 隙間充填のオン・オフが設定値で制御可能
- テストが容易（フィルタリング関数を独立してテストできる）

#### 2.4.5 設定値

| 設定 | ConfigMap キー | デフォルト値 | 説明 |
|---|---|---|---|
| 滞留検知閾値 | `GAP_FILLING_STALL_THRESHOLD_SEC` | 300 (5分) | DISPATCHED から経過した秒数がこの値を超えたジョブを滞留とみなす。per-node bin-packing プレチェックで待っているジョブを保護するまでの秒数にも使う（§2.6.7） |
| 隙間充填の有効/無効 | `GAP_FILLING_ENABLED` | true | false にすると隙間充填ロジックをスキップする（従来動作）。§2.6.7 の保護も行わない |

#### 2.4.6 擬似コード

```python
# ※ 概念説明のための擬似コードである。

def apply_gap_filling(
    session: Session,
    candidates: list[Job],
    settings: Settings,
) -> list[Job]:
    """滞留ジョブが存在する (namespace, flavor) の候補をフィルタリングする。"""
    if not settings.GAP_FILLING_ENABLED:
        return candidates

    # 滞留ジョブを (namespace, flavor) ごとに取得
    stalled = fetch_stalled_jobs(session, settings.GAP_FILLING_STALL_THRESHOLD_SEC)
    stalled_keys = {(job.namespace, job.flavor) for job in stalled}

    if not stalled_keys:
        return candidates

    # ClusterQueue の利用可能リソースを flavor ごとに推定
    available = estimate_available_cluster_resources(session, settings)

    # 滞留が発生していない (namespace, flavor) の候補はそのまま通す
    result = [c for c in candidates if (c.namespace, c.flavor) not in stalled_keys]

    # 滞留が発生している (namespace, flavor) の候補はフィルタリング
    for ns, flv in stalled_keys:
        key_candidates = [c for c in candidates if c.namespace == ns and c.flavor == flv]
        if not key_candidates:
            continue

        # 同一 (namespace, flavor) の RUNNING ジョブの最短残り時間を計算
        remaining = estimate_shortest_remaining(session, ns, flv)

        for c in key_candidates:
            # 時間条件: remaining=None（同一 (namespace, flavor) の RUNNING なし）の場合は免除（デッドロック防止）
            if remaining is not None and c.time_limit_seconds > remaining:
                logger.debug(
                    "Gap filling: holding %s/%d (time_limit=%ds > remaining=%ds)",
                    ns, c.job_id, c.time_limit_seconds, remaining,
                )
                continue

            # リソース条件: flavor の利用可能リソースに収まるか
            multiplier = c.parallelism if c.completions is not None else 1
            job_cpu = c.cpu_millicores * multiplier
            job_mem = c.memory_mib * multiplier
            job_gpu = c.gpu * multiplier

            flavor_avail = available.get(c.flavor)
            if flavor_avail is not None:
                if (job_cpu > flavor_avail["cpu"]
                        or job_mem > flavor_avail["mem"]
                        or job_gpu > flavor_avail["gpu"]):
                    logger.debug(
                        "Gap filling: holding %s/%d (resource exceeds available for flavor=%s)",
                        ns, c.job_id, c.flavor,
                    )
                    continue
                # 累積追跡: 通過したジョブのリソースを差し引く
                flavor_avail["cpu"] -= job_cpu
                flavor_avail["mem"] -= job_mem
                flavor_avail["gpu"] -= job_gpu

            result.append(c)

    return result
```

#### 2.4.7 制約と限界

- **時間推定の精度**: DB ベースの推定であり、Kueue/K8s Scheduler が把握する実際のノード空き状況とは乖離する。ジョブが time_limit より早く完了した場合、推定より早くリソースが空くが、Dispatcher は次のサイクルで再評価する。時間推定は同一 `(namespace, flavor)` の RUNNING ジョブのみを参照するため、異なる flavor のジョブ終了は考慮しない（異なる flavor のリソースプールは独立しているため合理的）
- **リソース推定の精度**: RUNNING ジョブのみを集計するため、最近 DISPATCHED されて Kueue に admit 済みだがまだ RUNNING に遷移していないジョブのリソース消費は反映されない。結果として利用可能リソースを若干過大評価する場合がある。DRF スコアでは in-flight CTE により DISPATCHING/DISPATCHED ジョブの予測消費量を加算しているが（§1.2 参照）、隙間充填のリソース推定は ClusterQueue の実消費（RUNNING のみ）に基づくため、同様の補正は行わない。Kueue が最終的な admission を判断するため実害はない
- **ノード配置は考慮しない**: 隙間充填のリソース推定は flavor ごとの合計値で行い、個々のノードの空き状況は考慮しない。合計では収まるが特定ノードに空きがない場合は §2.6 の per-node bin-packing プレチェックでフィルタされる
- **time_limit_seconds が実行時間と大きく乖離する場合**: ユーザーが time_limit を実際の実行時間より大幅に長く設定すると、T の推定が保守的になりすぎて隙間充填の効果が薄れる。ただしこれは制御が保守的な方向（dispatch を控える）にずれるだけで、starvation を悪化させることはない
- **ResourceQuota の不足で待つジョブは保護されない**: ResourceQuota プレチェック（§2.5）で除外されたジョブは、滞留ジョブにも、§2.6.7 の保護の対象にもならない。残りの枠に収まる同じ `(namespace, flavor)` の小さいジョブが先に dispatch され続けると、大型ジョブが開始できない場合がある。Notebook などの Pod が枠を使っている場合は、いつ空くか予測できないため、後続のジョブを止めない
- **残りの Pod が配置されない sweep は検知の対象外である**: 滞留ジョブの検知は DISPATCHED のジョブと差し戻されたジョブだけを対象とする。一部のタスクが実行された sweep は RUNNING になるため（[watcher.md](watcher.md) §4.3 参照）、残りの Pod が配置を待っていても隙間充填は発動しない。sweep の並列数分の枠は Topology Aware Scheduling が終了まで確保するため（[kueue.md](kueue.md) §1.4）、通常は他のジョブに枠を取られて待つことはない。残りの Pod が配置を待つのは、次の場合である
  - **割り当てられたノードが停止した場合**: Kueue が代わりのノードを探すが、他のノードに空きがなければ、空くまで待つ。その間も Dispatcher は他のジョブを dispatch するため、空いた枠を小さいジョブが先に使い続けると、代わりのノードが見つからないまま sweep が制限時間に達する場合がある
  - **割り当てられたノードが cordon された場合と、cjob 以外の Pod が枠を使った場合**: Pod は割り当てられたノードでしか実行できないため、他のジョブの dispatch を控えても解消しない

### 2.5 ResourceQuota プレチェック

Dispatcher は dispatch 候補に対して namespace の ResourceQuota 残リソースを確認し、不足しているジョブを候補から除外する（QUEUED に留める）。これにより、JupyterHub 等の User Pod が ResourceQuota を圧迫している場合に、ジョブが DISPATCHED のまま滞留して quota を占有し続けることを防ぐ。プレチェックをすり抜けた滞留は Watcher の DISPATCHED 滞留ガードが最終防衛線として差し戻す（[watcher.md](watcher.md) §3 ステップ 10 参照）。

```python
# ※ 概念説明のための擬似コードである。

candidates = fetch_dispatchable_jobs(session, settings)
candidates = apply_gap_filling(session, candidates, settings)
candidates = filter_by_resource_quota(session, candidates)  # 追加
```

`filter_by_resource_quota()` は `namespace_resource_quotas` テーブル（[database.md](database.md) §8 参照）から候補 namespace の ResourceQuota 情報を読み取り、以下のロジックで候補をフィルタする:

1. テーブルに行がない namespace のジョブは制限なしとして通過させる
2. DRF 優先順序のまま候補を iterate し、残リソース（hard - used）がジョブのリソース要求以上であれば通過させる
3. sweep ジョブの場合は `parallelism` 倍のリソースを要求するものとして計算する
4. 同一サイクル内で通過させたジョブのリソースを累計し、後続ジョブの残リソース計算に反映する（同一サイクルでの過剰 dispatch を防止）
5. `hard_count` が NULL でない場合、残りジョブ数（hard_count - used_count - サイクル内累計 dispatch 数）が 1 以上であることを確認する。sweep ジョブも K8s Job 1 つとしてカウントする（parallelism による倍算なし）

**前提:** ResourceQuota の使用状況は Watcher が定期同期するため、`RESOURCE_QUOTA_SYNC_INTERVAL_SEC`（デフォルト 10 秒）分の遅延がある。このチェックは best-effort であり、チェック通過後に Kueue が admit するまでの間に ResourceQuota の使用状況が変わる可能性がある。ただし、チェックなしの場合（DISPATCHED 滞留 → 滞留ガードによる差し戻しとバックオフ待機）と比較して大幅に改善される。

**ResourceQuota race の回復:** プレチェックが best-effort である以上、キャッシュが古い状態で候補を通過させてしまい、K8s API Server の ResourceQuota admission controller に 403 で弾かれるケースが残る。この場合 dispatcher は以下の回復処理を行う。

1. `create_k8s_job` が 403 を受け取ったとき、K8s API のレスポンス body（JSON）の `message` フィールドに `exceeded quota` が含まれていれば ResourceQuota 由来と判定し、専用の `QuotaExceededError` を raise する
2. `dispatch_one` は `QuotaExceededError` を捕捉すると、ジョブの status を `DISPATCHING` から `QUEUED` に戻す（`defer_to_queue` ヘルパ）
3. このとき `retry_count` は**増やさない**。ResourceQuota race はジョブ自身の失敗ではなく、プレチェックのキャッシュ遅延によるものであり、retry budget（`DISPATCH_MAX_RETRIES`）を消費すべきでない
4. `retry_after = NOW() + RESOURCE_QUOTA_SYNC_INTERVAL_SEC × 2` をセットし、次の Watcher キャッシュ同期が完了するまで待つことで、同じジョブが直後のサイクルで再度 race に巻き込まれるのを防ぐ。2 倍とするのは、race が直前の同期からどのタイミングで起きたかが不定であり、1 倍では次の同期の完了前に待機が明ける場合があるためである。`WATCHER_DISPATCH_GRACE_SEC` をサイクル間隔の 2 倍以上とする基準（[watcher.md](watcher.md) §3）と同じ考え方で、race の保護は「周期の 2 倍」に揃えている。Watcher の同期周期はメインループの間隔より短くならないため、この余裕が成り立つには `RESOURCE_QUOTA_SYNC_INTERVAL_SEC` を `DISPATCH_BUDGET_CHECK_INTERVAL_SEC` 以上に設定する必要がある（既定値はどちらも 10 秒）
5. `job_events` に `event_type='DEFERRED'` を記録する

その他の 403（RBAC 拒否、PodSecurityPolicy 等の本当に permanent なエラー）は従来通り `PermanentK8sError` 扱いで FAILED 遷移させる。区別は body の `message` 文字列に `exceeded quota` が含まれるか否かで行う。

**budget の flavor 分離との関係:** budget を `(namespace, flavor)` 単位に分離したことで、namespace あたりの最大 active ジョブ数が理論上 `DISPATCH_BUDGET_PER_NAMESPACE × flavor 数` に増加する。`count/jobs.batch` のプレチェック（ステップ 5）により、flavor-aware budget の合計が `count/jobs.batch` を超過する場合でも、Dispatcher が K8s API エラーを受ける前に dispatch を抑制できる。CPU/memory/GPU の ResourceQuota が単一 budget を前提にサイジングされている場合は、相対的に窮屈になり ResourceQuota で弾かれるジョブが増える可能性がある。これは保守的な方向（dispatch を控える）であり、過剰 dispatch にはならない。

### 2.6 per-node bin-packing プレチェック

Dispatcher は dispatch 候補に対してノード単位の残量を確認し、どのノードにも配置できないジョブを候補から除外する（QUEUED に留める）。これにより、「合計値では収まるが個々のノードに配置できないジョブが DISPATCHED のまま滞留する」事象を防ぐ。

ノードに収まらないジョブは、Kueue も Topology Aware Scheduling（TAS、[kueue.md](kueue.md) §1.4）により admit しない。TAS と併用するのは、そのようなジョブを Kueue に渡さずに QUEUED に留めるためである。渡すと、次の 2 点が悪化する。

- 収まらないジョブが `(namespace, flavor)` ごとに最大 `DISPATCH_BUDGET_PER_NAMESPACE` 件まで Kueue に渡り、その中では DRF の優先順位ではなく作成順に処理される
- Kueue で `WATCHER_DISPATCH_TIMEOUT_SEC` 以上待ったジョブを滞留ガードが差し戻し、バックオフの間は、空きが出ても開始できない

本プレチェックは滞留の発生確率を下げるものであり、§2.6.5 の限界によってすり抜けた滞留は Watcher の DISPATCHED 滞留ガードが差し戻す（[watcher.md](watcher.md) §3 ステップ 10 参照）。両者は相補的である。

```python
# ※ 概念説明のための擬似コードである。

candidates = fetch_dispatchable_jobs(session, settings)
candidates = apply_gap_filling(session, candidates, settings)
candidates = filter_by_resource_quota(session, candidates)
candidates = filter_by_node_capacity(session, candidates, settings, node_waits)
```

#### 2.6.1 残量の算出

`filter_by_node_capacity()` は `node_resources` テーブル（[database.md](database.md) §6 参照）の各ノードの effective allocatable を出発点として、flavor ごとに per-node 残量を算出する。

1. **node_resources の effective allocatable** をベースとして、flavor ごとにノードリストを構築する
2. **RUNNING ジョブの消費を控除する**:
   - 通常ジョブ（`completions IS NULL`）: `node_name` で指定された 1 ノードから `cpu_millicores` / `memory_mib` / `gpu` をそれぞれ控除する
   - sweep ジョブ（`completions IS NOT NULL`）: `node_name` はカンマ区切りの累積記録（Watcher が pod 配置を観測した全ノード）であり、各ノードの現在の pod 数は不明。`parallelism` 個の pod をリストされたノードに**均等分配**したものとして、各ノードから `floor(parallelism / N) × per_pod_resource` を控除する（N はリスト中のノード数）。`parallelism mod N` の余り pod 分はリスト先頭から 1 ノードずつ 1 pod 余分に振る
3. **DISPATCHING/DISPATCHED ジョブの消費を least-loaded 仮配置で控除する**:
   - これらのジョブは `node_name` が未確定（Watcher は RUNNING 遷移時に記録する）であるため、消費するノードを仮に決める
   - 各ジョブの per-pod リソース要求が**収まるノードのうち最も残量が大きいもの**（least-loaded）を選び、そのノードから 1 pod 分を控除する
   - sweep の場合は `parallelism` 個の pod それぞれを least-loaded で順次配置する。途中で配置できない pod があった場合は残量が尽きたとみなしてその時点で打ち切る

`node_resources` テーブルが空（Watcher 未起動）の場合は本チェックをスキップし、全候補を通過させる。

#### 2.6.2 候補の判定とサイクル内累積

候補ジョブごとに、ノード残量に対して bin-packing を試行する。

1. 候補の per-pod リソース要求（通常ジョブは 1 pod、sweep ジョブは `parallelism` 個の pod）に対して**全 pod が least-loaded で配置可能か**を試行する
2. **通常ジョブ**: 1 pod が収まるノードがあれば通過、なければ除外（QUEUED に留置）
3. **sweep ジョブ**: `parallelism` 個の pod 全てが配置できる場合のみ通過、1 つでも配置できなければ除外。TAS も全 Pod が収まる sweep だけを admit するため、同じ条件で判定する
4. 通過した候補が消費するリソースは選択されたノードの残量から控除し、後続候補の判定に反映する（同サイクル内累積追跡で過剰 dispatch を防止）
5. 候補の `flavor` に対応するノードが `node_resources` に存在しない場合は制限なしとして通過させる（flavor 設定変更直後など）
6. 一定時間以上待っている候補が収まらない場合は、同じ `(namespace, flavor)` の後続の候補を制限する（§2.6.7）

#### 2.6.3 設計判断

- **least-loaded 戦略の選択**: 仮配置では、消費を空きの大きいノードから順に控除する。実際の割り当て先は Kueue が選び、空きの少ないノードを優先するため（[kueue.md](kueue.md) §1.4）、仮配置とは一致しない。仮配置の選び方が影響するのは、ノードが未確定のジョブの控除と、同一サイクル内の累積控除だけである。1 つの候補の Pod はすべて同じ大きさなので、候補が収まるかどうかの判定は選び方によらない。ずれの影響は §2.6.5 を参照
- **DISPATCHING/DISPATCHED の least-loaded 仮配置**: RUNNING のみを控除する楽観評価では、Watcher が `node_name` を記録するまでの数秒〜十数秒の間に複数ジョブが投入された場合、同じ残量に対して過剰に dispatch する。least-loaded 仮配置で in-flight ジョブを擬似的にノードへ割り当てることで、サイクル間の race も含めて per-node 残量を一貫した状態で評価できる
- **sweep RUNNING ジョブの均等分配**: Watcher が記録する `node_name` は累積記録のため、現在実行中の pod 数を per-node に正確にマッピングできない。均等分配は近似だが、cluster-wide で合計消費量が正確であり、典型ケースで合理的な per-node 推定となる。次サイクルで状態が更新されれば自然に補正される
- **sweep 新規 dispatch で全 pod fit を要求**: TAS は全 Pod が収まる sweep だけを admit する。一部の Pod しか収まらない sweep を dispatch しても、Kueue で待つだけである。起動済みの sweep の枠は TAS が保護するため、本プレチェックで保護する必要はない。代わりに大型 sweep の起動が遅れる場合があるため、待ち時間が閾値を超えると、同じ `(namespace, flavor)` の小さいジョブによる追い越しを止める（§2.6.7）
- **既存の隙間充填（§2.4）との関係**: 隙間充填は同一 `(namespace, flavor)` の滞留ジョブが存在する場合のみ起動し、flavor 単位の合計利用可能リソースで判定する。本プレチェックは全 dispatch サイクルで動作し、per-node 残量で判定する。本プレチェックで待っているジョブは滞留ジョブにならないため、小さいジョブによる追い越しは本プレチェックの中で止める（§2.6.7）
- **K8s API は参照しない**: per-node 残量は DB の `node_resources` テーブルのみから算出する。これにより K8s API 障害が Dispatcher に波及しない。`node_resources` の同期遅延（`NODE_RESOURCE_SYNC_INTERVAL_SEC`、デフォルト 300 秒）はノード追加・撤去の検知遅延として現れるが、in-flight ジョブの least-loaded 仮配置と RUNNING ジョブの控除はリアルタイムの DB 状態で行われるため、ジョブ流入による per-node 残量変動は即座に反映される

#### 2.6.4 設定値

| 設定 | ConfigMap キー | デフォルト値 | 説明 |
|---|---|---|---|
| per-node bin-packing プレチェックの有効/無効 | `NODE_BIN_PACKING_ENABLED` | true | false にすると本プレチェックをスキップする。ノードに収まらないジョブも dispatch され、Kueue で待つ |

#### 2.6.5 制約と限界

- **Kueue の割り当て先とは一致しない**: 仮配置は空きの大きいノードから控除するが、Kueue は空きの少ないノードを優先する。このため、ノードが未確定のジョブがある間は、判定が次のどちらかにずれる場合がある。どちらもジョブが失われたり、ノードに過剰に配置されたりすることはない
  - 実際には収まる候補を除外する。例えば、空きが 10 CPU のノード 2 台に 4 CPU のジョブを 2 つ dispatch した直後は、残量を各 6 CPU と見積もり、8 CPU の候補を除外する。Kueue が 2 つを同じノードに割り当てると、もう 1 台には 10 CPU の空きがある。`node_name` が記録された次のサイクルで dispatch される
  - 実際には収まらない候補を通過させる。通過したジョブは、空きが出るまで Kueue で待つ
- **sweep の終盤に他のジョブを待たせる**: 残りタスク数が並列数を下回っても、sweep が終了するまで `parallelism` 個の Pod の分を控除し続ける。TAS も同じ量の枠を終了まで確保するため（[kueue.md](kueue.md) §1.4）、残りタスク数に合わせて控除を減らしても、通過したジョブは Kueue で待つ。開始が早まらないうえに、隙間充填と滞留ガードが不要に発動するため、控除は減らさない
- **sweep RUNNING の per-node 推定誤差**: 均等分配は近似であり、実際の pod 配置が偏っている場合に誤差が生じる。誤差は cluster-wide では相殺されるが、特定ノードの判定が緩く/厳しくなる可能性がある。誤差の影響は小さく、次サイクルで状態が更新されれば自然に補正される
- **node_resources の同期遅延**: Watcher が 300 秒間隔でしか同期しないため、ノード追加・撤去の検知に最大 5 分の遅延がある。新ノード追加時は古い情報で判定するため候補が誤って除外されるが、5 分後に補正される
- **node_name が DB に未記録の RUNNING ジョブ**: Watcher が Pod の取得に失敗すると、`node_name` が NULL のまま RUNNING になる。このジョブは実際のノードが不明なため、DISPATCHING/DISPATCHED ジョブと同じ least-loaded 仮配置で控除する。仮配置先が実際のノードと異なる間は、実際のノードの残量を多く見積もる。Watcher は次に取得できたサイクルで `node_name` を記録するため、通常は一時的である（[watcher.md](watcher.md) §4.3.1 参照）
- **すり抜けた滞留の後始末**: 上記の限界により、候補が通過しても admit されないケースは残る。この滞留は Watcher の DISPATCHED 滞留ガードが `WATCHER_DISPATCH_TIMEOUT_SEC` 経過後に `QUEUED` へ差し戻し、指数バックオフを設定する（[watcher.md](watcher.md) §3 ステップ 10 参照）。プレチェックが「空いている」と誤判定し続ける構造的なケース（cjob 以外の Pod による占有等）では dispatch → 差し戻し のループになるが、バックオフにより浪費は減衰する

#### 2.6.6 擬似コード

```python
# ※ 概念説明のための擬似コードである。

def filter_by_node_capacity(
    session: Session,
    candidates: list[Job],
    settings: Settings,
    node_waits: NodeWaitTracker,
) -> list[Job]:
    """per-node 残量に基づき dispatch 候補をフィルタリングする。"""
    if not settings.NODE_BIN_PACKING_ENABLED:
        return candidates
    if not candidates:
        return candidates

    # ノード残量を flavor → [{node_name, cpu, mem, gpu}, ...] で構築
    residuals = _build_node_residuals(session)
    if not residuals:
        # node_resources が空（Watcher 未起動）→ 制限なし
        return candidates
    # 控除前の値。空のノードに配置できるかの判定に使う（§2.6.7）
    capacity = copy(residuals)

    # RUNNING ジョブの控除（通常: node_name から、sweep: 均等分配）
    _subtract_running_consumption(session, residuals)

    # DISPATCHING/DISPATCHED の least-loaded 仮配置で控除
    _subtract_in_flight_least_loaded(session, residuals)

    result = []
    # 追い越しを制限している (namespace, flavor)（§2.6.7）
    held: set[tuple[str, str]] = set()
    # (namespace, flavor) → 次に枠が空くまでの推定時間 T。なければ無限大
    next_release: dict[tuple[str, str], float] = defaultdict(lambda: math.inf)
    for job in candidates:
        key = (job.namespace, job.flavor)
        if key in held and job.time_limit_seconds > next_release[key]:
            node_waits.record(job)
            continue

        nodes = residuals.get(job.flavor)
        if nodes is None:
            # flavor に対応するノードがない → 制限なし
            result.append(job)
            continue

        is_sweep = job.completions is not None
        num_pods = job.parallelism if is_sweep else 1
        cpu, mem, gpu = job.cpu_millicores, job.memory_mib, job.gpu

        # 試行用コピーで全 pod の配置を試みる
        trial = [dict(n) for n in nodes]
        placements: list[int] | None = []
        for _ in range(num_pods):
            idx = _find_least_loaded(trial, cpu, mem, gpu)
            if idx is None:
                placements = None   # 全 pod 配置不可
                break
            trial[idx]["cpu"] -= cpu
            trial[idx]["mem"] -= mem
            trial[idx]["gpu"] -= gpu
            placements.append(idx)

        if placements is None:
            logger.debug("Node bin-packing: skipping %s/%d", job.namespace, job.job_id)
            waited = node_waits.record(job)   # 最初に除外されてからの秒数
            if (settings.GAP_FILLING_ENABLED
                    and key not in held
                    and waited >= settings.GAP_FILLING_STALL_THRESHOLD_SEC
                    and count_placeable_pods(capacity[job.flavor], cpu, mem, gpu) >= num_pods):
                held.add(key)
                # stalled: fetch_stalled_jobs()（§2.4.2）の結果。サイクルごとに最大 1 回だけ取得する
                next_release[key] = min(next_release[key], _estimate_next_release(session, *key, stalled))
            continue

        # 全 pod 配置可 → admit し、選択ノードの残量を確定控除
        result.append(job)
        next_release[key] = min(next_release[key], job.time_limit_seconds)
        for idx in placements:
            nodes[idx]["cpu"] -= cpu
            nodes[idx]["mem"] -= mem
            nodes[idx]["gpu"] -= gpu

    return result


def _find_least_loaded(nodes, cpu, mem, gpu):
    """要求リソースが収まるノードのうち、現在の CPU 残量が最大（least-loaded）のノードを返す。"""
    best_idx, best_remaining = None, None
    for i, n in enumerate(nodes):
        if n["cpu"] >= cpu and n["mem"] >= mem and n["gpu"] >= gpu:
            if best_remaining is None or n["cpu"] > best_remaining:
                best_idx, best_remaining = i, n["cpu"]
    return best_idx
```

#### 2.6.7 待っているジョブの保護

本プレチェックで除外されたジョブは `QUEUED` のまま待つ。後続の小さいジョブを dispatch し続けると、空いた枠を小さいジョブが使い、大型ジョブが開始できない。これを防ぐため、一定時間以上待っているジョブがあれば、同じ `(namespace, flavor)` の後続の候補を制限する。目的は隙間充填（§2.4）と同じであり、有効/無効と閾値も隙間充填の設定（§2.4.5）に従う。

**待ち時間の記録:**

- 候補が除外されたとき、最初に除外された時刻を Dispatcher のメモリに記録する。記録がすでにあれば変えない。ノードに収まらない場合だけでなく、下記の制限によって除外した場合も記録する。記録しないと、制限中に待っていた大型ジョブが、制限が終わってから閾値の分だけ保護されない
- ジョブが `QUEUED` でなくなったときに記録を消す。サイクルの開始時に確認する
- 次の場合は消さない。消すと、待ち時間を数え直すことになる
  - budget の不足や ResourceQuota プレチェックなどで、本プレチェックの候補に入らなかった
  - 本プレチェックを通過したが、`DISPATCH_BATCH_SIZE` 件への絞り込みで外れた、または K8s API の一時障害や ResourceQuota race で差し戻された

**制限の条件:** 候補は `(namespace, flavor)` の中では投入順に判定される（§1.2）。次の条件をすべて満たす候補があれば、そのサイクルでは、同じ `(namespace, flavor)` の後続の候補を制限する。

1. 今回も収まらない
2. 最初に除外されてから `GAP_FILLING_STALL_THRESHOLD_SEC` 以上経過している
3. ノードがすべて空であれば、全 Pod を配置できる

**制限の内容:** 次に枠が空くまでの時間 T を推定し、`time_limit_seconds` が T を超える候補を除外する。T 以内の候補は、次に枠が空くまでに終わり、待っているジョブの開始を遅らせにくいため、通常どおり判定する。T は、同じ `(namespace, flavor)` のジョブについて、次の値の最小値とする。

- `RUNNING` ジョブの最短残り時間（§2.4.3）
- まもなく `RUNNING` になるジョブの `time_limit_seconds`。含めないと、これらのジョブが `RUNNING` になるまでの間だけ T が長くなり（または制限が外れ）、制限時間の長いジョブが一度に入る。次のジョブが該当する
  - `DISPATCHING` のジョブ
  - `DISPATCHED` になってから `GAP_FILLING_STALL_THRESHOLD_SEC` を過ぎていないジョブ。過ぎたものは滞留ジョブ（§2.4.2）であり、いつ開始するか分からない。これを含めると、自分のジョブが 1 つも動いていないのに後続のジョブを止め続ける
  - 同じサイクルで、それまでに本プレチェックを通過した候補。DB 上ではまだ `QUEUED` である。待っているジョブより後ろの候補が通過したときも、T を更新する

どれもなければ、T を求められないため制限しない。滞留ジョブしかない場合も同じであり、§2.4.4 で時間条件を免除するのと同じ理由による。この場合も、後続の候補が 1 つ通過すれば、それ以降の候補は制限される。

ClusterQueue の空きによるリソース条件（§2.4.3）は適用しない。

**設計判断:**

- **滞留ジョブ（§2.4.2）に含めず、プレチェックの中で判定する理由**: ノードが満杯の間は、大型ジョブだけでなく後続の小さいジョブも除外され、閾値を過ぎればどれも「待っているジョブ」になる。収まるかどうかを確認する前に待ち時間だけで候補を絞ると、次のどちらかになる
  - 待っているジョブをすべて制限から外すと、空いた枠に小さいジョブが先に入り、大型ジョブを保護できない
  - 最も古いジョブだけを制限から外すと、枠が一度に空いても、同じ大きさのジョブが 1 サイクルに 1 件ずつしか dispatch されない

  投入順に収まるかを確認し、収まらないジョブが見つかった時点から制限すれば、どちらも起きない
- **メモリに記録する理由**: Dispatcher は 1 つの Pod で動作するため、DB に列を追加しなくてよい。再起動すると待ち時間を数え直すため、保護の開始が最大で閾値の分だけ遅れる
- **配置できないジョブで制限しない理由**: ジョブを受理した後にノードが減ると、空きを待っても配置できないジョブが残る。このジョブのために後続を止めても、開始できるようにはならない。投入時と変更時は Submit API が拒否する（[api.md](api.md) §2・§2.1・§11 参照）

**制約と限界:**

- **小さいジョブの待ち時間が延びる**: 制限時間が T を超えるジョブは、枠が空いていても待つ。制限時間の短いジョブが通過すると T も短くなり、それより長いジョブは、次に枠が空くまで待つ。待っているジョブが大型でない場合も、後続のさらに小さいジョブを同じように制限する
- **開始は保証されない**: 他の namespace のジョブは制限しない（理由は §2.4.4 と同じ）。混雑時には、空いた枠を他のユーザーのジョブが使い、待ち続ける場合がある
- **自分のジョブが動いておらず、まもなく動くジョブもなければ制限しない**: 同じ `(namespace, flavor)` に `RUNNING` のジョブもまもなく `RUNNING` になるジョブもなく、他の namespace のジョブがノードを使っている場合は、後続のジョブが先に dispatch される。制限すると、他のユーザーのジョブが続く限り、このユーザーのジョブが 1 つも動かなくなるおそれがある
- **制限時間の短い候補が判定されない場合がある**: 候補として取得するのは、`(namespace, flavor)` ごとに、投入順で `DISPATCH_BUDGET_PER_NAMESPACE` から active ジョブ数を引いた件数までである（§1.2）。制限されたジョブも `QUEUED` のままこの件数に含まれるため、それより後ろのジョブは、T 以内に終わるものでも dispatch されない
- **保護の開始が閾値の分だけ遅れる場合がある**: 次の場合は、待っていた大型ジョブの待ち時間を最初から数える
  - 滞留ガードが `DISPATCHED` のジョブを差し戻した（[watcher.md](watcher.md) §3 Step 10）。`QUEUED` でなくなった時点で記録を消すため、`retry_after` を過ぎてから数え直す
  - 隙間充填（§2.4）によって候補から外れていた。本プレチェックで判定されないため記録されず、滞留ジョブがなくなってから数え始める
- **nominalQuota を下げると、開始できないジョブが後続を止める場合がある**: 配置できるかどうかはノードの容量だけで判定する。受理した後に nominalQuota を要求量より小さくすると、Kueue が admit できないジョブのために後続を制限する。ジョブをキャンセルするか保留すると解消する
- **ResourceQuota の不足で除外されたサイクルでは制限しない**: 待っているジョブが §2.5 で除外されると、本プレチェックでは判定されない（§2.4.7 参照）

### 2.7 起動時の初期化処理

Dispatcher 再起動時に `DISPATCHING` で止まっているジョブを `QUEUED` に戻す。

```python
def on_startup():
    db.reset_stale_dispatching_jobs()
    # UPDATE jobs SET status = 'QUEUED', retry_after = NULL WHERE status = 'DISPATCHING'
```

## 3. sweep ジョブの dispatch

### 3.1 dispatch_budget の消費単位

sweep 1 件 = budget 1 として消費する。`parallelism` の値に関わらず、DB 上の `jobs` テーブルの 1 行が budget 1 に対応する。

### 3.2 K8s Indexed Job の構築

sweep ジョブ（`jobs.completions IS NOT NULL`）の場合、`build_k8s_job` は以下のフィールドを追加した K8s Job マニフェストを生成する。

```yaml
spec:
  completionMode: Indexed
  completions: <completions>
  parallelism: <parallelism>
  backoffLimitPerIndex: 0
```

`backoffLimitPerIndex: 0` により、1 回失敗したタスクは再試行せず即座に `failedIndexes` に追加される。sweep ジョブでは失敗タスクの再試行が parallelism 枠を占有し、他のタスクの実行を妨げるため、即座に枠を解放する必要がある。

sweep ジョブでは `backoffLimit` を設定しない。`backoffLimit` は Job 全体の失敗回数の上限であり、`backoffLimitPerIndex` を併用しても有効である。0 にすると、最初にタスクが失敗した時点で実行中の Pod がすべて強制終了され、残りのタスクも実行されない。`backoffLimitPerIndex` を設定した Job で省略すると、K8s は実質的に無制限の値（2147483647）を設定する。

一部のタスクが失敗しても残りのタスクを続行するのは、パラメータに固有の原因（発散、特定のサイズでのメモリ不足など）による失敗は他のタスクに影響せず、打ち切ると正常に実行中の計算が失われるためである。全タスクに共通する原因で失敗する場合は、ユーザーが `cjob cancel` で止める。

通常ジョブでは `backoffLimit: 0` を明示設定し、失敗時にリトライせず即座に FAILED とする。研究計算ではエラーとなるジョブはリトライしても同じ結果になるケースが大半であり、リトライによる Error Pod の増加（デフォルトでは計 7 個）のデメリットの方が大きい。

### 3.3 コマンドラッパー

sweep ジョブのコマンドラッパーは `CJOB_INDEX` の export とインデックス付きログディレクトリを使用する。`{log_dir}` は `jobs.log_dir` の値で、Submit API が投入時に `<LOG_BASE_DIR>/<job_id>` を設定する。

```bash
export CJOB_INDEX=$JOB_COMPLETION_INDEX
LOG_DIR={log_dir}/$CJOB_INDEX
mkdir -p "$LOG_DIR"
exec > >(tee "$LOG_DIR/stdout.log") 2> >(tee "$LOG_DIR/stderr.log" >&2)
{user_command}
EXIT_CODE=$?
exec >&- 2>&-
wait
exit $EXIT_CODE
```

通常ジョブのラッパーとの違いは `export CJOB_INDEX=$JOB_COMPLETION_INDEX` 行の追加と `LOG_DIR` にインデックスが含まれる点のみ。

### 3.3.1 `_INDEX_` プレースホルダー

ユーザーコマンド中の `_INDEX_` から `$CJOB_INDEX` への置換は、CLI クライアント側で Submit API に送信する前に行われる（[cli.md](cli.md) §3 参照）。Dispatcher は置換済みのコマンド文字列を受け取り、そのままコマンドラッパーに組み込む。これにより、ユーザーは `cjob sweep -- python main.py --trial _INDEX_` のようにシェル変数を意識せずにインデックスを参照できる。スクリプトファイル内では `$CJOB_INDEX` 環境変数を直接参照することもできる（ファイル内容はユーザーのシェルによる展開を受けないため）。

### 3.4 隙間充填との関係

隙間充填ロジックは既存のまま動作する。sweep ジョブの `time_limit_seconds` はsweep 全体の実行時間上限であり、隙間充填の推定に使用される。

## 4. ResourceFlavor に基づくジョブスケジューリング

ジョブの flavor に基づくノード振り分けは、通常ジョブ・sweep ジョブ共通で以下の流れで行われる。

1. ユーザーが `--flavor` で flavor を指定する（省略時は `DEFAULT_FLAVOR`）
2. Submit API が `jobs.flavor` に記録する
3. Dispatcher が `jobs.flavor` を参照して K8s Job を作成し、Kueue の LocalQueue に投入する。GPU ジョブの場合は対応する `gpu_resource_name` をリソース要求に追加する（§4.1 参照）。全ジョブ共通で、flavor の `label_selector`（`RESOURCE_FLAVORS` 設定で定義）を K8s Job の `nodeSelector` として設定する
4. Kueue が ClusterQueue 内の flavor リストから、`nodeSelector` にマッチする `nodeLabels` を持つ flavor を選択し、ノードにスケジュールする

### 4.1 GPU リソースの設定

`job.gpu > 0` の場合、`build_k8s_job` は `RESOURCE_FLAVORS` 設定から `job.flavor` に一致する flavor 定義を検索し、その `gpu_resource_name`（例: `nvidia.com/gpu`、`amd.com/gpu`）をコンテナの `resources.requests` と `resources.limits` に追加する。`job.gpu == 0` の場合は CPU / メモリのみを設定する。

ResourceFlavor の定義と設定値については [resources.md](resources.md) §ResourceFlavor、[kueue.md](kueue.md) §1 を参照。

### 4.2 CPU limit バッファ

`CPU_LIMIT_BUFFER_MULTIPLIER`（デフォルト `1.0`）が `1.0` より大きい場合、`build_k8s_job` は CPU **limit のみ**に乗数を適用する。request は変更しない。

```yaml
# CPU_LIMIT_BUFFER_MULTIPLIER=1.05、--cpu 2 の場合
resources:
  requests:
    cpu: "2"       # 変更なし（Kueue クォータはこちらで計算）
  limits:
    cpu: "2100m"   # 2000m × 1.05 = 2100m
```

コンテナ内のシステムプロセス（PID 1、bash、ログ出力等）のわずかな CPU 消費により、ユーザープログラムが request 分のみ使用していても CFS throttling が発生する場合がある。limit にバッファを持たせることでこれを軽減する。

request を変更しないため、Kueue のクォータ消費・DRF スケジューリングへの影響はない。乗数 `1.0` のときは request == limit となり、従来の動作（Guaranteed QoS）と同一である。乗数が `1.0` を超える場合は QoS クラスが Burstable に変わるが、Kueue 管理のバッチジョブでは実質的な影響は小さい。
