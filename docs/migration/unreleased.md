# 未リリース移行手順

本ファイルは **次回リリース向け** の移行手順を記載する作業ファイルである。リリース時にバージョン名（例: `v1.17.0.md`）にリネームし、新しい `unreleased.md` を作成する（[versioning.md](../versioning.md) 参照）。

[標準移行手順](../migration.md) に加えて次回リリース固有の移行手順がある場合は以下に追記する。

## cjobctl の設定ファイルから DB パスワードを削除する（任意）

> 関連: issue #233

`cjobctl` の設定ファイルの `[database]` で `password` を省略できるようになった。標準構成ではこの値は認証に使われないため、管理者のローカル PC に平文の DB パスワードを残さないよう削除を推奨する。`password` を残した設定ファイルもそのまま動作する。

`pg_hba.conf` が loopback からの接続にもパスワードを求める構成では、削除しないこと（[cjobctl.md](../architecture/cjobctl.md) §4 参照）。

1. `cjobctl` を新しいバージョンに更新する。旧バージョンは `password` がないと設定ファイルの読み込みに失敗するため、必ず先に更新する
2. `~/.config/cjobctl/config.toml`（`XDG_CONFIG_HOME` を設定している場合は `$XDG_CONFIG_HOME/cjobctl/config.toml`）から `password` の行を削除する
3. DB コマンドが成功することを確認する

   ```bash
   cjobctl jobs list
   ```

## ConfigMap のキー欠落を起動ログで確認する

> 関連: issue #228

Submit API / Dispatcher / Watcher の Deployment は、`RESOURCE_FLAVORS` を除く全ての ConfigMap キーを `optional: true` で参照するようになった。`cjob-config` にキーが無い場合、Pod は起動に失敗せず、コード既定値で動作して WARNING を出力する（[deployment.md](../deployment.md) §6.2 参照）。

変更は 3 コンポーネントの Deployment とイメージの両方に含まれるため、[標準移行手順](../migration.md) Step 4 のとおり `?ref=` と `newTag` を揃えて再適用すること。適用後、警告が出ていないことを確認する。

```bash
for c in submit-api dispatcher watcher; do
  kubectl logs -n cjob-system -l app=$c --tail=-1 | grep "Config keys not set in ConfigMap"
done
```

警告が出た場合は、表示されたキーを overlay の `cjob-config` に追記するか、コード既定値のままでよいかを判断する。

`RESOURCE_FLAVORS` は従来どおり必須であり、欠けていると Pod は起動しない。

## 既定値から変更済みの設定値が新たに反映される

> 関連: issue #218

次の 2 キーは、`cjob-config` の値を変更しても一部のコンポーネントに反映されていなかった（env に注入されておらず、常にコード既定値で動作していた）。本バージョンから反映される。

| キー | 新たに反映されるコンポーネント | 影響 |
|---|---|---|
| `RESOURCE_QUOTA_SYNC_INTERVAL_SEC`（既定 10） | Dispatcher | ResourceQuota race で差し戻されたジョブの再 dispatch までの待機時間 |
| `FAIR_SHARE_WINDOW_DAYS`（既定 7） | Submit API | `cjob usage` が表示する日数 |

いずれも既定値のまま運用している場合、作業は不要である。変更している場合は、適用後にその値で動作が変わるため、意図した値であるかを Step 4 の適用前に確認する。

```bash
cjobctl config show | grep -E 'RESOURCE_QUOTA_SYNC_INTERVAL_SEC|FAIR_SHARE_WINDOW_DAYS'
```

Dispatcher と Submit API の再起動は、Step 4 の適用時に Deployment の変更に伴って自動的に行われる。

## Watcher の liveness probe の短縮を適用する

> 関連: issue #223

Watcher の Deployment の livenessProbe を `periodSeconds: 10` / `failureThreshold: 3` に変更した。起動直後の猶予を確保する変更は Watcher のイメージ側に含まれるため、[標準移行手順](../migration.md) Step 4 のとおり `?ref=` と `newTag` を揃えて Watcher の Deployment を再適用すること。新しい Deployment と旧イメージを組み合わせると、最初のサイクルに許される時間が約 50 秒に縮み、再起動を繰り返すおそれがある。

適用後、Watcher が再起動を繰り返していないこと（`RESTARTS` が増え続けないこと）を確認する。

```bash
kubectl get pod -n cjob-system -l app=watcher
```

`TTL_SECONDS_AFTER_FINISHED` を既定値（300）より短くしている場合は、Watcher の停止中に完了したジョブが FAILED として記録されやすくなる。[watcher.md](../architecture/watcher.md) §3 の関係式を満たすか確認する。

## イメージを取得できないジョブが FAILED になる

> 関連: issue #217

Watcher が、イメージを取得できないジョブを FAILED に遷移させるようになった（[watcher.md](../architecture/watcher.md) §3 ステップ 11 参照）。これまでは DISPATCHED と QUEUED の間で差し戻しを繰り返していた。

**適用前の確認:** 新しい Watcher の最初の reconcile サイクルから、適用前に dispatch されたジョブも判定の対象になる。レジストリの障害中に適用すると、配置から 10 分以上 pull に失敗しているジョブがまとめて FAILED になるため、障害が解消してから適用する。

