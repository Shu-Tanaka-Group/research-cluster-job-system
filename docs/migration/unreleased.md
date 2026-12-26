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
