---
name: deploy-runbook
description: 前回リリースからの変更を対象に、実環境へのデプロイ手順（runbook）を構築する。git diff から必要作業を導出し、移行手順書（docs/migration/unreleased.md またはリリース済みの vX.Y.Z.md）とマージ済み PR の Post-apply actions と突き合わせて記載漏れを検出したうえで、実行順序を確定したチェックリストを出力する。複数 PR をまとめてデプロイする直前、およびリリース準備時の記載漏れ確認（versioning.md Step 4）に使う。
---

# デプロイ手順（runbook）の構築

前回リリースタグから現在までの変更について、実環境の管理者が実施すべき作業を洗い出し、実行順序を確定した runbook を組み立てる skill。

**方針:**

- **導出を先に、記録の集約を後に行う。** `docs/migration/unreleased.md` とマージ済み PR の `## Post-apply actions` を集約するだけでは、両方に書き忘れられた作業を検出できない。実際の `git diff` から必要作業を機械的に導出し、記録と突き合わせることではじめて記載漏れが見つかる。
- **順序の逸脱が最大の failure mode である。** 標準手順（[migration.md](../../../docs/migration.md)）の Step 番号順に読むと、`unreleased.md` に書かれた順序の逆転（例: 「Step 5 を Step 4 より先に」）を見落とす。この skill は最終的な実行順序を 1 本のリストに確定させる。
- **条件付きステップは yes/no に解決して出す。** 「`cli/` に変更がある場合」のような条件を残したまま渡さず、diff を見て「該当なし・スキップ」まで判定する。
- **報告と生成のみを行う。** `kubectl` / `docker` / `cjobctl` の実行はしない。

## 引数

```
$ARGUMENTS
```

- 引数なし: 対象範囲を自動判定する（Step 1 参照）
- `<tag>`: そのタグ `..HEAD` を対象とする
- `<from>..<to>`: 指定した範囲を対象とする

範囲を確定したら、対象範囲と含まれるコミット数・PR 数をユーザーに提示してから作業を進める。

**2 つの使いどころ:**

| 場面 | タイミング | 対象範囲 | 移行手順書 |
|---|---|---|---|
| リリース準備（記載漏れ確認） | タグ作成**前**（[versioning.md](../../../docs/versioning.md) Step 4） | 前バージョンのタグ `..HEAD` | `docs/migration/unreleased.md` |
| デプロイ直前（runbook 生成） | タグ作成**後**（[migration.md](../../../docs/migration.md) Step 1 の前） | 前バージョンのタグ `..` 新バージョンのタグ | `docs/migration/v<新バージョン>.md` |

リリース時に `unreleased.md` は `vX.Y.Z.md` にリネームされ、空テンプレートの `unreleased.md` が作り直される（versioning.md Step 5）。そのため**タグ作成後は移行手順書の読み先が変わる**。Step 1 と Step 3 でこの 2 つを区別する。

## Step 1: 対象範囲の確定

```bash
git tag --sort=-creatordate | head -3   # 直近のリリースタグ
cat VERSION                              # 現在のバージョン
git rev-parse HEAD                       # HEAD がタグと同一コミットか判定するため
```

タグは `v` 接頭辞なし（`1.15.0` 形式）である点に注意する。

**引数なしのときの範囲判定:**

1. 直近のリリースタグ `T1` と、その 1 つ前のタグ `T2` を取得する
2. **`HEAD` が `T1` と同一コミットの場合**（タグ作成後 = デプロイ直前）: 範囲は `T2..T1` とする。`T1..HEAD` は空になるため、そのまま使うと runbook が空になる
3. **`HEAD` が `T1` より進んでいる場合**（タグ作成前 = リリース準備中）: 範囲は `T1..HEAD` とする

```bash
git rev-list --count <T1>..HEAD   # 0 なら HEAD == T1（ケース 2）
```

確定した範囲と、どちらのケースと判定したかをユーザーに提示する。判定が意図と違う場合に引数で上書きできるようにするため。

## Step 2: 必要作業の導出（記録を読む前に実施する）