`cjob-config` に次のキーが追加される。

| キー | デフォルト | 用途 |
|---|---|---|
| `WATCHER_IMAGE_PULL_TIMEOUT_SEC` | `"600"` | Pod がノードに配置されてからこの秒数が経過してもイメージ pull に失敗しているジョブを、FAILED に遷移させる。0 以下で無効（形式が不正なイメージ名の検知を除く） |

overlay で `cjob-config` を丸ごと定義し直している場合は、このキーを追記する。追記しなくても Watcher は既定値で動作するが、起動時に WARNING を出力する。

`cjobctl config set` でこのキーを変更するには、`cjobctl` を新しいバージョンに更新する必要がある。

## 消費量の保持日数と DRF ウィンドウが制約を満たすことを確認する

> 関連: issue #220 / issue #247

`USAGE_RETENTION_DAYS >= FAIR_SHARE_WINDOW_DAYS` と、両キーが 1 以上であることを必須の制約とし、`cjobctl config set` で検証するようになった（[resources.md](../architecture/resources.md) §2 参照）。検証は `config set` の実行時にのみ行われ、すでに制約を破っている設定は検出されないため、現在の値を確認する。

```bash
cjobctl config show | grep -E 'USAGE_RETENTION_DAYS|FAIR_SHARE_WINDOW_DAYS'
```

表示されないキーは、コード既定値の 7 とみなす。両方が 1 以上で、かつ `USAGE_RETENTION_DAYS` が `FAIR_SHARE_WINDOW_DAYS` 以上であれば、作業は不要である。

満たしていない場合は、次の順に変更する。overlay の `cjob-config` にも同じ値を反映し、変更したキーが定義されていなければ追記する。追記しないと、次回の `kubectl apply -k` で base の値（7）に戻る。

1. `USAGE_RETENTION_DAYS` が 1 未満、または `FAIR_SHARE_WINDOW_DAYS` を下回っている場合は、`USAGE_RETENTION_DAYS` を変更する。手順 2 も行う場合は、そこで設定する値以上にする

   ```bash
   cjobctl config set USAGE_RETENTION_DAYS <1 以上かつ FAIR_SHARE_WINDOW_DAYS 以上の値>
   ```

2. `FAIR_SHARE_WINDOW_DAYS` が 1 未満の場合は、`FAIR_SHARE_WINDOW_DAYS` を変更する

   ```bash
   cjobctl config set FAIR_SHARE_WINDOW_DAYS <1 以上かつ USAGE_RETENTION_DAYS 以下の値>
   ```

3. Dispatcher を再起動する。手順 2 を行った場合は、Submit API も再起動する

   ```bash
   cjobctl system restart dispatcher
   cjobctl system restart submit-api   # 手順 2 を行った場合のみ
   ```

すでに削除された消費量は復元されない。DRF のスコアと `cjob usage` の値は、変更後に消費量が `FAIR_SHARE_WINDOW_DAYS` 日分蓄積されるまで、実際より小さくなる。

## 要求リソースが不正なジョブが残っていないか確認する

> 関連: issue #263

Submit API が、0 以下の CPU・メモリと負の GPU 数を拒否するようになった（[api.md](../architecture/api.md) §2 参照）。これまでに投入されたジョブは検証されず、そのまま dispatch されるため、新しい Submit API の適用後に確認する。適用前に確認すると、確認後に投入されたジョブを見落とす。

1. 未完了のジョブに該当するものがないか確認する

   ```bash
   kubectl exec -it -n cjob-system postgres-0 -- psql -U cjob -d cjob -c "
     SELECT namespace, job_id, status, cpu, memory, gpu FROM jobs
     WHERE status IN ('QUEUED', 'HELD', 'DISPATCHING', 'DISPATCHED', 'RUNNING')
       AND (cpu_millicores <= 0 OR memory_mib <= 0 OR gpu < 0)
     ORDER BY namespace, job_id;"
   ```

   該当するジョブがあれば、状態に応じて対処する。

   - `HELD`: `cjobctl jobs cancel` の対象外のため、ユーザーに `cjob set` での値の修正か `cjob cancel` を依頼する
   - それ以外: ユーザーに連絡したうえでキャンセルする

     ```bash
     cjobctl jobs cancel --namespace <namespace> --job-id <job_id>
     ```

2. 負の GPU 数によって減った使用量がないか確認する

   ```bash
   kubectl exec -it -n cjob-system postgres-0 -- psql -U cjob -d cjob -c "
     SELECT namespace, usage_date, flavor, gpu_seconds FROM namespace_daily_usage
     WHERE gpu_seconds < 0
     ORDER BY namespace, usage_date;"
   ```

   該当する行があっても、`usage_date` から `FAIR_SHARE_WINDOW_DAYS` 日が経過すると DRF のスコアに影響しなくなる。すぐに影響をなくす場合は、該当する行の `gpu_seconds` を 0 に更新する。

   ```bash
   kubectl exec -it -n cjob-system postgres-0 -- psql -U cjob -d cjob -c "
     UPDATE namespace_daily_usage SET gpu_seconds = 0 WHERE gpu_seconds < 0;"
   ```

   同じ日に正常な GPU ジョブも実行していて合計が 0 以上の場合、使用量が減っていてもこの方法では検出できない。
