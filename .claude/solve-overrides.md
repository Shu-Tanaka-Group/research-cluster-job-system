# solve overrides for cjob (research-cluster-job-system)

`/solve` skill の達成基準・権限境界に対するプロジェクト固有の追記。skill 側の基底規約を override するものではなく、delta を追加するためのファイル。

## ドキュメント整合の対象

本プロジェクトでは `docs/` 内の設計書が正本（Single Source of Truth）であり、コードは設計書から導出される成果物として扱う。設計書とコードが矛盾する場合は設計書を正とする。

設計に関わる変更は以下を同コミットで実施する。

- 該当する `docs/` 配下の設計書を **先に更新** し、更新後の設計書に基づいて実装する
- 設計書を更新した後、変更内容に関連するキーワードで `docs/` 全体を Grep し、同一情報が他の設計書にも記載されていないか確認する。該当箇所があれば同時に更新する
- 当該変更にプロジェクト固有の移行手順（実環境管理者の作業、例: ConfigMap 更新・DB スキーマ更新）が必要な場合は `docs/migration/unreleased.md` に追記する。`docs/migration.md` に記載済みの標準手順は再掲しない。単なる変更点の記録には用いない
- `docs/migration/unreleased.md` に節を追加する際は、見出しの直後に `> 関連: issue #<番号>` の 1 行を併記する（詳細は [versioning.md](../docs/versioning.md) Step 4 参照）。デプロイ時に `/deploy-runbook` skill が各節と実際の変更を対応付けるために使う。PR 番号は PR 本文の `Closes #<番号>` から辿れるため記載不要
- `docs/` を変更した場合、PR 作成までに `/translate-docs` skill を実行して英語版を `docs_en/` に反映し、コミットに含める

設計書一覧は `CLAUDE.md` の「開発ドキュメント一覧」を参照。

## テスト実行規約

詳細は `docs/testing.md` を参照。`/solve` の達成基準「テスト緑」では着手前と完了後の両方で以下を実行し、回帰がないことを確認する。

### Python (server)

- 標準（ユニットテスト + 統合テスト）: `uv run --directory server --extra integration --extra api --with httpx python -m pytest --require-docker`
  - リポジトリのルートで実行する。変更が DB に関係するかどうかにかかわらず、着手前と完了後の両方でこのコマンドを使う
  - `Operation not permitted` で失敗した場合は、Docker の停止ではなくサンドボックスによる拒否である。同じコマンドをサンドボックス外で実行する許可をユーザーに求める
  - それ以外の理由で Docker に接続できない場合は、Docker の起動をユーザーに依頼する
- 代替（ユニットテストのみ）: `uv run --directory server --extra test --extra api --with httpx python -m pytest -m "not integration"`
  - Docker を起動できない、またはサンドボックス外での実行が許可されなかった場合に限る。統合テストが未実施であることを、完了報告と PR の Test plan に明記する
- `--extra integration`（pytest / testcontainers）/ `--extra api`（fastapi）/ `--with httpx`（Starlette TestClient）はいずれも省略不可
- `uv run pytest` ではなくエントリポイント問題を避けるため `uv run python -m pytest` を使う

### Rust (cli)

- `cd cli && cargo test`

### Rust (cjobctl)

- `cd ctl && cargo test`

## デプロイ前の確認

稼働中の実環境は頻繁に更新できない。起動の可否と変更した動作は、実環境に適用する前に次の 4 段階で確認する。

| 段階 | 内容 | 実施時期 |
|---|---|---|
| 1. 起動テスト | マニフェストから組み立てた env で各コンポーネントの起動処理を実行する（`server/tests/test_deployment_config.py`）。通常のテスト実行に含まれる | 実装時 |
| 2. 実環境との照合 | overlay の一時コピーで `?ref=` を対象コミットの SHA に変え、`kubectl diff -k` と `kubectl apply -k --dry-run=server` を実行する。実環境は変更されない | デプロイ前 |
| 3. ローカルクラスタでの起動 | 使い捨てのクラスタに適用し、起動、ジョブの実行結果、使用量の記録を確認する（`scripts/verify-local-cluster.sh`、[testing.md](../docs/testing.md) §3） | 該当するパスを変更した PR の作成前と、リリース前 |
| 4. 変更固有の動作確認 | 段階 3 のクラスタで、その変更で変わった動作を確認する（[testing.md](../docs/testing.md) §3「変更固有の動作の確認」） | クラスタ上での確認が必要な PR の作成前 |