`git diff --name-only <range>` の結果を以下の表に照合し、必要作業を洗い出す。**この段階では `unreleased.md` や PR 本文を読まない**（記録に引きずられると漏れを検出できなくなるため）。

| 変更パス | 導出される作業 | 標準手順 |
|---|---|---|
| `server/src/cjob/api/` | submit-api のイメージ build & push、再起動 | Step 2, 4 |
| `server/src/cjob/dispatcher/` | dispatcher のイメージ build & push、再起動 | Step 2, 4 |
| `server/src/cjob/watcher/` | watcher のイメージ build & push、再起動 | Step 2, 4 |
| `server/src/cjob/*.py`（`config.py` / `models.py` / `metrics.py` / `db.py` / `resource_utils.py` 等の共有モジュール） | 3 コンポーネントすべての build & push、再起動 | Step 2, 4 |
| `server/uv.lock`、`server/pyproject.toml` | 依存パッケージの変更 → 3 コンポーネントすべての build & push、再起動。リリースのたびに変わる cjob 自身の `version` だけの差分なら不要 | Step 2, 4 |
| `server/Dockerfile.{api,dispatcher,watcher}` | 対応するコンポーネント（`api` は submit-api）のイメージ build & push、再起動 | Step 2, 4 |
| `ctl/src/` | cjobctl のビルド | Step 3.1 |
| `cli/src/` | cjob CLI のビルド **と配布**（`cjobctl cli deploy`） | Step 3.2, 6 |
| `k8s/base/configmap-postgres-schema.yaml`、`ctl/src/cmd/db_migrate.rs`、`server/src/cjob/models.py` のスキーマ変更 | DB スキーマ更新（`cjobctl db migrate`）。cjobctl のビルドが前提になる | Step 3.1, 5 |
| `k8s/base/configmap-cjob-config.yaml` | ConfigMap キーの追加・デフォルト値変更 → overlay への反映要否の判断 | Step 1, 4 |
| `k8s/base/{submit-api,dispatcher,watcher}/deployment.yaml` | Deployment 定義の変更（env 注入・resources・probe 等） | Step 4 |
| `k8s/base/postgres/` | PostgreSQL の StatefulSet / Service の変更。データ層のためロールアウト時の停止時間とバックアップを個別に検討する | Step 4・要個別判断 |
| `k8s/base/` 直下のその他（`namespace.yaml` / `pvc-*.yaml` / `secret-*.yaml` / `kustomization.yaml`） | Kustomize での反映。Secret はテンプレートのみで実値は環境側にあるため、キー追加時は環境の Secret 更新が別途必要 | Step 4 |
| `k8s/base/rbac-*.yaml` | RBAC の変更 | Step 4 |
| `k8s/base/networkpolicy-*.yaml` | NetworkPolicy の変更 | Step 4 |
| `k8s/base/prometheus-operator/` | ServiceMonitor / PodMonitor の変更 | Step 4 |
| `k8s/base/grafana/*.json` | **Grafana ダッシュボードの再インポート**（Kustomize 管理外、手動作業） | 手動 |
| `docs/architecture/kueue.md` | Kueue リソース（ResourceFlavor / ClusterQueue）の手動更新の要否確認 | 手動 |
| `docs/deployment.md` | ノードラベル・Taint・Kyverno ポリシー等、デプロイ前提の変更確認 | 手動 |

Kyverno ポリシーは Kustomize 管理外のため、変更があれば個別適用が必要になる。

**表に該当しない変更パスの扱い:** `server/`・`cli/`・`ctl/`・`k8s/` 配下で表のどの行にも当てはまらない変更があれば、表の穴とみなして diff の内容を読み、運用影響の有無を判断する。判断した結果は報告に含める（表を後から拡充するため）。テストコード（`server/tests/`・`*/src/**/tests`）と設計書（`docs/`・`docs_en/`）のみの変更は運用作業を伴わない。

導出結果は「作業」「根拠となる変更パス」「標準手順の該当 Step」の 3 列で内部的に保持する。

## Step 3: 記録の収集

導出が終わってから、記録側を読む。

