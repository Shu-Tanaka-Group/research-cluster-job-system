# テスト

## 1. テスト実行手順

### Python（Server）

リポジトリのルートで以下を実行する。ユニットテストと統合テスト（§2）の両方が対象であり、これを標準の実行方法とする。

```bash
uv run --directory server --extra integration --extra api python -m pytest --require-docker
```

`--require-docker` を付けると、Docker に接続できない場合に統合テストが skip されず失敗する。

Docker が起動していない環境に限り、代わりにユニットテストのみを実行する。この場合、統合テストは未実施として扱う。

```bash
uv run --directory server --extra test --extra api python -m pytest -m "not integration"
```

初回実行時、`uv` が仮想環境の作成と依存インストールを自動で行う。テストの実行には基本依存に加えて以下が必要である。

| 依存 | 指定方法 | 必要な理由 |
|---|---|---|
| `pytest` | `--extra integration` または `--extra test` | テストランナー |
| `testcontainers` | `--extra integration` | 統合テストで PostgreSQL コンテナを起動するため |
| `fastapi` | `--extra api` | FastAPI の HTTPException を使うテストがあるため |
| `httpx2` | `--extra integration` または `--extra test` | API に HTTP リクエストを送るテストが使う、Starlette の `TestClient` が要求するため |

> **注意**: `uv pip install` で個別にインストールしても、`uv run` が仮想環境を再同期した際に失われる。上記のように `--extra` で指定すること。

> **注意**: `uv run pytest` はエントリポイントスクリプトが見つからず `Failed to spawn: pytest` エラーになることがある。`uv run python -m pytest` を使うこと。

### Rust（CLI）

```bash
cd cli
cargo test
```

追加の依存インストールは不要。

### Rust（cjobctl）

```bash
cd ctl
cargo test
```

追加の依存インストールは不要。

### CI での自動実行

[`.github/workflows/test.yml`](../.github/workflows/test.yml) が、次の場合に上記のテストを GitHub Actions で実行する。手元でのテストの実行漏れと、複数の PR を組み合わせたときの失敗を検出するためのものであり、手元での実行の代わりにはしない。

- PR を作成または更新したとき
- `main` に push したとき（PR のマージと、[Git 運用規則](git_conventions.md) §4 の直接コミット）

変更したファイルのパスによる絞り込みは行わない。`k8s/base/` のマニフェストを読むテストがあるなど、テストの対象は各コンポーネントのディレクトリに限らないためである。

次の 3 つのジョブを `ubuntu-latest` で並列に実行する。

| ジョブ | 実行するテスト |
|---|---|
| `Python` | ユニットテストと統合テスト（§2） |
| `cjob CLI` | `cli/` のテスト |
| `cjobctl` | `ctl/` のテスト |

コマンドは手元での実行と同じだが、次の点が異なる。

- `--locked` を付け、ロックファイルの更新漏れがあれば失敗させる
- Python 3.12 を使う。コンポーネントのイメージ（`python:3.12-slim`）に合わせるためである
- uv は、各 Dockerfile で固定しているものと同じバージョンを使う

テストに失敗しても、PR のマージは制限されない（必須チェックには設定していない）。マージする前に結果を確認する。

ローカルクラスタでの起動確認（§3）は CI では実行しない。

## 2. 統合テスト（PostgreSQL）

### 前提条件

- Docker 互換ランタイム（Docker Desktop / Colima）が起動していること
- Colima の default プロファイルを使う場合、環境変数の設定は不要である。`DOCKER_HOST` が未設定で `/var/run/docker.sock` も存在しないとき、`tests/conftest.py` が以下の順にソケットを探し、最初に見つかったものを使う
  1. `$COLIMA_HOME/default/docker.sock`
  2. `$XDG_CONFIG_HOME/colima/default/docker.sock`
  3. `~/.config/colima/default/docker.sock`
  4. `~/.colima/default/docker.sock`
- 上記以外の場所にソケットがある場合は、環境変数で指定する
  ```bash
  export DOCKER_HOST=unix:///path/to/docker.sock
  export TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE=/var/run/docker.sock
  ```

### 実行方法

ユニットテストと併せて実行する場合は §1 の標準のコマンドを使う。統合テストのみを実行する場合は `-m integration` を加える。

```bash
uv run --directory server --extra integration --extra api python -m pytest --require-docker -m integration
```

### Docker に接続できない場合の動作

| 状況 | `--require-docker` あり | `--require-docker` なし |
|---|---|---|
| Docker に接続できない、または `testcontainers` がない | 失敗 | skip（終了コードは 0） |
| Docker には接続できたが、コンテナの起動やテーブルの作成に失敗した | 失敗 | 失敗 |

`--require-docker` なしの skip は成功と区別しにくいため、回帰の確認には必ず付ける。

エラーメッセージが `Operation not permitted` の場合は、Docker が停止しているのではなく、サンドボックス等の実行環境がソケットへの接続を拒否している。

### 仕組み

- `testcontainers[postgres]` でテストセッション開始時に PostgreSQL コンテナを自動起動（`postgres:16-alpine`）
- 各テストはトランザクションの rollback でデータを隔離（コンテナの再起動は不要）。複数の接続から commit する `tests/test_integration_status_races.py` は、rollback の代わりにテスト後に全テーブルの行を削除する
- テストセッション終了時にコンテナが自動破棄される

## 3. ローカルクラスタでの起動確認

使い捨てのローカルクラスタに、ローカルでビルドしたイメージと検証用 overlay を適用し、各コンポーネントの起動と、ジョブの実行結果および使用量の記録を確認する。

§1 のテストは、Dispatcher / Watcher の `load_incluster_config()` より後の処理、イメージの起動、kubelet による env の解決、RBAC、probe、Kustomize の合成を対象に含まない。本手順はこれらを補う。

### 実行する時期

- **リリース前**（[versioning.md](versioning.md) Step 7）。ベースイメージの更新や複数の変更の組み合わせによる不具合を検出するため、変更の内容にかかわらず実行する
- **次のいずれかを変更した PR の作成前**。リリース時にまとめて確認すると、失敗の原因となった変更を特定しにくいためである
  - `server/src/`
  - `server/pyproject.toml`、`server/uv.lock`、`server/Dockerfile.*`
  - `k8s/base/`（`grafana/` を除く）
  - `scripts/verify-local-cluster.sh`、`k8s/overlay-local-verify/`

PR で実行するかどうかは、変更したファイルのパスだけで判断する。起動処理以外の変更でも、K8s API の呼び出しなどの不具合は起動確認で初めて見つかることがあるためである。

変更で変わった動作の確認は、パスとは別に判断する（「変更固有の動作の確認」参照）。

### 前提条件

- macOS に次のコマンドがあること: `colima`（0.10.3 以上）/ `kubectl` / `curl`。`cjobctl` の動作を確認する場合は `cargo` も必要である
- GitHub・Docker Hub・PyPI・Kueue のイメージレジストリ（`registry.k8s.io`）に接続できること
- 専用の仮想マシンに CPU 4 コア・メモリ 8 GiB を割り当てられること

