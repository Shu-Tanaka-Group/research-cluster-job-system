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