1. 対象範囲に対応する移行手順書を読み、節ごとに「どの作業について書かれているか」を抽出する。

   **読み先の決定:**

   - 範囲の終端がリリースタグの場合（デプロイ直前）: `docs/migration/v<終端タグ>.md`。存在しなければ、そのリリースに固有の移行手順が無かったことを意味する（versioning.md Step 5 はリネームをスキップしてよいと規定している）
   - 範囲の終端が `HEAD` の場合（リリース準備中）: `docs/migration/unreleased.md`
   - `unreleased.md` を読んだ結果 `##` の節が 0 個（テンプレートのみ）だった場合は、リネーム済みの可能性がある。`docs/migration.md` 末尾のバージョン固有手順のリンク一覧を確認し、範囲に対応するファイルがあればそちらを読む

   各節の見出し直後には `> 関連: issue #<番号>` の 1 行がある（[versioning.md](../../../docs/versioning.md) Step 4 の書式。PR 番号が併記されている場合もある）。この行から節と issue の対応を機械的に取れるため、Step 4 の突き合わせではまずこれを使う。issue から PR への対応は、各 PR 本文の `Closes #<番号>` から辿る。`> 関連:` 行が無い節は書式違反として報告する（記録の出所が追えないため）
2. 範囲内にマージされた PR を列挙し、各本文の `## Post-apply actions` と `Closes #<issue>` を取得する

```bash
gh pr list --state merged --base main --limit 30 --json number,title,mergedAt,body
```

範囲の起点タグの日時より後にマージされた PR に絞る。マージコミットのメッセージ（`Merge pull request #N from ...`）から PR 番号を拾う方法でもよい。

PR 本文は **起草時点の情報** であり、後続の PR が前提を覆している場合がある。記録同士や記録と diff が食い違うときは、移行手順書と実 diff を優先する。

## Step 4: 突き合わせ（この skill の中核）

導出結果（Step 2）と記録（Step 3）を突き合わせ、以下を分類する。

- **`[GAP]`** — 導出されたが、`unreleased.md` にも PR の Post-apply actions にも現れない作業。記載漏れの疑い
- **`[STALE]`** — 記録にあるが、導出で裏付けが取れない作業。既に解消済み、または記述が古い疑い
- **`[CONFLICT]`** — `unreleased.md` と PR 本文、または記録同士で内容が食い違っている
- **`[NOREF]`** — `unreleased.md` の節に `> 関連:` 行が無い、または参照先の issue / PR が範囲内に存在しない

**GAP の判定で誤検出しないための除外規則:**

- [migration.md](../../../docs/migration.md) に記載済みの標準手順は、`unreleased.md` に再掲されていなくても GAP ではない（`.claude/solve-overrides.md` の方針: 「`docs/migration.md` に記載済みの標準手順は再掲しない」）。GAP になるのは **標準手順から逸脱する作業**、または **標準手順では条件付きで、条件成立の判断材料が記録にない作業**
- テストコード・設計書のみの変更は運用作業を伴わない

**報告前の検証（必須）:**

`[GAP]` / `[STALE]` / `[CONFLICT]` を報告する前に、該当ファイルの diff を `git diff <range> -- <path>` で実際に読み、判定が正しいことを確認する。パス名のマッチだけで判断しない（例: `deployment.yaml` の変更がコメント修正のみなら運用影響はない）。検証で破棄した件数も報告に含める。

## Step 5: 実行順序の確定

標準手順の Step 1→7 を基準に、`unreleased.md` に書かれた順序制約を適用して最終順序を確定する。

確認すべき順序制約の型:

- **新コードが先に必要とするものを前倒しする**（例: 「DB スキーマ更新を K8s リソース適用より先に」）— 新コードが未追加のカラムや設定キーを参照する場合に発生する。標準手順の Step 順を**前倒し**する方向の逸脱
- **旧コードが読めないものを後ろ倒しする**（例: 「`RESOURCE_FLAVORS` への新フィールド追加は新コード適用の後」）— 設定値のスキーマを拡張したとき、拡張後の値を旧コードが読むと起動失敗・誤動作する場合に発生する。標準手順の Step 順を**後ろ倒し**する方向の逸脱。ConfigMap と Deployment は同じ `kubectl apply -k`（Step 4）で同時に適用されるため、**値の更新だけを Step 4 から分離**する必要がある点に注意する
- **コンポーネント間の順序**（例: 「Watcher を Dispatcher より先に」）— データを生産する側を先にデプロイする
- **手動作業の位置**（例: 「Grafana の再インポートは DB スキーマ更新の後」）
- **ロールアウト前の事前確認**（例: 「バリデーション厳格化の前に現行の設定値が新しい規則を満たすか確認する」）— 満たさない場合に全コンポーネントが起動失敗し、設定を直すまでロールバックも効かない類のもの。**Step 1 より前**に置く

上 2 つは向きが逆であり、同一リリースに同居しうる。前倒しと後ろ倒しの両方が存在する場合は、それぞれ独立した項目として runbook に並べる（片方に引きずられて他方を同じ向きに揃えない）。

順序制約は `unreleased.md` の複数の節に分散していることが多い。**すべての節を読んでから**確定すること。逸脱がある場合は理由を併記する。

## Step 6: runbook の出力

以下の構成でユーザーに提示する。ファイルには書き出さない（リリース PR の本文や作業メモに貼れる形式で出力する）。

```
## 対象範囲
<tag>..<ref>（コミット N 件 / PR M 件: #X, #Y）

## 突き合わせ結果
- GAP: N 件 / STALE: N 件 / CONFLICT: N 件 / NOREF: N 件 / 検証で破棄: N 件
（0 件なら「記載漏れなし」と明記する）

### [GAP] <作業の 1 行要約>
- 根拠: `<変更パス>`（`git diff` で確認）
- 記録: unreleased.md・PR 本文のいずれにも記載なし
- 対応: `docs/migration/unreleased.md` に追記が必要

## デプロイ手順

- [ ] 0. 事前確認（該当する場合のみ）
      根拠: unreleased.md「<事前確認を求める節>」
- [ ] 1. リポジトリの更新と差分確認
      根拠: ...
- [ ] 2. イメージのビルドと push（watcher / dispatcher のみ。submit-api は変更なし）
      根拠: `server/src/cjob/watcher/`、`server/src/cjob/dispatcher/` に変更
- [ ] 3. cjobctl のビルド
      根拠: `ctl/src/cmd/db_migrate.rs` に変更
- [ ] 4. DB スキーマの更新（`cjobctl db migrate`）
      ⚠ 標準手順の Step 5 だが、Step 4 より先に実行する
      根拠: unreleased.md「DB スキーマの更新を Step 4 より先に実行する」
- ...

## スキップするステップ
- Step 6（cjob CLI の配布）: `cli/` に変更がないため不要

## 注意事項
<unreleased.md に記載された、ロールアウト時の挙動やロールバック時の制約>
```

各項目には必ず**根拠**（どの変更パス / 移行手順書のどの節 / どの PR）を併記する。管理者が判断を再現できるようにするため。

## 注意事項

- この skill は runbook をリポジトリにコミットしない。移行手順の正本は移行手順書（未リリースなら `docs/migration/unreleased.md`、リリース済みなら `docs/migration/vX.Y.Z.md`）である
- `[GAP]` が見つかった場合、修正先は移行手順書（および `docs_en/` の対応ファイル）である。PR 本文は過去の記録なので書き換えない。ただしリリース済みの `vX.Y.Z.md` はリリース時点の記録でもあるため、追記する場合は「リリース後に判明した追加手順」であることが分かる形にする
- リリース準備時は [versioning.md](../../../docs/versioning.md) Step 4「移行手順の記載漏れ確認」の実施手段としてこの skill を使える。両者は重複ではなく、versioning.md が「何を確認するか」、この skill が「どう確認するか」を担う
- ファイル列挙・内容検索には Glob / Grep ツールを使う。bash の `find` / `grep` を使わない
- 実環境への接続（`kubectl` / `cjobctl` の実行）は行わない。`gh` と `git` の読み取り操作のみを使う