Colima の default プロファイルが起動している必要はない。

Colima は、containerd と BuildKit の設定としてホストの `~/.config/containerd/config.toml` と `~/.config/buildkit/buildkitd.toml` を使う。

- ファイルがなければ Colima が既定の内容で作成する。`down` の後も残るため、不要であれば手動で削除する
- すでにある場合は、その内容が検証用クラスタにも適用される。クラスタの起動やイメージのビルドに失敗する場合は、内容を確認する

### 実行方法

```bash
scripts/verify-local-cluster.sh all
```

`all` は `up` → `check` → `down` を順に実行する。途中で失敗した場合は、調査できるようにクラスタを残して終了する。所要時間は 3〜7 分程度で、仮想マシンの作成にかかる時間によって変わる。

| サブコマンド | 内容 |
|---|---|
| `up` | クラスタの作成、イメージのビルド、Kueue と検証用リソースの適用 |
| `check` | cjob の適用と確認項目の検証。クラスタを残したまま繰り返し実行できる |
| `kubectl <引数>` | 検証用クラスタに対して `kubectl` を実行する（変更固有の動作の確認と、失敗時の調査用） |
| `cjobctl <引数>` | 作業ツリーの `ctl/` をビルドし、検証用クラスタに対して実行する（変更固有の動作の確認用） |
| `down` | クラスタとコンテナデータの削除 |

コードを変更した後は `up` からやり直す。DB スキーマ（`configmap-postgres-schema.yaml`）は PostgreSQL の初回起動時にのみ適用されるため、スキーマを変更した場合は `down` を実行してから `up` を実行する。

次の環境変数で既定値を変更できる。