- `k8s/base/` の Deployment・ConfigMap、`config.py` の設定キー、または起動処理を変更した場合は、段階 1 のテストで確認できる範囲を広げられないか検討し、可能ならテストを同コミットに含める
- 段階 2 は実環境に接続するため、Claude は実行せず、コマンドを提示してユーザーに依頼する。`--dry-run=server` を外すと実環境に適用されることを必ず添える
- 段階 3 は、[testing.md](../docs/testing.md) §3「実行する時期」のパスを変更した場合に、PR の作成前に `scripts/verify-local-cluster.sh all` を実行する。レビュー指摘への対応を終えた最終的なコードで実行する
  - サンドボックス外での実行が必要なため、その都度ユーザーに許可を求める
  - 許可されなかった場合や実行できなかった場合は、起動確認が未実施であることを、完了報告と PR の Test plan に明記する
  - 失敗した場合は PR を作成せず、原因を調査する。クラスタは残るため、調査後に `scripts/verify-local-cluster.sh down` で削除する
- 段階 4 は、適用後に確認しようとしている項目のうち、[testing.md](../docs/testing.md) §3「確認できないこと」に該当しないものがある場合に、PR の作成前に行う。変更したパスにかかわらず、`cli/` だけの変更も対象にする
  - 段階 3 と併せて行う場合は、`all` の代わりに `up` → `check` → 変更固有の確認 → `down` の順に実行する。サンドボックス外での実行の許可、実行できなかった場合、失敗した場合の扱いは段階 3 と同じ
  - ユーザーに許可を求めるときは、確認する項目も示す
  - 移行手順に SQL やコマンドを追加した場合は、それも確認する。`cjobctl` のコマンドは対象外とする
- PR 本文の Test plan では、事前に確認した項目（段階 1〜4）と、適用後にしか確認できない項目を分けて書く。適用後に残してよいのは、[testing.md](../docs/testing.md) §3「確認できないこと」に該当する項目だけとし、該当する理由を添える

## 自動化モード stop conditions

以下の変更が必要と判明した時点で自動化を中止し、`/solve` skill の中止プロトコルに従って issue にコメントを残す。

- `cjob` / `cjobctl` の CLI インターフェース変更（引数、サブコマンド、出力フォーマット）
- submit 時の再現ルール変更（捕捉する環境変数、シェル起動方式、エスケープ方式、`cwd` の扱い等）
- コンポーネントの RBAC 変更
- 既存コンポーネントへの新しい役割の割り当て

検知タイミングは issue 読み込み時に限らない。設計書更新中・実装中に初めて判明した場合も、判明した時点で即座に中止する。

**自動化して問題ない変更の例**（網羅ではない。stop conditions に該当しなければ列挙されていなくても自動化モードで進めてよい）:

- 複数コンポーネントに跨る変更
- API / DB スキーマの変更（マイグレーション必要を含む）
- 設定ファイルの項目追加・変更、および構造的変更（マイグレーションで吸収可能）
- 設計書の更新を伴う変更
- 実環境テストが必要な変更
- ジョブログの保存先・フォーマット変更
- エラーメッセージの変更
- ジョブ ID 採番ルールの変更（ユーザーインターフェースが変わらない範囲）

## Post-apply actions

PR 本文の Post-apply actions 節には、その変更で実環境管理者が PR マージ後に実施する必要がある作業を列挙する。該当しないものは省略する。

- ConfigMap の更新（`k8s/` 配下の設定変更時）
- コンポーネント（API / Dispatcher / Watcher）のビルドと再起動
- `cjob` / `cjobctl` のビルド・配布（CLI 関連変更時）
- DB スキーマの更新（マイグレーション必要時）