| 環境変数 | 既定値 | 内容 |
|---|---|---|
| `K3S_VERSION` | `v1.36.4+k3s1` | クラスタの Kubernetes のバージョン。[k3s のリリースタグ](https://github.com/k3s-io/k3s/releases)で指定する。既存のクラスタには反映されないため、変更する場合は `down` を先に実行する |
| `STABLE_SECONDS` | `60` | 再起動しないことを確認する時間（秒）。46 以上を指定する（メインループの停止を検出するため） |

### 確認項目

| # | 項目 | 判定方法 |
|---|---|---|
| 1 | 全コンポーネントが Ready になり、再起動しない | Deployment の rollout が完了し、`STABLE_SECONDS` の経過後も Pod が入れ替わらず、再起動回数が 0 である。Dispatcher / Watcher は、livenessProbe のコマンドが成功し、メインループが直近 45 秒以内に 1 サイクルを完了している（livenessProbe による停止の検知には最大 210 秒かかるため、`/tmp/liveness` の更新時刻を直接確認する） |
| 2 | ジョブの結果と使用量が正しく記録される | ユーザー namespace の Pod から Submit API に次の表のジョブを 1 件ずつ投入し、それぞれの終了状態と使用量の増加量が期待どおりになる。また、全ジョブに Kueue がノードを割り当てている（Topology Aware Scheduling が無効でもジョブは成功するため、Workload の `topologyAssignment` で確認する） |
| 3 | ログに異常がない | 全コンポーネントのログに `WARNING` 以上の行と traceback がない。`Config keys not set in ConfigMap` の警告、DB 接続エラー、RBAC の拒否（403）はいずれもこれに含まれる |
| 4 | 任意キーがなくても起動する | ConfigMap を `RESOURCE_FLAVORS` のみにして再起動し、全コンポーネントが `Config keys not set in ConfigMap` の警告を出して Ready になる。その後の 20 秒間（メインループの約 2 サイクル）に再起動せず、ログにこの警告以外の `WARNING` 以上の行と traceback がない |
| 5 | `RESOURCE_FLAVORS` がなければ起動しない | ConfigMap から `RESOURCE_FLAVORS` を削除して再起動し、全コンポーネントが `CreateContainerConfigError` になる |

項目 2 では、次のジョブを投入する（[`smoke_job.py`](../k8s/overlay-local-verify/smoke_job.py)）。

| ジョブ | 終了状態 | 使用量の増加 | 追加で確認する内容 |
|---|---|---|---|
| 成功するジョブ（`echo`） | `SUCCEEDED` | 1 Pod 分 | 標準出力が PVC 上のログに書かれている |
| 失敗するジョブ（`exit 1`） | `FAILED` | 1 Pod 分 | 使用量が完了フォールバックで加算される（`started_at` が null である） |
| 起動できないジョブ（`/bin/bash` のない `busybox` イメージ） | `FAILED` | なし | — |
| 一部のタスクが失敗する sweep（`completions` 3、`parallelism` 2、index 0 だけが失敗） | `FAILED` | 2 Pod 分（`parallelism`） | `succeeded_count` が 2、`failed_count` が 1、`failed_indexes` が `0` である |

- 1 Pod 分の使用量は `time_limit_seconds × リソース量` である。加算の規則は [watcher.md](architecture/watcher.md) §3 ステップ 2 を参照
- 使用量は、投入前と終了後の `GET /v1/usage` の合計値（CPU とメモリ）の差で判定する。`check` は同じクラスタで繰り返し実行でき、以前の実行分も合計に含まれるためである。Watcher は、遅くとも終了状態と同じトランザクションで使用量を記録するため、終了状態を確認した後の待ち時間は要らない
- 失敗するジョブは、実行中に Watcher のスキャンが重なると `RUNNING` への遷移時に使用量が加算され、完了時に Pod の状態から未起動かどうかを判定する処理を通らない。この場合は最大 3 回まで投入し、一度も通らなければ失敗とする

項目 2 は、項目 1 と 3 だけでは検出できない不具合を対象とする。Submit API の `/healthz` は DB と K8s API のどちらにも接続せず、Dispatcher はジョブを dispatch するまで K8s API を呼ばない。このため、Ready であることやログにエラーがないことは、DB 接続や RBAC が正しいことを意味しない。

cjob の適用時には、PostgreSQL の再起動回数が 0 であることも確認する。スキーマの適用が途中で失敗すると、PostgreSQL は再起動して残りの適用を省略し、不完全なスキーマのまま起動するためである。

### 変更固有の動作の確認

`check` の確認項目は固定であり、個々の変更で変わった動作は対象に含まない。`cjob` の動作と、K8s Job の削除（`cjob cancel` など）の RBAC も確認しない。

実環境への適用後に確認しようとしている項目は、「確認できないこと」に該当するものを除き、PR の作成前に、`check` が残すクラスタで個別に確認する。

```bash
scripts/verify-local-cluster.sh up
scripts/verify-local-cluster.sh check
# ここで変更固有の動作を確認する
scripts/verify-local-cluster.sh down
```

`check` は、確認項目 5 で停止したコンポーネントを元に戻し、正常に動くクラスタを残して終了する。`up` と `check` は `all` と同じ確認を含むため、`all` を別に実行する必要はない。`cli/` だけを修正して確認し直す場合は、クラスタと `cli-builder` Pod を残したまま、下記のソースのコピー以降をやり直せばよい。`cjob --version` まで表示されなければ、ビルドかコピーに失敗しており、以前のバイナリが残っている場合がある。

クラスタの操作には、必ず `scripts/verify-local-cluster.sh` の `kubectl` と `cjobctl` を使う（「稼働中のクラスタへの誤適用の防止」参照）。以下のコマンドは、リポジトリのルートで次の関数を定義してから実行する。`k` のような短い名前にすると、`kubectl` の alias と衝突して稼働中のクラスタを操作するおそれがあるため、名前を変えない。

```bash
verify_kubectl() { scripts/verify-local-cluster.sh kubectl "$@"; }
```

**Submit API の動作**は、`submit-client` Pod から API を呼んで確認する。`curl` はないため Python を使う（例: [`smoke_job.py`](../k8s/overlay-local-verify/smoke_job.py)）。

**`cjob` の動作**は、クラスタ内でビルドした CLI を `submit-client` Pod にコピーして確認する。ビルド用の Pod は、ユーザー namespace の ResourceQuota を消費しないように `default` に作る。crates.io への接続が必要である。

```bash
verify_kubectl -n default run cli-builder --image=rust:1-bookworm --restart=Never --command -- sleep infinity
verify_kubectl -n default wait --for=condition=Ready pod/cli-builder --timeout=300s

# ソースのコピー、ビルド、バイナリのコピー
COPYFILE_DISABLE=1 tar --no-xattrs --exclude cli/target -cf - cli |
  verify_kubectl -n default exec -i cli-builder -- tar -xf - -C /tmp &&
  verify_kubectl -n default exec cli-builder -- sh -c 'cd /tmp/cli && cargo build --release --locked' &&
  verify_kubectl -n default exec cli-builder -- cat /tmp/cli/target/release/cjob |
  verify_kubectl -n verify-user exec -i submit-client -- sh -c 'cat > /tmp/cjob && chmod +x /tmp/cjob' &&
  verify_kubectl -n verify-user exec submit-client -- /tmp/cjob --version

# 例: ジョブを投入する
verify_kubectl -n verify-user exec submit-client -- sh -c 'cd /home/jovyan && /tmp/cjob add --cpu 100m --memory 64Mi -- true'
```

**`cjobctl` の動作**は、`cjobctl` サブコマンドで確認する。実行のたびに `ctl/` をビルドするため、修正後にビルドし直す必要はない。インストール済みの `cjobctl` や `ctl/target/` のバイナリを直接実行してはならない。管理者の kubeconfig を読み、稼働中のクラスタを操作する。

```bash
scripts/verify-local-cluster.sh cjobctl jobs list
scripts/verify-local-cluster.sh cjobctl db migrate
```

`system stop` と `config set` による変更は、`check` をやり直すと元に戻る。DB と ClusterQueue の変更（`weight set`、`cluster set-quota` など）は残るため、必要に応じて元の値に戻すか、`down` でクラスタを削除する。

**特定の状態のジョブ**が必要な場合は、次のように用意する。

- `QUEUED` / `HELD`: ResourceQuota の空きを超える `--cpu 2` で投入すると、dispatch されず `QUEUED` のまま残る。`HELD` にするには、続けて `cjob hold` を実行する
- 修正前に作られたデータ: 現在の API では作れない値は、投入したジョブの行を `psql` で更新して再現する。移行手順に載せる SQL も、このデータで確認する

  ```bash
  verify_kubectl -n cjob-system exec postgres-0 -- psql -U cjob -d cjob -c "<SQL>"
  ```

エラーになることを確認する場合は、同じ方法で正しい値の操作が成功することも確認する。接続や環境の問題による失敗と区別するためである。

### 構成

| 項目 | 内容 |
|---|---|
| クラスタ | Colima の専用プロファイル `cjob-verify` で起動する k3s（1 ノード）。統合テスト（§2）が使う default プロファイルとは別の仮想マシンである |
| コンテナランタイム | containerd。docker ランタイム（cri-dockerd）では、起動に失敗したコンテナの `startedAt` に作成時刻が入り、Watcher が起動失敗を判定できないためである（[watcher.md](architecture/watcher.md) §3 ステップ 2） |
| イメージ | `server/` のうちビルドに必要なファイルを仮想マシンにコピーし、仮想マシン内の `nerdctl` でビルドする。仮想マシンにはホストのディレクトリをマウントしないため、コピーが必要である。k3s が使う containerd の namespace（`k8s.io`）に直接作成するため、レジストリへの push は不要である |
| overlay | [`k8s/overlay-local-verify/`](../k8s/overlay-local-verify/kustomization.yaml)。StorageClass を k3s 標準の `local-path` に、`cli-binary` PVC の accessMode を `ReadWriteOnce` に変更する（`local-path` は `ReadWriteMany` に対応しない）。ノードが 1 台でシステムコンポーネントと共用するため、`JOB_NODE_TAINT` は空にする。計算ノードを cjob 専用とする前提（[prerequisites.md](architecture/prerequisites.md) §1）の例外であり、検証用のクラスタに限る |
| Kueue | [deployment.md](deployment.md) §15 と同じバージョンと、`integrations`・`featureGates` の設定を使う |
| 検証用リソース | Topology / ResourceFlavor / ClusterQueue（Topology Aware Scheduling を有効にする。[kueue.md](architecture/kueue.md) §1.4）と、ユーザー namespace `verify-user`（LocalQueue / ResourceQuota / PVC / 投入用 Pod）。[`cluster-resources.yaml`](../k8s/overlay-local-verify/cluster-resources.yaml) で定義する |

### 稼働中のクラスタへの誤適用の防止

- kubeconfig は `.local-verify/kubeconfig`（Git の管理対象外）のみを使う。`~/.kube/config` は読み書きしない
- `kubectl` / `cjobctl` サブコマンドと `check` は、クラスタを操作する前に、接続先が `127.0.0.1` であり、ノードが `colima-cjob-verify` の 1 台だけであることを確認し、異なる場合は中断する
- Docker と Kubernetes の現在の context は変更しない
- `cjobctl` は、次の条件で実行する
  - `KUBECONFIG` に専用の kubeconfig を指定する。`cjobctl` の接続経路は、kube クレート、`kubectl port-forward`（DB 接続）、`kubectl`（`cli` コマンド）の 3 つであり、すべてこの変数に従う
  - `XDG_CONFIG_HOME` に `.local-verify/config` を指定し、管理者の `~/.config/cjobctl/config.toml` を読ませない
  - `HTTPS_PROXY` / `https_proxy` を解除する。kube クレートは `NO_PROXY` を見ず、接続先が `127.0.0.1` でもプロキシを使うためである
  - `KUBE_RS_DEBUG_OVERRIDE_URL` / `KUBE_RS_DEBUG_IMPERSONATE_USER` / `KUBE_RS_DEBUG_IMPERSONATE_GROUP` を解除する。kube クレートは、これらの値で kubeconfig の接続先とユーザーを置き換える。`kubectl` は参照しないため、接続先の確認では検出できない
- Claude Code による直接の実行は、`.claude/settings.json` の拒否規則（`kubectl` / `cjobctl`）で防ぐ。この規則はコマンド名で判定するため、`ctl/target/debug/cjobctl` のようにパスで指定した実行は防げない

**`colima delete --profile cjob-verify` を直接実行しない。** 専用の `KUBECONFIG` を指定せずに実行すると、Colima が `~/.kube/config` を変更対象にする。削除には必ず `down` を使う。

### 確認できないこと

次の項目は、個別の確認を含め、このクラスタでは確認できない。

- 実環境の overlay の内容、ネットワーク、StorageClass、GPU ノード、Kyverno のポリシー
- amd64 のイメージ。Apple Silicon の Mac では arm64 のイメージをビルドするため、amd64 に固有の依存パッケージの問題は検出できない
- 複数のノードを必要とする動作。Topology Aware Scheduling によるノード間の割り当てと、停止したノードの代わりの割り当てが該当する
- `cjobctl` の、プロキシを経由した接続（[cjobctl.md](architecture/cjobctl.md) §3.3）と、GPU ノードや複数のノードを前提とする表示
- ノードが Pod の受け入れを拒否した場合の使用量。スケジューラを通さずにノードを指定する必要があり、Submit API からは再現できない
- `cjob reset` の後に同じ名前の K8s Job が作られた場合の、以前の Pod との区別。以前の Pod の終了処理中に新しいジョブを失敗させる必要があり、安定して再現できない
- 実環境のデータの量や内容に依存する、スキーマの移行の問題。移行手順の SQL が成功することは、`psql` で変更前のスキーマに戻してから実行すれば確認できる

## 4. テストカバレッジ

### テスト済み

| テストファイル | 対象 | テスト数 | 概要 |
|---|---|---|---|
| **Python** | | | |
| `tests/test_auth.py` | `api/auth.py::extract_bearer` | 7 | Bearer トークン抽出。正常系 / ヘッダなし / 空ヘッダ / Bearer 以外のスキーム / 小文字 bearer 等 |
| `tests/test_determine_status.py` | `watcher/reconciler.py::determine_status` | 13 | K8s Job の conditions から DB ステータスへのマッピング。SUCCEEDED / FAILED / RUNNING / DeadlineExceeded / 条件なし等 |
| `tests/test_build_k8s_job.py` | `dispatcher/k8s_job.py` | 46 | K8s Job マニフェスト生成。ラベル / activeDeadlineSeconds 非設定（通常・sweep）/ 失敗時の再試行（通常ジョブの `backoffLimit`・sweep の `backoffLimitPerIndex` と `backoffLimit` の非設定）/ リソース / 環境変数 / ボリューム / コマンドラッピング / toleration（デフォルト・カスタム・空）/ CPU limit バッファ（乗数適用・メモリ非適用・GPU 非適用・ミリコア入力）/ taint パース（正常系・異常系）/ `_extract_k8s_error_message` の body パース（message 取得・reason フォールバック・不正 JSON・message 無し dict）/ `create_k8s_job` の ApiException 分類（403+exceeded quota → QuotaExceededError・403 RBAC → PermanentK8sError で message 含む・429/503 → TemporaryK8sError・403 body 無し → PermanentK8sError・422 → PermanentK8sError） |
| `tests/test_services.py` | `api/services.py` 全関数 | 249 | リソースの形式と範囲のバリデーション（submit_job・submit_sweep・set_single・set_bulk で、0 以下・大きすぎる値・不正な文字列の CPU / メモリ・負の GPU 数の拒否と最小値の受理・ノード情報がない場合の適用・不正な現在値を持つジョブの set）/ submit_job（time_limit（上限のメッセージが設定値に従うことを含む）・リソース超過バリデーション・別々のノードの上限を組み合わせた要求の拒否・nominalQuota 考慮バリデーション・変換できない nominalQuota の無視・cpu_millicores / memory_mib 設定含む・RUNNING ジョブの MAX_QUEUED_JOBS_PER_NAMESPACE カウント除外）/ list_jobs（flavor・time_limit_ge・time_limit_lt フィルター含む）/ get_job / cancel（HELD 含む）/ hold_single・hold_bulk / release_single・release_bulk / set_single・set_bulk（QUEUED/HELD の各パラメータ変更・RUNNING/SUCCEEDED/CANCELLED スキップ・not_found・不正 flavor 拒否・GPU 非対応 flavor 拒否・リソース超過拒否・time_limit 超過拒否・複数フィールド同時変更・未指定フィールド保持・cpu_millicores/memory_mib 更新・マージ後バリデーション・sweep の全並列タスクに対する検証・一括操作・一括変更のバリデーションエラーで全ての不正なジョブを理由ごとに報告）/ delete（HELD skip 含む）/ reset（HELD ブロック含む）/ get_usage（ResourceQuota あり・なし・namespace 分離含む）/ submit_sweep（クラスタ合計・ノードごとに置ける数・nominalQuota 考慮バリデーション含む）/ list_flavors（quota 有無・nodes と quota の同時取得・flavor 既定イメージの返却）/ image 解決（`--image` 優先・flavor 既定 > fallback・flavor 既定なし時の fallback・`DEFAULT_FLAVOR` の既定適用・全て未解決時の 400・空文字の未指定扱い・旧 CLI 互換（`image` のみ送信）・sweep の flavor 既定適用・sweep の 400）/ set の image 再解決（`--image` 明示・`--image` の flavor 既定への優先・flavor 変更時の再解決・既定なし flavor への変更時の据え置き・flavor 未変更時の据え置き・同値時の変更なし報告・`SET` イベントへの記録・skip 時の非報告・一括時の単一値報告・一括で変更なし時の None）/ get_job の image 返却 / Prometheus カウンター（submit_job / submit_sweep で投入カウンター増加・cancel で完了カウンター増加・スキップ時は不変） |
| `tests/test_reconciler.py` | `watcher/reconciler.py` | 244 | reconcile_cycle のステータス同期（started_at / finished_at / last_error / node_name 記録・RUNNING スキップ時の完了時取得・既存値の非上書き・Pod 取得失敗時の状態更新の継続と `node_name` の再取得・再取得時のイベントと使用量の重複記録防止）/ CANCELLED 削除 / orphan 検出 / DELETING フェーズ 1・2 / namespace 分離 / RUNNING 遷移時の累計消費量加算（namespace_daily_usage・flavor 別記録・異なる flavor の分離行）/ RUNNING スキップ時の完了フォールバック使用量記録（SUCCEEDED・FAILED・sweep parallelism 適用・RUNNING 観測済みジョブでの重複加算防止）/ 未起動のジョブの使用量非加算（受け入れ拒否・起動失敗では加算しない・実行後の失敗や `startedAt` が未設定の場合や Pod の状態が古い場合は加算・Pod の不在や取得失敗時は加算・同じ名前の以前の K8s Job の Pod の非対象・sweep で全 Pod が未起動の場合だけ加算しない・イメージ pull 失敗の検知での同じ判定の適用・Job 一覧の取得後に未起動の Pod が増えた sweep での、実行された可能性のある Pod（終了・phase が未更新・実行中・削除処理中）による加算）/ 起動失敗の理由の `last_error` への記録（通常ジョブと sweep・受け入れ拒否だけの場合や実行されたタスクがある場合の非記録・制限時間超過の理由の非上書き）/ RUNNING を観測する前に実行されたジョブの使用量加算（CANCELLED・DELETING での K8s Job の値と Pod による実行の判定・Pod 取得失敗時の K8s Job の値だけでの判定・`started_at` の記録と status の維持・加算済みまたは終了済みのジョブの非対象・削除の再試行時の二重加算防止・K8s Job の一覧の取得後に実行を開始したジョブを差し戻さないこと・イメージ pull 失敗の検知での Pod による判定）/ 終了したタスクによる sweep の RUNNING 遷移（成功・失敗したタスク・一部だけ未起動の場合・Pod の不在や取得失敗時の遷移・`started_at` と使用量の記録・滞留ガードの非対象・残りの Pod が未配置のままの制限時間の適用・全て未起動の場合の非遷移と差し戻し・通常ジョブの非対象）/ K8s Job 消失検出（DISPATCHED・RUNNING → FAILED 遷移・last_error・finished_at 設定・dispatch grace period 内の DISPATCHED 保護・grace 超過後の FAILED 遷移・dispatched_at NULL 時の既存動作・RUNNING は grace 対象外）/ terminal 状態復帰ガード（FAILED / SUCCEEDED → RUNNING 遷移のブロック・DISPATCHED → RUNNING の通常遷移は許可） / 制限時間の強制（超過ジョブの FAILED 遷移・last_error・finished_at・K8s Job 削除・job_events 記録・failed カウンター増加・使用量の二重加算防止・未超過ジョブの非対象・naive timestamp の UTC 解釈・削除失敗時の RUNNING 維持・started_at NULL の非対象・terminal 状態の非対象・同一サイクル完了ジョブの保護・当該サイクル RUNNING 遷移ジョブの保護・k8s_job_name の k8s_map フォールバック・名前不明時のスキップ・sweep ジョブ・超過ジョブのみへの限定）/ DISPATCHED 滞留ガード（閾値超過ジョブの QUEUED 差し戻し・K8s Job 削除・UNSCHEDULABLE イベントと payload・requeue カウンター増加・初回バックオフ・2 回目の倍化・上限クランプ・巨大 attempt 時の指数クランプ・retry_count 非増加・使用量非加算・閾値内ジョブの非対象・dispatched_at NULL の非対象・K8s Job 不在時はステップ 8 に委譲・削除失敗時の DISPATCHED 維持・k8s_job_name の k8s_map フォールバック・当該サイクル RUNNING 遷移ジョブの保護・当該サイクル完了ジョブの保護・RUNNING ジョブの非対象・閾値 0 での無効化・naive timestamp の UTC 解釈・滞留ジョブのみへの限定・コンテナの起動に失敗し続けるジョブの FAILED 遷移と `last_error`・Job 一覧の取得後に起動に失敗したジョブでの同じ判定・ノードに受け入れを拒否された Pod がある場合や、起動に失敗した Pod が削除処理中の場合の差し戻し）/ イメージ pull 失敗の検知（`InvalidImageName` の即時 FAILED 遷移・その他の reason ごとの閾値前後・対象外の reason・削除処理中の Pod と同じ名前の以前の K8s Job の Pod の非対象・削除失敗時の DISPATCHED 維持・sweep でいずれか 1 Pod の失敗による FAILED 遷移・実行中の Pod があるジョブの非対象・Job 一覧の取得後に Pod が起動した sweep の保護・`active` が 0 のときの Pod 非取得・使用量非加算・終了したタスクがある sweep の非対象・閾値 0 以下での無効化）/ イメージ pull 失敗の検知と滞留ガードの関係（閾値未満のジョブの差し戻し除外・配置時刻が不明なジョブの差し戻し・Pod 取得失敗時の上限までの見送りと上限超過後の差し戻し・`active` が 0 のジョブの非見送り）/ K8s Job 削除の成否判定（404 は成功・API エラーは失敗）とタイムアウトの指定 / `uv.lock` の版の K8s クライアントがタイムアウトの値を受け付け、接続のみ 3 秒として扱うこと / 削除の接続エラーによるサイクルの終了（処理済みジョブの更新の維持・残りの削除と状態同期と K8s Job 消失検出の次サイクルへの持ち越し・API エラーと Pod 取得の接続エラーでは終了しない）/ サイクルの開始時刻を基準にした dispatch grace period / list_cjob_k8s_jobs の API エラー伝播・ページネーション（`_continue` トークン伝搬・ラベル不正ジョブのスキップ）・LightK8sJob 抽出 / NamespacePodNodeResolver の namespace 単位 Pod キャッシュ（単一 fetch 再利用・API エラー時の空結果キャッシュ・未知の K8s Job の空結果・同じ名前の以前の K8s Job の Pod との区別・ノード名とイメージ pull 失敗でのキャッシュ共有・API エラーと接続エラー時の「Pod なし」との区別・接続エラー後の他の namespace の取得中止・API エラー後の取得継続）/ parse_cpu_millicores / parse_memory_mib / Prometheus カウンター（SUCCEEDED / FAILED 遷移・K8s Job 消失で完了カウンター増加） |
| `tests/test_scheduler.py` | `dispatcher/scheduler.py` 6関数 | 37 | cas_update_to_dispatching / mark_dispatched / mark_failed / reset_stale_dispatching の CAS 動作・状態遷移 / mark_failed の Prometheus カウンター増加（成功時に increment・更新なし時は不変）/ filter_by_resource_quota の ResourceQuota 残リソースによる dispatch 候補フィルタリング（quota 行なし通過・CPU / メモリ / GPU 不足スキップ・sweep parallelism 倍計算・サイクル内累計追跡・namespace 混在・空リスト・count/jobs.batch 制限（NULL スキップ・充足通過・不足スキップ・累計追跡・sweep 1 カウント・リソース充足でも count 不足スキップ））/ fetch_dispatchable_jobs の fetch_limit パラメータ検証（DRF パス・フォールバックパス）・per-flavor DRF 容量の nominalQuota 考慮（nominalQuota による cap・allocatable 優先・quota なしフォールバック・複数 flavor の個別パラメータ）・DRF flavor weight の per-flavor パラメータ検証（weight は容量に乗じず別フィールドとして渡される） |
| `tests/test_dispatcher_main.py` | `dispatcher/main.py::dispatch_one` / `run` | 6 | 再試行間隔。ResourceQuota race 時に `RESOURCE_QUOTA_SYNC_INTERVAL_SEC` の 2 倍で差し戻すこと（`retry_count` を増やさず FAILED にもしない）/ K8s 一時障害時は `DISPATCH_RETRY_INTERVAL_SEC` をそのまま使うこと。`run` は外部依存をモックして指定したサイクル数だけ実行し、`/tmp/liveness` のタッチ契機（ジョブごとの dispatch 後とサイクル完了時・候補なし・dispatch の例外発生時）と、待ち時間の記録をサイクル間で保持し毎サイクル整理することを検証する |
| `tests/test_watcher_main.py` | `watcher/main.py::run` | 1 | 外部依存をモックして 1 サイクルだけ実行し、最初の K8s Job 一覧取得の前とサイクル完了時に `/tmp/liveness` をタッチすることを検証する |
| `tests/test_gap_filling.py` | `dispatcher/scheduler.py::apply_gap_filling` | 17 | 隙間充填フィルタリング。無効時 / 滞留なし / 残り時間による候補選択 / RUNNING なし / namespace 混在 / 残り時間 0 / 候補なし / リソース超過 / quota 情報なし / 未知 flavor / 累積追跡 / sweep parallelism / RUNNING なし + リソース条件 / GPU リソース / cross-flavor 非干渉（GPU 滞留が CPU を阻害しない・flavor ごとの独立残り時間・flavor 単位フィルタ） |
| `tests/test_node_bin_packing.py` | `dispatcher/scheduler.py::filter_by_node_capacity` / `NodeWaitTracker` | 55 | per-node bin-packing プレチェック。無効化フラグ / `node_resources` 空時の素通り / flavor 不在時の素通り / 単一ノード fit・no-fit / 複数ノード fit / GPU / memory チェック / 同サイクル累積追跡（least-loaded spread）/ RUNNING ジョブ控除（通常 node_name・listed ノードのみ・`node_name` NULL の least-loaded 代替・sweep 均等分配・余りあり）/ in-flight 控除（DISPATCHING / DISPATCHED の least-loaded 仮配置・sweep parallelism 分散）/ sweep admit（全 pod fit で admit・部分 fit で reject・1 ノードに集約）/ flavor 分離 / issue #203 シナリオ再現（300Gi × 2 ノード逼迫時の三つ目 reject・空き戻り時の通過）/ 複数 namespace 混在 / 待っているジョブの保護（閾値の前後・sweep・残り時間内の候補の通過・`RUNNING` なしの免除・まもなく `RUNNING` になるジョブの制限時間の使用（dispatch 済み・待っているジョブの前後で通過した候補。滞留ジョブと他の namespace は除く）・空きが出たときの dispatch・待っている小さいジョブの制限・同じ大きさのジョブの一括 dispatch・先に投入されたジョブと他の namespace / flavor の非制限・配置できないジョブの除外・隙間充填の無効化・待ち時間の継続と記録の整理） |
| `tests/test_resource_utils.py` | `resource_utils.py` | 69 | CPU・メモリ・個数の文字列のパース。整数 / 小数 / 指数表記 / ミリコア / Gi / Mi / Ki / Ti / milli-bytes / 10 進接尾辞 / 大きな値 / 変換できない値。ノードに配置できる Pod の数 |
| `tests/test_node_sync.py` | `watcher/node_sync.py::sync_node_resources` | 27 | ノードリソース同期。挿入 / 更新 / 削除 / 全削除 / GPU パース / API エラー時のデータ保持 / ラベルセレクタ / 部分失敗時の失敗 flavor データ保持 / 部分失敗時の成功 flavor 古ノード削除 / DaemonSet Pod request の差し引き（単一 Pod・複数 Pod 合算・複数コンテナ合算・非 DaemonSet Pod 除外・オーナー参照なし Pod 除外・Succeeded/Failed/Unknown phase 除外・Pending phase 計上・requests 未設定コンテナ 0 扱い・0 クランプ・複数ノード独立集計・Pod 取得 API エラー時のデータ保持・GPU 非適用・`_continue` トークンによるページ取得） |
| `tests/test_quota_sync.py` | `watcher/quota_sync.py::sync_flavor_quotas` | 7 | flavor quota 同期。挿入 / 複数 flavor / 更新 / 削除 / API エラー時のデータ保持 / 空 resourceGroups / ClusterQueue 名設定 |
| `tests/test_resource_quota_sync.py` | `watcher/resource_quota_sync.py::sync_resource_quotas` | 21 | ResourceQuota 同期。ユーザー namespace への挿入 / 値更新 / ユーザー namespace 除去時の行削除 / ResourceQuota なし時の行削除 / namespace 一覧 API エラー時のデータ保持 / ResourceQuota 一覧 API エラー時のデータ保持 / ユーザー namespace なしの全削除 / CPU・メモリパース / GPU リソース名取得 / field_selector 設定 / USER_NAMESPACE_LABEL 設定 / 非ユーザー namespace の除外 / ジョブなし namespace の追跡 / count/jobs.batch 同期（値あり・値なし NULL・再同期時更新）/ 10 進接尾辞に正規化された値 / 変換できない値・`INTEGER` に収まらない値がある namespace の行の保持と他の namespace の同期継続 |
| `tests/test_app.py` | `api/app.py::create_app` | 5 | API 仕様のエンドポイント（`/openapi.json`・`/docs`・`/docs/oauth2-redirect`・`/redoc`）が 404 を返すこと / 認証不要のエンドポイントが [auth_policy.md](auth_policy.md) §7.3 の一覧と一致すること |
| `tests/test_cli_endpoints.py` | `api/routes.py` CLI 配布エンドポイント | 17 | `/v1/cli/version`・`/v1/cli/versions`・`/v1/cli/download` の正常系 / 404 / 認証不要 / バージョンソート / バージョン指定ダウンロード / 無効ディレクトリ除外 / 不正バージョン文字列の拒否（パストラバーサル防止）の検証 |
| `tests/test_config.py` | `config.py::FlavorDefinition` / `Settings.flavors` | 10 | flavor 定義スキーマ。必須のみ / GPU 付き / `image` 付き / `image` のデフォルト None / `image` の null 指定 / 未知フィールドの拒否（`extra="forbid"`）/ 必須フィールド欠落 / `RESOURCE_FLAVORS` の JSON パースと `get_flavor_definition` / 未知フィールド時の `flavors` アクセス失敗 / デフォルト値の妥当性 |
| `tests/test_deployment_config.py` | `config.py` のキー一覧・`warn_missing_config_keys` / `k8s/base` と `k8s/overlay-local-verify` のマニフェスト / 各コンポーネントの起動処理 / `scripts/verify-local-cluster.sh` の定数 / CI のワークフロー / 設計書の ResourceFlavor の例 | 37 | コンポーネントごとの検証（キー一覧と Deployment の `configMapKeyRef` の一致・env 名と ConfigMap キー名の一致・`optional` なしが `RESOURCE_FLAVORS` のみであること・`secretKeyRef` が必須であること・注入キーが base ConfigMap に存在すること）/ コード既定値と base ConfigMap の値の一致 / 未注入キーの警告（キー名と既定値の出力・対象外キーの非報告・全キー設定時は警告なし）/ マニフェストから組み立てた env による各コンポーネントの起動（base ConfigMap で警告なし・任意キーが全て欠けても既定値で起動し警告を出力）。Dispatcher / Watcher は K8s への接続処理（`load_incluster_config()`）に到達するまでを対象とする / Dispatcher・Watcher の livenessProbe（参照するファイルが `LIVENESS_PATH` と一致すること・サイクル間隔がしきい値の半分以下であること）/ Watcher の liveness 検知最大時間と Pod 再起動時間の合計が K8s Job の TTL より短いこと / 起動確認スクリプト（§3）の定数（Kueue のバージョンと feature gate が設計書と一致すること・サイクル間隔が `MAX_LOOP_AGE` の半分以下であること）/ 設計書の例と起動確認用の全 ResourceFlavor が、[kueue.md](architecture/kueue.md) §1.4 の Topology を参照すること / CI の uv と Python のバージョンが各 Dockerfile と一致すること |
| `tests/test_cluster_totals.py` | `dispatcher/scheduler.py::_fetch_flavor_caps` / `estimate_available_cluster_resources` | 8 | DRF 正規化用 per-flavor 容量取得。空テーブル / 単一ノード / 複数ノード合計 / nominalQuota による容量キャップ（weight は容量に乗じず別フィールド）/ 複数 flavor の個別容量 / quota なし時のデフォルト weight / 変換できない nominalQuota の無視と weight の維持。空きリソースの推定での変換できない flavor の除外 |
| `tests/test_integration_scheduler.py` | `dispatcher/scheduler.py` 7関数（統合テスト） | 41 | PostgreSQL コンテナを使用した統合テスト。`_cleanup_old_usage`（保持期間外削除・境界日付）/ `increment_retry`（retry_after 設定・retry_count 増分・非 DISPATCHING 無操作）/ `defer_to_queue`（DISPATCHING → QUEUED 遷移・retry_after 未来時刻・retry_count 保持・非 DISPATCHING 無操作・CANCELLED 保持・DEFERRED JobEvent 記録・更新なし時のイベント非発行）/ `fetch_stalled_jobs`（閾値超過検出・最近の dispatch 除外・非 DISPATCHED 除外・滞留ガードで差し戻されバックオフ待機中の QUEUED 検出・unschedulable_count が 0 の backoff 除外・バックオフ経過後の除外・retry_after なし QUEUED の除外）/ `estimate_shortest_remaining`（最短残り時間・RUNNING なし・namespace/flavor スコープ）/ `fetch_dispatchable_jobs`（フォールバック namespace 順・budget 超過・DRF 消費量優先・ラウンドロビン・weight 増幅・flavor budget・weight=0 除外・in-flight スコア反映・in-flight BIGINT オーバーフロー回避・容量が 0 の flavor があるときの DRF 計算・retry_after 除外・古い usage 自動削除・同じラウンド内の投入順）/ `filter_by_node_capacity`（大型ジョブが追い越されないこと・dispatch 済みのジョブが滞留するまで制限すること） |
| `tests/test_integration_status_races.py` | `watcher/reconciler.py::reconcile_cycle` / `dispatcher/main.py::run` / `api/services.py` の cancel・hold・release・set・delete・reset・投入（統合テスト） | 72 | 読み込みと更新の間に別の接続が状態を変更した場合の競合。Watcher のステップ 4（RUNNING / SUCCEEDED への遷移・終了したタスクによる sweep の RUNNING への遷移・sweep の進捗・`node_name` の再取得）・8・9・10・11 のそれぞれで、`CANCELLED` / `DELETING` を上書きせず、イベント・使用量・カウンターを記録しないこと / 行が削除されてもサイクルを継続すること / 競合がなければ 1 ジョブごとに commit すること / 次サイクルで K8s Job を削除すること / キャンセルしたジョブの使用量の記録中に reset された場合に、K8s Job を残して次サイクルで 1 回だけ加算すること / 使用量を K8s Job の削除より前に commit すること / 後続の K8s API 呼び出し中に行ロックが残らないこと（更新の成立時・ロック待ち後の不成立時）/ Dispatcher のサイクル中に候補のジョブが削除された場合（CAS の前・CAS のコミット後）に、K8s Job を作らずエラーログも出さずにスキップし、残りの候補を dispatch すること / cancel・hold・release が先に行われた変更を上書きしないこと / cancel が `QUEUED` → `DISPATCHING` の変化後も成立すること / `hold --all` が先に dispatch されたジョブを保留済みと報告しないこと / set が、同時に行われた他の set の変更を失わず、イベントにも反映すること・他の set の変更を含む組み合わせを検証すること・先に dispatch されたジョブを変更せず `skipped` とすること・同時に削除されたジョブを `not_found` とし、一括変更の他のジョブの変更を維持すること・変更できない状態のジョブをロックしないこと・一括変更で 1 件でもバリデーションエラーになれば全ジョブの変更を取り消すこと / 投入（ジョブ・sweep）と reset が直列化され、後の側が 409 になること・採番の行がない namespace でも直列化されること・他の namespace を待たせないこと / 別の Watcher がリセットクリーンアップを終えた後に投入されたジョブを、古い情報を持つ Watcher が削除せず、採番も戻さないこと / 投入がクリーンアップの完了を待つこと / delete が、同時に reset されたジョブを削除しないこと・削除を試みた後に完了したジョブを `running` と報告すること・`--all` で PostgreSQL のパラメータ数の上限を超える件数を削除できること |
| **Rust** | | | |
| `src/job_ids.rs` | `parse_job_ids` | 7 | ジョブ ID 式のパース（単体 / 範囲 / リスト / 組み合わせ / 重複除去 / エラー） |
| `src/config.rs` | ユーザー設定ファイル | 10 | 設定ファイルの読み書き・環境変数除外リストの操作 |
| `src/main.rs` | `parse_duration` / `parse_time_limit_range` / `shell_quote` / `pick_fallback_image` / `task_limit_cpu` 等 | 44 | 時間指定のパース（秒数 / s / m / h / d サフィックス / 空白 / 不正値 / オーバーフロー）/ time_limit 範囲指定のパース（h / m / d / 混合単位 / 秒数 / 片端省略 / コロンなし / 空範囲 / 不正値 / 下限≧上限エラー）/ 投入 Pod イメージの取得（`CJOB_IMAGE` 優先 / `JUPYTER_IMAGE` フォールバック / 空文字の未設定扱い / 両方未設定時の None）/ `cjob flavor info` の TASK LIMIT（ノードの上限とクォータの小さい方の選択・整数コアとミリコアの表示・メモリの切り捨て・表示した値が上限を超えないこと・変換できないクォータとノード情報なしの `-` 表示） |
| `src/quantity.rs` | `parse_cpu_to_millicores` / `parse_count` / `parse_memory_to_mib` | 4 | Submit API と同じ規則による CPU・個数・メモリの数量の変換（整数・小数・全接尾辞・切り上げ）/ 変換できない値 / `cli/` と `ctl/` のファイルの内容が一致すること |
| `src/display.rs` | `format_duration` / `format_time_limit` | 16 | 時間表示フォーマット（日 / 時間 / 分）/ RUNNING 時の残り時間計算 / 非 RUNNING / 不正日付のフォールバック |
| **Rust (cjobctl)** | | | |
| `src/config.rs` | `DatabaseConfig` の読み込み | 2 | `password` ありの設定ファイル（後方互換）/ `password` を省略した設定ファイル |
| `src/quantity.rs` | `parse_cpu_to_millicores` / `parse_count` / `parse_memory_to_mib` | 4 | `cli/src/quantity.rs` と同一内容 |
| `src/cmd/cluster.rs` | `format_quota_usage` | 2 | ClusterQueue の使用率（CPU・メモリ・GPU の計算 / クォータが 0 の場合 / 変換できない値） |
| `src/cmd/usage.rs` | `parse_quota` | 2 | DRF 計算用のクォータの変換（単位・Dispatcher と同じ切り上げ / 変換できない値のエラー） |
| `src/cmd/cli_deploy.rs` | `run`（バリデーション） | 4 | --release + プレリリースのエラー / 安定版・プレリリース × release フラグのバリデーション順序 |
| `src/cmd/cli_list.rs` | `parse_versions` / `sort_versions` | 9 | ls 出力パース（latest 除外 / 空入力 / パース不能エントリ）/ ソート（降順 / プレリリース優先 / 設計書出力例の再現） |
| `src/cmd/cli_set_latest.rs` | `run`（バリデーション） | 2 | プレリリース版の拒否（beta / rc） |
| `src/cmd/jobs.rs` | `parse_sort_field` / `format_time_limit` / `CANCELLABLE_STATUSES` | 15 | ソートフィールドの解析（有効な値・大文字と小文字の区別なし・不明な値・コマンドで使えない値）/ `time_limit` の表示（RUNNING の残り時間・上限の超過・`started_at` なし・RUNNING 以外）/ キャンセルできる状態が Submit API の定義と一致すること |
| `src/cmd/config/set.rs` | `validate_resource_flavors` / `validate_against_configmap` / `CONFIG_KEYS` | 44 | `RESOURCE_FLAVORS` の構造バリデーション。正常系（名前順の返却・`gpu_resource_name` 省略/null・`image` 指定/省略/null・ConfigMap の複数行値）/ 不正 JSON / 非配列 / 空配列 / 非オブジェクト要素 / 必須フィールド欠落・空文字・非文字列 / `gpu_resource_name` 空文字 / `image` 空文字・非文字列 / 未知フィールド / `name` 重複 / `label_selector` 形式（`=` なし・`=` 2 個・片辺が空）/ 全違反のまとめ報告。`DEFAULT_FLAVOR` との整合（`RESOURCE_FLAVORS` 設定時の一致・不一致・未設定時の警告・前後空白の無視、`DEFAULT_FLAVOR` 設定時の一致・不一致・`RESOURCE_FLAVORS` 未設定/破損時の警告スキップ）/ `USAGE_RETENTION_DAYS` と `FAIR_SHARE_WINDOW_DAYS` が 1 以上であることの検証（相手キーの状態によらない拒否・下限値 1 の許可・両キーとも 0 以下の状態からの修復）/ `USAGE_RETENTION_DAYS >= FAIR_SHARE_WINDOW_DAYS` の検証（両キーそれぞれの設定時の許可（等号含む）・拒否、相手キー未設定時のコード既定値との比較・パース不能時の警告スキップ・前後空白の無視・保持日数が 0 以下のときに値の範囲を案内しないこと、cjobctl 側の既定値と base ConfigMap の一致）/ 対象外キーの素通り / `CONFIG_KEYS` と `k8s/base` の整合（base ConfigMap の全キーが登録済みであること・再起動対象の Deployment が実際にそのキーを注入していること） |

**合計: Python 876 + Python 統合 113 + Rust (cli) 81 + Rust (cjobctl) 87 = 1157 テスト**

### 未テスト

| 対象 | 理由 |
|---|---|
| `api/routes.py` | FastAPI TestClient で テスト可能だが、services.py のテストでビジネスロジックはカバー済み。HTTP ステータスコード・認証・JSON シリアライズの検証が未実施 |
| `dispatcher/main.py::run`（liveness のタッチ以外） | メインループ。K8s `load_incluster_config()` やシグナルハンドリングに依存し、ユニットテストが困難。起動とジョブ 1 件の処理は §3 で確認する |
| `watcher/main.py`（liveness のタッチ以外） | 同上 |
| `cli/src/client.rs` | HTTP クライアント。テストには httpmock 等のモックライブラリ追加が必要 |
| `ctl/src/cmd/usage.rs::quota` | DB SELECT + K8s namespace 一覧の突き合わせ表示のみ。テスト可能な純粋関数なし |

## 5. テスト基盤の技術的制約

### SQLite インメモリ DB の使用

Python テストは SQLite インメモリ DB（`sqlite:///:memory:`）を使用している。PostgreSQL 固有機能との互換性のために `conftest.py` で以下の対策を行っている。

- **JSONB → JSON 変換**: `jobs.env_json` と `job_events.payload_json` の JSONB 型を JSON に置換
- **BigInteger → Integer 変換**: `job_events.id` の BIGSERIAL（autoincrement）を SQLite 互換の Integer に変換
- **NOW() 関数の登録**: `mark_dispatched` / `mark_failed` 等の raw SQL で使われる `NOW()` を SQLite のユーザー定義関数として登録
- **allocate_job_id のモック**: `ON CONFLICT ... DO UPDATE ... RETURNING` 構文は PostgreSQL 固有のためモックで代替（`test_services.py` のみ）
- **JobEvent 挿入の抑制**: `test_services.py` では JobEvent の BIGSERIAL 問題を回避するため `session.add` をフィルタリング

これらの制約により、PostgreSQL 固有の raw SQL を含む関数は SQLite テストの対象外となっている。これらの関数は `testcontainers[postgres]` を使用した統合テスト（§2）でカバーしている。
