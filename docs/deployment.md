# CJob Deployment 設計書

## 1. 概要

本設計書は、CJob システムの Kubernetes 上への配置・構成管理に関する設計をまとめたものである。

### マニフェスト管理

K8s マニフェストは Kustomize の base / overlay 構成で管理する。

```
リポジトリ内:
  k8s/
    base/                  # 環境非依存のマニフェスト（デフォルト値を含む）
    overlay-example/       # overlay のサンプル（コピーして使用する）
    overlay-local-verify/  # ローカルクラスタでの起動確認用（testing.md §3）。実環境には適用しない

リポジトリ外（管理者が作成）:
  my-overlay/
    kustomization.yaml              # base への参照、image、StorageClass、ConfigMap パッチ
    configmap-cjob-config.yaml      # チューニングした ConfigMap 値
```

base にはデフォルト値を含む全マニフェストが入っており、環境固有の値は**リポジトリ外に配置した overlay** で上書きする。overlay のサンプルは `k8s/overlay-example/` を参照。

overlay の `resources` は base を Git URL で参照する。overlay を置くマシンにリポジトリを clone しておく必要がなく、`?ref=<タグ>` で base のバージョンを固定できる。

```yaml
resources:
  - https://github.com/Shu-Tanaka-Group/research-cluster-job-system.git//k8s/base?ref=1.16.0
```

GitHub に到達できない環境、または base をローカルで改変して試す場合は、相対パス（`../stg-cluster-job-system/k8s/base`）でも参照できる。この場合は `git checkout <VERSION>` で base のバージョンを揃える。

デプロイは overlay を指定して行う。

```bash
kubectl apply -k /path/to/my-overlay
```

Secret（`postgres-secret`）は Kustomize の管理対象外とし、管理者が手動で作成する。テンプレートは `k8s/base/secret-postgres.yaml` を参照。

以下の環境依存値は overlay で管理する。

| 設定項目 | overlay での設定方法 |
|---|---|
| image 名・タグ | `images[].newName` / `images[].newTag` |
| StorageClass | `patches[]`（JSON Patch） |
| ConfigMap `cjob-config` の値 | `patches[]`（`configmap-cjob-config.yaml` で上書き） |

---

## 2. namespace 構成

```
cjob-system        : システムコンポーネント全体（Submit API / Dispatcher / Watcher / PostgreSQL）
<user-namespace>   : ユーザーごとの実行環境（User Pod / Job Pod / LocalQueue / ResourceQuota / PVC）
```

ユーザー namespace は任意の名前を使用できる（例: `alice`, `user-alice`, `lab-physics`）。
識別はラベル `cjob.io/user-namespace=true` で行い、ユーザー名は namespace のアノテーション `cjob.io/username` から取得する。

---

## 3. コンポーネント配置

| コンポーネント | 種類 | Replica | namespace |
|---|---|---|---|
| Submit API | Deployment | 2以上推奨 | cjob-system |
| Dispatcher | Deployment | 1 | cjob-system |
| Watcher / Reconciler | Deployment | 1 | cjob-system |
| PostgreSQL | StatefulSet | 1 | cjob-system |

Dispatcher・Watcher を Replica 1 に固定する理由：Replica 複数にすると二重 dispatch・二重 DB 更新が発生するため。
Submit API は stateless であるため Replica を増やしても安全。可用性向上のため Replica 2 以上を推奨する。

---

## 4. PVC 構成

PostgreSQL は PVC を持つ。StorageClass は NFS subdir external provisioner を使用する。

| PVC 名 | 対象 | 用途 |
|---|---|---|
| `postgres-data` | PostgreSQL | DB ファイルの永続化 |
| `cli-binary` | Submit API | CLI バイナリの配布用ストレージ |

### 4.1 `cli-binary` PVC

CLI セルフアップデート機能（`cjob update`）で配布するバイナリを格納する。Submit API Pod から読み取り専用でマウントし、`/v1/cli/version` および `/v1/cli/download` エンドポイントで配信する。

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: cli-binary
  namespace: cjob-system
spec:
  accessModes: ["ReadWriteMany"]
  storageClassName: managed-nfs-storage
  resources:
    requests:
      storage: 1Gi
```

ディレクトリ構成:

```
/cli-binary/
  latest          # 最新バージョン番号を記載したテキストファイル（例: "1.2.0"）
  1.1.0/
    cjob          # linux/amd64 バイナリ
  1.2.0/
    cjob
```

バイナリの配置は `cjobctl cli deploy` で行う（[cjobctl.md](architecture/cjobctl.md) §5.6 参照）。

```bash
# CLI をビルド後、PVC に配置する（ビルド手順は build.md §3 を参照）
cjobctl cli deploy --binary ./cli/target/x86_64-unknown-linux-musl/release/cjob --version <version>
```

運用時の一連の手順は [operations.md](operations.md) §8 を参照。

### 4.2 ユーザー作業用 PVC

ユーザーのファイル（ソースコード・仮想環境・ジョブログ）を置く PVC。User Pod と Job Pod が同じ PVC をマウントする。JupyterHub 側が作成する前提であり、cjob のマニフェストと §11 の namespace 作成スクリプトは作成しない。

次の要件を満たす必要がある。JupyterHub の設定は §12 を参照。

| 項目 | 要件 | 理由 |
|---|---|---|
| namespace | ユーザー namespace | Job Pod は同じ namespace の PVC しかマウントできない |
| PVC 名 | ユーザー名（namespace のアノテーション `cjob.io/username` の値）と一致する | Dispatcher がこの値を Job Pod の `claimName` に設定する。一致しない場合、Job Pod は起動できない |
| アクセスモード | `ReadWriteMany` | User Pod と、複数のノードに配置される Job Pod が同時にマウントする |
| User Pod でのマウントパス | `WORKSPACE_MOUNT_PATH` と一致する | §6.1 参照 |

---

## 5. Secret 設計

全て `cjob-system` namespace に作成する。

### 5.1 `postgres-secret`

ソース: [`secret-postgres.yaml`](../k8s/base/secret-postgres.yaml)

設計上の要点:
- Kustomize の管理対象外とし、管理者が初回セットアップ時に `kubectl create secret` で手動作成する
- テンプレートファイルのコメントに作成手順を記載

---

## 6. ConfigMap 設計

### 6.1 `cjob-config`（共通設定）

Submit API・Dispatcher・Watcher が共通で参照する。

ソース: [`configmap-cjob-config.yaml`](../k8s/base/configmap-cjob-config.yaml)

設計上の要点:
- base にデフォルト値を定義し、環境固有の値は overlay の patches で上書きする（`k8s/overlay-example/` 参照）
- `USER_NAMESPACE_LABEL` はサーバーコンポーネントのうち Submit API / Dispatcher の env には注入しない。Watcher は ResourceQuota 同期（[watcher.md](architecture/watcher.md) §1.3）で使用するため env に注入する。NetworkPolicy の `namespaceSelector` と cjobctl の `weight exclusive` コマンドも参照する
- 各設定値の意味と設計根拠は [resources.md](architecture/resources.md) を参照
- `LOG_BASE_DIR` のデフォルト値（`/home/jovyan/.cjob/logs`）は `WORKSPACE_MOUNT_PATH`（デフォルト `/home/jovyan`）配下のパスである。`WORKSPACE_MOUNT_PATH` を変更する場合は `LOG_BASE_DIR` も合わせて変更すること。`LOG_BASE_DIR` が `WORKSPACE_MOUNT_PATH` の外を指すとログが PVC に書き込まれず消失する
- `WORKSPACE_MOUNT_PATH` は Job Pod で PVC をマウントするパスであり、User Pod（JupyterHub）で同じ PVC をマウントするパスと一致させること（§12 参照）。submit 時の `cwd` と環境変数（`PATH`・`VIRTUAL_ENV` など）は User Pod でのパスのまま Job Pod で再現され、CLI は `LOG_BASE_DIR` 配下のログを User Pod から直接読む。パスが異なると、作業ディレクトリ・仮想環境・ログを参照できない

### 6.2 各コンポーネントへの注入パターン

全コンポーネントで共通のパターンを使う。

```yaml
# Deployment の env セクション例
env:
  - name: POSTGRES_HOST
    valueFrom:
      configMapKeyRef:
        name: cjob-config
        key: POSTGRES_HOST
        optional: true
  - name: POSTGRES_PASSWORD
    valueFrom:
      secretKeyRef:
        name: postgres-secret
        key: POSTGRES_PASSWORD
```

**`optional` の指定方針:**

| 参照 | `optional: true` | キーが無い場合の挙動 |
|---|---|---|
| `configMapKeyRef`（`RESOURCE_FLAVORS` 以外） | 付ける | コード既定値（`server/src/cjob/config.py` の `Settings`）で動作し、起動時に WARNING を出力する |
| `configMapKeyRef` の `RESOURCE_FLAVORS` | 付けない | Pod が `CreateContainerConfigError` で起動しない |
| `secretKeyRef`（`postgres-secret`） | 付けない | 同上。`POSTGRES_PASSWORD` のコード既定値は空文字であり、既定値では DB に接続できないため |

`RESOURCE_FLAVORS` だけを必須とするのは、コード既定値が cpu flavor のみで、クラスタの構成を表せないためである。既定値で起動すると GPU flavor の定義が失われ、Submit API は GPU flavor への投入を拒否し、Dispatcher は待機中の GPU ジョブを `nodeSelector` なしの K8s Job として作成する。誤った配置で動き続けるより、起動に失敗するほうが安全である。

**未注入キーの警告:** 各コンポーネントは起動時に、ConfigMap から注入されるはずのキーのうち env に存在しないものを、使用するコード既定値とともに 1 行の WARNING で出力する。対象はコンポーネントごとに Deployment が注入するキーに限る。意図的に注入していないキー（例: Submit API における `USER_NAMESPACE_LABEL`）は警告しない。キーの一覧は `config.py` の `SUBMIT_API_CONFIG_KEYS` / `DISPATCHER_CONFIG_KEYS` / `WATCHER_CONFIG_KEYS` で定義する。

この警告が検出するのは、ConfigMap にキーそのものが無い場合である。overlay で `cjob-config` を丸ごと定義していて新しいキーの追記を忘れた場合や、ConfigMap を更新せずに Deployment だけを適用した場合が該当する。strategic merge patch の overlay（`k8s/overlay-example/` の方式）でキー名を誤記した場合は、正しいキーが base の値のまま残るため警告は出ない。適用後の値は `cjobctl config show` で確認する。

**二重管理の整合:** 次の一致は `server/tests/test_deployment_config.py` で検証する。

- `config.py` のキー一覧と、各 Deployment の `configMapKeyRef`
- `config.py` の既定値と、base ConfigMap の値（`RESOURCE_FLAVORS` を除く）

### 6.3 各コンポーネントが参照するリソース

| コンポーネント | ConfigMap | Secret |
|---|---|---|
| Submit API | `cjob-config` | `postgres-secret` |
| Dispatcher | `cjob-config` | `postgres-secret` |
| Watcher | `cjob-config` | `postgres-secret` |
| PostgreSQL | - | `postgres-secret` |
| CLI（`cjob update` で配布） | -（ログパスは API から取得） | - |
| cjobctl | `cjob-config`（`config show` で参照） | - |
| NetworkPolicy | -（`USER_NAMESPACE_LABEL` / `PROMETHEUS_NAMESPACE_LABEL` の値を YAML にハードコード） | - |

`USER_NAMESPACE_LABEL` は Submit API / Dispatcher の env には注入しない。Watcher は ResourceQuota 同期で使用するため env に注入する。NetworkPolicy の `namespaceSelector` と cjobctl の `weight exclusive` コマンドも参照する。`PROMETHEUS_NAMESPACE_LABEL` も同様に NetworkPolicy にハードコードし、overlay で上書きする。

---

## 7. Runtime Image 設計

### 7.1 image の役割

image は2つの用途で使われる。`cjob` CLI は image には含めず、ユーザーが各自でインストールする。

| 用途 | Pod | image の決まり方 | 備考 |
|---|---|---|---|
| ユーザー作業環境 | User Pod（JupyterHub） | JupyterHub のプロファイル設定 | ユーザーが cjob CLI を別途インストール |
| ジョブ実行環境 | Job Pod（Kubernetes Job） | `--image` > flavor 既定イメージ > 投入 User Pod と同一（[api.md](architecture/api.md) §2.2） | CLI は不要 |

既定では Job Pod は投入元 User Pod と同一の image で実行される。flavor 既定イメージ（`RESOURCE_FLAVORS` の `image`、[resources.md](architecture/resources.md) 参照）を設定すると、その flavor のジョブだけを別のイメージで実行できる。CUDA ランタイムを必要とするジョブを軽量な投入 Pod から実行する場合などに使う。

flavor 既定イメージを設定する場合は次の 2 点を満たすこと。

- 投入 Pod のイメージと同じ base から派生し、Python のバージョンとインストールパスが一致していること（[prerequisites.md](architecture/prerequisites.md) §2.1）
- §14 の Kyverno 許可パターンに一致するイメージ名であること

### 7.2 image の内容

| カテゴリ | パッケージ / 設定 | 理由 |
|---|---|---|
| ベース OS | 任意（例: Ubuntu 24.04） | `/bin/bash` が利用可能であること |
| Python | python3.12 python3.12-venv python3-pip | 仮想環境のベース |
| ビルドツール | gcc g++ make | C 拡張ライブラリのビルド |
| 科学計算系ライブラリ | libopenblas-dev liblapack-dev | numpy 等の依存 |
| HPC 系ツール | openmpi-bin | MPI ジョブへの対応 |
| 基本ツール | git curl wget vim | 作業用 |

含めないもの：`cjob` CLI（Submit API 経由で `cjob update` により配布）・ユーザーの Python パッケージ（各自が `/home/jovyan` 配下で venv を管理）・CUDA ランタイム（必要なジョブには、CUDA ランタイムを含むイメージを flavor 既定イメージまたは `--image` で指定する。§7.1）・GPU ドライバ（ノード側が提供する）・Jupyter 本体（JupyterHub 側が管理）。

### 7.3 Dockerfile

```dockerfile
FROM ubuntu:24.04

RUN apt-get update && apt-get install -y \
    python3.12 \
    python3.12-venv \
    python3-pip \
    gcc \
    g++ \
    make \
    libopenblas-dev \
    liblapack-dev \
    openmpi-bin \
    git \
    curl \
    wget \
    vim \
    && rm -rf /var/lib/apt/lists/*
```

### 7.4 cjob CLI の配布

`cjob` CLI は Rust 製シングルバイナリとして、次の 2 つの経路で配布する。

| 経路 | 用途 |
|---|---|
| GitHub Releases（`cjob-linux-x86_64`） | 初回インストール。更新できなくなった場合などの再取得にも使える |
| Submit API（`cjob update`） | インストール後の更新 |

#### 初回インストール

GitHub Releases から最新の安定版を取得する。

```bash
mkdir -p /home/jovyan/.local/bin
curl -fL https://github.com/Shu-Tanaka-Group/research-cluster-job-system/releases/latest/download/cjob-linux-x86_64 \
  -o /home/jovyan/.local/bin/cjob
chmod +x /home/jovyan/.local/bin/cjob
```

User Pod から GitHub に接続できない環境では、Submit API から取得する。管理者が事前に `cjobctl cli deploy --release` でバイナリを配置しておく必要がある（§4.1 参照）。

```bash
mkdir -p /home/jovyan/.local/bin
curl -fL http://submit-api.cjob-system.svc.cluster.local:8080/v1/cli/download \
  -o /home/jovyan/.local/bin/cjob
chmod +x /home/jovyan/.local/bin/cjob
```

#### 更新

ビルド済みバイナリは `cjob-system` namespace の PVC（`cli-binary`）に配置し、Submit API がエンドポイント（`/v1/cli/version`、`/v1/cli/download`）として配信する。
ユーザーは `cjob update` コマンドでセルフアップデートできる。

#### CLI の環境変数

Submit API のエンドポイントは環境変数 `CJOB_API_URL` で設定する。
未設定時はデフォルト値（`http://submit-api.cjob-system.svc.cluster.local:8080`）を使用する。

ログディレクトリのパスは CLI 側で設定不要である。CLI は API からログパスを取得するため、サーバー側の ConfigMap（`LOG_BASE_DIR`）を変更するだけで CLI にも反映される。

---

## 8. Submit API の ServiceAccount と RBAC

ソース: [`rbac-submit-api.yaml`](../k8s/base/rbac-submit-api.yaml)

設計上の要点:
- Submit API が TokenReview API を呼ぶために ClusterRole `token-reviewer` を付与する
- namespace の `get` 権限は、ユーザー namespace のアノテーション `cjob.io/username` からユーザー名を取得するために必要

---

## 9. Dispatcher / Watcher の ServiceAccount と RBAC

ソース: [`rbac-dispatcher.yaml`](../k8s/base/rbac-dispatcher.yaml)

設計上の要点:
- Watcher は管理の簡略化のため Dispatcher と `dispatcher-sa` を共用する。Watcher の Deployment には `serviceAccountName: dispatcher-sa` を指定する
- ClusterRole `cjob-job-controller` は Job の CRUD、Pod の読み取り、Node の読み取り、Namespace の一覧取得、ResourceQuota の一覧取得、ClusterQueue の読み取りを許可する
- Node の `get`/`list` 権限は Watcher が `node_resources` テーブルにノード情報を同期するために必要
- Namespace の `list` 権限は Watcher が `USER_NAMESPACE_LABEL` ラベルを持つユーザー namespace を列挙するために必要
- ResourceQuota の `list` 権限は Watcher が `namespace_resource_quotas` テーブルに全ユーザー namespace の ResourceQuota 使用状況を一括同期するために必要
- ClusterQueue の `get` 権限（`kueue.x-k8s.io` API グループ）は Watcher が `flavor_quotas` テーブルに nominalQuota を同期するために必要

---

## 10. NetworkPolicy

ソース:
- [`networkpolicy-allow-submit-api.yaml`](../k8s/base/networkpolicy-allow-submit-api.yaml)
- [`networkpolicy-allow-metrics-scrape.yaml`](../k8s/base/networkpolicy-allow-metrics-scrape.yaml)

設計上の要点:
- このクラスタには default-deny NetworkPolicy は存在しないため、`cjob-system` namespace 内の Pod 間通信（Submit API ↔ PostgreSQL など）は制限しない
- `allow-submit-api`: User namespace（`cjob.io/user-namespace: "true"` ラベル付き）から Submit API（TCP 8080）への通信を許可する。User namespace 以外からのアクセスを制限しセキュリティを確保する
- `allow-metrics-scrape`: Prometheus namespace から Submit API（TCP 8080）への metrics scrape を許可する。base のデフォルトは `kubernetes.io/metadata.name: monitoring`。異なる namespace を使用する場合は overlay で `namespaceSelector.matchLabels` をパッチする（`overlay-example/kustomization.yaml` 参照）

---

## 11. namespace 作成スクリプト（完成版）

新規ユーザーの namespace を作成する際に実行するスクリプト。**このスクリプトはリポジトリに含まれていない。** 以下の内容を `create-user-namespace.sh` として任意の場所に保存し、実行権限を付与して使う。

```bash
chmod +x create-user-namespace.sh
```

```bash
#!/bin/bash
set -euo pipefail

NS_NAME=$1
USERNAME=$2

if [ -z "${NS_NAME}" ] || [ -z "${USERNAME}" ]; then
  echo "Usage: $0 <namespace-name> <username>"
  exit 1
fi

echo "Creating namespace and resources: ns=${NS_NAME}, user=${USERNAME}"

# namespace 作成
kubectl create namespace ${NS_NAME}

# ユーザー namespace 識別ラベルとユーザー名アノテーションを付与
kubectl label namespace ${NS_NAME} type=user
kubectl label namespace ${NS_NAME} cjob.io/user-namespace=true
kubectl annotate namespace ${NS_NAME} cjob.io/username=${USERNAME}

# User Pod 用 ServiceAccount 作成
kubectl create serviceaccount computing-user -n ${NS_NAME}

# JupyterHub KubeSpawner 設定（config.yaml）
# service_account: computing-user を設定済みであること

# Kueue LocalQueue 作成
# LocalQueue 名（下記 "default"）は ConfigMap の KUEUE_LOCAL_QUEUE_NAME と一致させること。
# KUEUE_LOCAL_QUEUE_NAME を変更する場合はこのスクリプトの LocalQueue 名も同時に修正が必要。
kubectl apply -f - <<EOF
apiVersion: kueue.x-k8s.io/v1beta2
kind: LocalQueue
metadata:
  name: default   # KUEUE_LOCAL_QUEUE_NAME の値と一致させること
  namespace: ${NS_NAME}
spec:
  clusterQueue: cjob-cluster-queue
EOF

# ResourceQuota 作成
# 以下の値はサンプルであり、クラスタの規模とユーザー数に合わせて調整すること。
kubectl apply -f - <<EOF
apiVersion: v1
kind: ResourceQuota
metadata:
  name: computing-quota
  namespace: ${NS_NAME}
spec:
  hard:
    count/jobs.batch: "50"
    requests.cpu: "360"
    requests.memory: "1750Gi"
    limits.cpu: "360"
    limits.memory: "1750Gi"
    requests.nvidia.com/gpu: "4"
    limits.nvidia.com/gpu: "4"
EOF

echo "Done: ns=${NS_NAME}, user=${USERNAME}"
```

---

## 12. JupyterHub 設定

### ServiceAccount

User Pod に `computing-user` ServiceAccount を付与するための KubeSpawner 設定。

```yaml
# JupyterHub config.yaml
hub:
  config:
    KubeSpawner:
      service_account: computing-user
```

### ユーザー作業用 PVC

§4.2 の要件を満たすように、JupyterHub が作成する PVC を設定する。以下は Zero to JupyterHub の Helm チャートを使う場合の例である。

```yaml
# JupyterHub config.yaml
singleuser:
  storage:
    homeMountPath: /home/jovyan        # WORKSPACE_MOUNT_PATH と一致させる
    dynamic:
      pvcNameTemplate: "{username}"
      storageAccessModes: ["ReadWriteMany"]
      storageClass: managed-nfs-storage  # ReadWriteMany に対応した StorageClass
```

- `pvcNameTemplate`: 未設定の場合は KubeSpawner の既定（`claim-{user_server}`）が使われ、PVC 名がユーザー名と一致しない。`{username}` は Kubernetes のリソース名に使える形へ変換された値であり、大文字や記号を含むユーザー名では元の名前と異なる場合がある。`cjob.io/username` には、実際に作成された PVC の名前と同じ値を設定する
- `storageAccessModes`: 既定は `ReadWriteOnce` であるため、変更が必要である
- `homeMountPath`: 既定は `/home/jovyan` であり、`WORKSPACE_MOUNT_PATH` のデフォルト値と一致する

既に PVC を作成済みのユーザーには、これらの設定を変更しても反映されない場合がある。KubeSpawner は `remember_pvc_name` が有効なとき以前の PVC 名を使い続け、Kubernetes は作成済みの PVC のアクセスモードを変更できないためである。この場合は、要件を満たす PVC を用意してデータを移行する。

### Job Pod イメージの環境変数について

`cjob` CLI は **投入 Pod のイメージ名** を User Pod の環境変数から以下の優先順位で取得し、`fallback_image` として Submit API に送る。

1. `CJOB_IMAGE`（優先）
2. `JUPYTER_IMAGE`（フォールバック）

JupyterHub 環境では `JUPYTER_IMAGE` が User Pod 起動時に自動的に注入されるため、
追加の設定変更は不要である。

JupyterHub 以外の環境で使用する場合は、User Pod に `CJOB_IMAGE` 環境変数を設定し、
使用するイメージ名を値として指定する。

```
CJOB_IMAGE=my-registry/my-image:1.0
```

これらの環境変数は「投入 Pod のイメージ」を Submit API に伝えるためのものであり、
Job Pod のイメージを上書きする手段ではない。Submit API は `--image`（ユーザーの明示指定）と
flavor 既定イメージ（管理者定義）をこれらより優先する（[api.md](architecture/api.md) §2.2）。
ユーザーが個別のジョブでイメージを変更する場合は `cjob add --image` を使う。

両方未設定の場合でも、flavor 既定イメージまたは `--image` で解決できればジョブは投入できる。

---

## 13. Deployment / StatefulSet YAML

### 13.1 PostgreSQL ConfigMap（スキーマ定義）

ソース: [`configmap-postgres-schema.yaml`](../k8s/base/configmap-postgres-schema.yaml)

設計上の要点:
- スキーマ SQL を ConfigMap に格納し、PostgreSQL 公式 image の initdb 自動実行機構（`/docker-entrypoint-initdb.d/`）で適用する
- `IF NOT EXISTS` を使用しているため再デプロイ時も安全に再実行できる（べき等性の確保）
- テーブル設計の詳細は [database.md](architecture/database.md) を参照

### 13.2 PostgreSQL StatefulSet

ソース: [`postgres/statefulset.yaml`](../k8s/base/postgres/statefulset.yaml)

設計上の要点:
- Headless Service（`clusterIP: None`）を使用する（StatefulSet の DNS 解決に必要）
- `postgres-schema` ConfigMap を `/docker-entrypoint-initdb.d/` にマウントしてスキーマを自動初期化する
- StorageClass は base では placeholder 値（`STORAGE_CLASS`）とし、overlay で環境に合わせて上書きする
- Replica は 1 固定（シングルインスタンス構成）

### 13.3 Submit API Deployment

ソース: [`submit-api/deployment.yaml`](../k8s/base/submit-api/deployment.yaml)

設計上の要点:
- stateless のため Replica 2 以上を推奨（可用性向上）
- `cli-binary` PVC を ReadOnly でマウントし、CLI バイナリ配信エンドポイント（`/v1/cli/*`）で使用する
- Liveness / Readiness probe は `/healthz` エンドポイントで行う
- image 名は Kustomize の `images[]` で overlay から上書きする（base では短縮名のみ）

### 13.4 Dispatcher Deployment

ソース: [`dispatcher/deployment.yaml`](../k8s/base/dispatcher/deployment.yaml)

設計上の要点:
- Replica 1 固定（複数にすると二重 dispatch が発生するため）
- Liveness probe はファイルタイムスタンプ方式: メインループがジョブ 1 件の dispatch ごとと 1 サイクルの完了ごとに `/tmp/liveness` をタッチし、どちらも 120 秒以上進まない場合はループ停止とみなして再起動する。`DISPATCH_BATCH_SIZE` を増やしてもしきい値の変更は不要である（[dispatcher.md](architecture/dispatcher.md) §2.1 参照）
- `dispatcher-sa` を使用（Watcher と共用、§9 参照）

### 13.5 Watcher Deployment

ソース: [`watcher/deployment.yaml`](../k8s/base/watcher/deployment.yaml)

設計上の要点:
- Replica 1 固定（複数にすると二重 DB 更新が発生するため）
- Liveness probe はファイルタイムスタンプ方式: メインループの開始前と 1 サイクルの完了ごとに `/tmp/liveness` をタッチし、最終更新から 120 秒以上経過した状態が続いた場合はループ停止とみなして再起動する
- Liveness probe は `periodSeconds: 10` / `failureThreshold: 3` とする。停止の検知を最大 150 秒（120 + 10 × 3）に抑え、K8s Job の TTL（300 秒）が切れる前に復帰できるようにするためである（[watcher.md](architecture/watcher.md) §3「`ttlSecondsAfterFinished` と Watcher の停止時間の関係」参照）。一方、待機を含む 1 サイクルの所要時間がおよそ 140 秒を超えると、正常に動作していても再起動される
- `serviceAccountName: dispatcher-sa` を指定し、Dispatcher と ServiceAccount を共用する（§9 参照）
- リソース設定: `requests.memory: 128Mi` / `limits.memory: 1Gi`。K8s Job 取得のページネーションと軽量 dataclass 化（[watcher.md](architecture/watcher.md) §5 参照）により平常時のメモリ使用量は 256Mi 以下に抑えられるが、同時存在 Job 数が数千件規模のバースト時の安全マージンとして limit を 1Gi に設定する

---

## 14. Kyverno によるイメージ制限

Job Pod で使用可能なイメージを制限し、ユーザーによるイメージ書き換えを防止する。
Kyverno の ClusterPolicy を使い、ユーザー namespace 内の Job に対して許可リスト外のイメージを拒否する。

### 14.1 Kyverno インストール

```bash
helm repo add kyverno https://kyverno.github.io/kyverno/
helm repo update
helm upgrade kyverno kyverno/kyverno -n kyverno --install --create-namespace --version 3.7.1
```

### 14.2 ClusterPolicy の適用

`your-registry/cjob-*` から始まるイメージのみを許可する。
ユーザー namespace（`cjob.io/user-namespace: "true"` ラベル付き）内の Job だけが対象であり、
`cjob-system` namespace のシステムコンポーネントには影響しない。

```yaml
apiVersion: kyverno.io/v1
kind: ClusterPolicy
metadata:
  name: restrict-job-image
spec:
  validationFailureAction: Enforce
  rules:
    - name: allowed-images
      match:
        resources:
          kinds: ["Job"]
          namespaceSelector:
            matchLabels:
              cjob.io/user-namespace: "true"
      validate:
        message: "許可されていないイメージです。your-registry/cjob-* のイメージのみ使用できます。"
        pattern:
          spec:
            template:
              spec:
                containers:
                  - image: "your-registry/cjob-*"
```

```bash
kubectl apply -f policies/restrict-job-image.yaml
```

### 14.3 flavor 既定イメージとの関係

Job Pod のイメージは `--image` > flavor 既定イメージ > 投入 Pod のイメージの順で解決される（[api.md](architecture/api.md) §2.2）。Submit API は許可イメージのリストを持たず、enforcement は本ポリシーに一本化されている。

このため、`RESOURCE_FLAVORS` の `image` に許可パターン外のイメージを設定すると、**その flavor に投入されたジョブは受理された後 dispatch 時の admission で拒否され、`last_error` を伴って FAILED になる**。ジョブ投入の時点ではエラーにならないため、管理者が気づくのはユーザーからの報告時になる。

flavor 既定イメージを追加・変更する際は、そのイメージ名が本ポリシーの許可パターンに一致することを必ず確認すること（手順は [operations.md](operations.md) §8）。ユーザーが `cjob add --image` に許可パターン外のイメージを指定した場合も同様に dispatch 後に失敗する。

---

## 15. Kueue インストール


マニフェストをダウンロード

```bash
curl -L -o kueue-manifests.yaml https://github.com/kubernetes-sigs/kueue/releases/download/v0.16.4/manifests.yaml
```

ファイル内で kueue-manager-config ConfigMapを探し，controller_manager_config.yaml の integrations セクションを変更．これを行わないと，KueueのQueueを適用するnamespaceの全てのリソースがKueueの管理対象となる．例えば，JupyterHubのユーザーnamespaceをKueueの適用対象とした場合，Notebook PodもKueueの対象となるため，起動に失敗する．

```yaml
integrations:
  frameworks:
    - "batch/job"
    # - Pos # ←PodやDeploymentなどを範囲対象から外す
```

同じ `controller_manager_config.yaml` の最上位（`integrations` と同じ階層）に、次の `featureGates` を追加する。ノードが停止したときに、正常なノードで実行中のタスクまで中断されることを防ぐためである（[architecture/kueue.md](architecture/kueue.md) §1.4 参照）。

```yaml
featureGates:
  TASFailedNodeReplacementFailFast: false
  TASReplaceNodeOnPodTermination: false
```

feature gate は Deployment の起動引数 `--feature-gates` でも指定できるが、使わない。両方で指定すると、kueue-controller-manager が起動しない。

### 15.1 Prometheus メトリクスの scrape 設定

#### CJob アプリケーションメトリクス

Submit API・Watcher・Dispatcher は Pod テンプレートに `prometheus.io/scrape` アノテーションを持つ。Annotation-based discovery を使用する Prometheus 環境ではこれだけで自動的に scrape される。

Prometheus Operator を使用する環境では、overlay の resources に `base/prometheus-operator` ディレクトリを追加する（`overlay-example/kustomization.yaml` 参照）。

| リソース | ファイル | 対象 | ポート | パス |
|---|---|---|---|---|
| ServiceMonitor `submit-api` | `prometheus-operator/servicemonitor-submit-api.yaml` | Submit API Service | `http` (8080) | `/metrics` |
| PodMonitor `watcher` | `prometheus-operator/podmonitor-watcher.yaml` | Watcher Pod | `metrics` (9090) | `/metrics` |
| PodMonitor `dispatcher` | `prometheus-operator/podmonitor-dispatcher.yaml` | Dispatcher Pod | `metrics` (9090) | `/metrics` |

Prometheus Operator の `serviceMonitorNamespaceSelector` / `podMonitorNamespaceSelector` が `cjob-system` namespace を監視対象に含んでいることを確認する。

適用後、Grafana の Explore 画面で `cjob_jobs_submitted_total` を検索し、メトリクスが表示されることを確認する。

#### Kueue メトリクス

Kueue メトリクスを Prometheus で収集するための ServiceMonitor を作成する。これがないと Grafana ダッシュボードの Kueue 関連パネルが表示されない。

```bash
kubectl apply --server-side -f https://github.com/kubernetes-sigs/kueue/releases/download/v0.16.4/prometheus.yaml
```

適用後、Grafana の Explore 画面で `kueue_pending_workloads` を検索し、メトリクスが表示されることを確認する。

### 15.2 ClusterQueue リソースメトリクスの有効化

Grafana ダッシュボードで CPU/GPU 使用率ゲージを表示するため、ClusterQueue リソースメトリクスを有効化する。この設定により `kueue_cluster_queue_resource_usage` / `kueue_cluster_queue_nominal_quota` メトリクスが Prometheus に公開される。

```bash
kubectl edit configmap kueue-manager-config -n kueue-system
```

`controller_manager_config.yaml` の `metrics` セクションに `enableClusterQueueResources: true` を追加する：

```yaml
metrics:
  enableClusterQueueResources: true
```

変更後、kueue-controller-manager を再起動する：

```bash
kubectl rollout restart deployment kueue-controller-manager -n kueue-system
```

有効化の確認は、Grafana の Explore 画面で `kueue_cluster_queue_resource_usage` を検索してメトリクスが表示されることで行う。

### 15.3 Kueue リソースの作成

Topology・ResourceFlavor・ClusterQueue の YAML はリポジトリに同梱していない。`nominalQuota`・`nodeLabels`・`nodeTaints`・flavor 名といった値は各クラスタのノード構成に依存し、デフォルト値をそのまま適用すると設定漏れや誤った quota での運用に繋がりかねないため、管理者が自環境に合わせて作成する運用としている。

テンプレートと設定例は [architecture/kueue.md](architecture/kueue.md) を参照する:

- §1 ResourceFlavor: 命名規則、テンプレート、CPU / GPU ノード用の設定例、Topology（§1.4）
- §2 ClusterQueue: テンプレート、flavor ごとの `nominalQuota` の設定方法、`queueingStrategy` / `preemption` の設計判断

LocalQueue は各 user namespace に作成するため、§11 の namespace 作成スクリプトで扱う（ここでは扱わない）。

作成した YAML は順に適用する:

```bash
# 管理者が作成したファイルのパスに読み替える
kubectl apply -f <path-to-topology.yaml>
kubectl apply -f <path-to-resource-flavor.yaml>
kubectl apply -f <path-to-cluster-queue.yaml>
```

参照される側から順に作成する（ClusterQueue は ResourceFlavor を、ResourceFlavor は Topology を参照するため）。`topologyName` は ClusterQueue に含める全 flavor の ResourceFlavor に設定する。1 つでも設定がないと、`topologyName` を設定した flavor のジョブがすべて admit されなくなる（[architecture/kueue.md](architecture/kueue.md) §1.4 参照）。適用後は `cjobctl cluster show-quota` で ClusterQueue の nominalQuota が期待通り設定されていることを確認する。後から flavor を追加する手順は §16.3 を参照。

---

## 16. 計算ノードの準備

計算ノードには共通キー `cjob.io/flavor` のラベルを付与し、値に flavor 名を設定する。このラベルは Kueue ResourceFlavor の `nodeLabels` および ConfigMap `RESOURCE_FLAVORS` の `label_selector` と一致させる。全 flavor で同一キーを使用することで、Kueue が cross-flavor の矛盾を検出し、誤った flavor へのスケジューリングを防止する。Taint の値は ConfigMap `cjob-config` の `JOB_NODE_TAINT` で設定する（デフォルト: `role=computing:NoSchedule`）。

**重要:** ConfigMap `JOB_NODE_TAINT`・Kueue ResourceFlavor の `nodeTaints`・ノードの Taint の 3 箇所は同じ値に統一する必要がある。不一致の場合、Job Pod がスケジュールされない。

**計算ノードは cjob 専用とする:** cjob のジョブと DaemonSet 以外の Pod を計算ノードに置かない（[architecture/prerequisites.md](architecture/prerequisites.md) §1 参照）。cjob 以外のワークロードとノードを共用する運用はサポートしない。Taint を省略できるのは、cjob 以外の Pod が置かれないことを別の方法（admission policy による制限など）で保証できる場合に限る。省略する場合は、`JOB_NODE_TAINT` を空文字列に設定し、Kueue ResourceFlavor の `nodeTaints` と `tolerations` を省略し、ノードへの Taint 付与を行わない。

### maxPods の調整

kubelet のデフォルト `maxPods` は 110 であり、大量の Job Pod を同時に起動する場合はこの上限に達する可能性がある。必要に応じて各計算ノードの kubelet 設定を変更する。

1. **kubelet 設定ファイルを編集する**（通常 `/var/lib/kubelet/config.yaml`）

   ```yaml
   maxPods: 135
   ```

2. **kubelet を再起動する**

   ```bash
   sudo systemctl restart kubelet
   ```

3. **反映を確認する**

   ```bash
   kubectl get node <node-name> -o jsonpath='{.status.capacity.pods}'
   ```

**注意:**

- ノードの全 CPU コアを Job Pod に割り当てようとしても、DaemonSet Pod（calico-node, kube-proxy 等）の CPU request 分だけ実際に使用可能なコア数は減る。安定運用のためにシステム用として 2〜4 コア程度を確保することを推奨する。
- Pod CIDR のサイズが maxPods 以上をカバーできることを確認する（`/24` = 256 IP なら問題ない）。
- kubeadm 環境の場合、`kubeadm upgrade` 時にローカル設定が上書きされるため、`kube-system` の ConfigMap `kubelet-config` にも `maxPods` を設定しておく。ただし ConfigMap の変更は全ノードに影響する。特定の計算ノードにのみ適用したい場合は、ConfigMap は変更せず、対象ノードのローカル設定のみを編集し、`kubeadm upgrade` のたびに再設定する運用とする。

### 16.1 CPU ノード

```bash
# CPU 計算ノードにラベルと Taint を付与する
kubectl label node <node-name> cjob.io/flavor=cpu
kubectl taint node <node-name> role=computing:NoSchedule

# 確認
kubectl get nodes -l cjob.io/flavor=cpu
```

### 16.2 GPU ノード

GPU ノードには CPU ノードと同じキー `cjob.io/flavor` を使用し、値に GPU flavor 名を設定する。Taint は CPU ノードと同じ値を使用する。

```bash
# GPU ノードにラベルと Taint を付与する
kubectl label node <gpu-node-name> cjob.io/flavor=gpu
kubectl taint node <gpu-node-name> role=computing:NoSchedule

# 確認
kubectl get nodes -l cjob.io/flavor=gpu
```

ノードの振り分けは共通キー `cjob.io/flavor` のラベル値で制御される。Dispatcher が flavor の `label_selector` を K8s Job の `nodeSelector` として設定し、Kueue がそれにマッチする ResourceFlavor の `nodeLabels` に基づいてノードにスケジュールする。

計算ノードを追加・撤去した場合、Watcher が `node_resources` テーブルを自動的に同期するため、Dispatcher や Submit API の設定変更は不要である。

### 16.3 新しい ResourceFlavor の追加手順

異なる CPU アーキテクチャや異なる GPU モデルのノードを追加する場合、以下の手順で新しい flavor を作成する。

#### 1. ノードにラベルと Taint を付与する

```bash
kubectl label node <node-name> cjob.io/flavor=<flavor名>    # 例: cjob.io/flavor=gpu-h100
kubectl taint node <node-name> role=computing:NoSchedule
```

#### 2. Kueue ResourceFlavor を作成する

```yaml
apiVersion: kueue.x-k8s.io/v1beta2
kind: ResourceFlavor
metadata:
  name: <flavor名>         # 例: gpu-h100（DB の flavor 値と一致させる）
spec:
  nodeLabels:
    cjob.io/flavor: "<flavor名>"    # ステップ 1 で付与したラベルと一致させる
  topologyName: cjob-topology       # 必須（既存の flavor と同じ Topology を指定する）
  nodeTaints:
    - key: "role"
      value: "computing"
      effect: "NoSchedule"
  tolerations:
    - key: "role"
      operator: "Equal"
      value: "computing"
      effect: "NoSchedule"
```

**重要:** `topologyName` を設定せずにステップ 3 に進むと、既存の flavor のジョブもすべて admit されなくなる（[architecture/kueue.md](architecture/kueue.md) §1.4 参照）。`topologyName` を設定すると、以後 `spec` は変更できない。変更する場合は [operations.md](operations.md) §8.7 の手順で作り直す。ステップ 3 の前に、全 flavor の `TOPOLOGYNAME` に値があることを確認する。

```bash
kubectl get resourceflavors -o custom-columns=NAME:.metadata.name,TOPOLOGYNAME:.spec.topologyName
```

#### 3. ClusterQueue に flavor を追加する

```bash
kubectl edit clusterqueue cjob-cluster-queue
```

`spec.resourceGroups[0].flavors` に新しい flavor のエントリを追加する。GPU リソースを持たない flavor は `nvidia.com/gpu` の nominalQuota を `"0"` に設定する。

#### 4. ConfigMap `RESOURCE_FLAVORS` に定義を追加する

```bash
# cjobctl が利用できる場合はこちらを推奨（構造バリデーションが働く）
cjobctl config set RESOURCE_FLAVORS --from-file flavors.json

# cjobctl を使わない場合
kubectl edit configmap cjob-config -n cjob-system
```

`RESOURCE_FLAVORS` の JSON 配列に新しい flavor 定義を追加する。GPU を持つ flavor は `gpu_resource_name` を指定する。その flavor のジョブを投入 Pod とは別のイメージで実行する場合は `image` を指定する（設定前の確認事項は [operations.md](operations.md) §8.4.1 を参照）。`kubectl edit` で直接編集した場合は `cjobctl config set` の構造バリデーション（[resources.md](architecture/resources.md) の「`RESOURCE_FLAVORS` のスキーマ制約」）を通らないため、未知フィールドを含む定義はコンポーネントの再起動時に初めて起動失敗として表面化する。

```json
{"name": "gpu-h100", "label_selector": "cjob.io/flavor=gpu-h100", "gpu_resource_name": "nvidia.com/gpu", "image": "your-registry/cjob-cuda:2.1.0"}
```

#### 5. コンポーネントを再起動する

```bash
kubectl rollout restart deployment submit-api dispatcher watcher -n cjob-system
```

#### 6. 動作確認

```bash
# ノード同期の確認（次回の同期サイクルで反映される）
cjobctl cluster resources

# nominalQuota の確認
cjobctl cluster show-quota

# ジョブ投入の確認
cjob add --flavor <flavor名> -- echo hello
```

---

## 17. Grafana ダッシュボードのセットアップ

ユーザー向けクラスタ状況確認用の Grafana ダッシュボードを配置する。詳細な設計は [monitoring.md](architecture/monitoring.md) を参照。

### 17.1 前提条件

- Kueue メトリクスの Prometheus scrape が設定されていること（§15.1 参照）
- Kueue の ClusterQueue リソースメトリクスが有効化されていること（§15.2 参照）

### 17.2 PostgreSQL 読み取り専用ユーザーの作成

Grafana から CJob の PostgreSQL に接続するための読み取り専用ユーザーを作成する。

```bash
kubectl exec -it postgres-0 -n cjob-system -- psql -U cjob -d cjob
```

```sql
CREATE ROLE grafana_reader LOGIN PASSWORD '<secure-password>';
GRANT CONNECT ON DATABASE cjob TO grafana_reader;
GRANT USAGE ON SCHEMA public TO grafana_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO grafana_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO grafana_reader;
```

### 17.3 Grafana データソースの追加

Grafana に PostgreSQL データソースを追加する（Prometheus が未登録の場合はそちらも追加する）。

1. Grafana UI で `Connections` > `Data sources` を開く
2. `Add data source` をクリックし、`PostgreSQL` を選択する
3. 以下の値を入力する：

| 項目 | 値 |
|---|---|
| Name | `CJob DB` |
| Host URL | `postgres.cjob-system.svc.cluster.local:5432` |
| Database name | `cjob` |
| Username | `grafana_reader` |
| Password | §17.2 で設定したパスワード |
| TLS/SSL Mode | `disable`（クラスタ内通信のため） |

4. `Save & test` をクリックし、`Database Connection OK` と表示されることを確認する

**注意:** Grafana が `cjob-system` namespace 外で動作している場合でも、クラスタ内 DNS（`<service>.<namespace>.svc.cluster.local`）で到達可能であれば上記の Host URL を使用できる。クラスタ外の Grafana から接続する場合は、NodePort や Ingress 等で PostgreSQL に到達可能な経路を設定すること。

### 17.4 Grafana ユーザーのロール制限

`grafana_reader` は全テーブルの `SELECT` 権限を持つため、Grafana 上で任意の SQL を実行できるユーザーは `jobs` テーブルの `env_json` カラム（ジョブ投入時の環境変数）を直接読み取れる。他ユーザーの環境変数にはシークレットが含まれる可能性があるため、一般ユーザーには Grafana の **Viewer** ロールのみを付与し、ダッシュボードの編集や Explore（任意 SQL 実行）へのアクセスを制限すること。

### 17.5 ダッシュボードのインポート

`k8s/base/grafana/dashboard-user.json` を Grafana UI からインポートする。

1. Grafana UI で `Dashboards` > `Import` を開く
2. `Upload dashboard JSON file` で `dashboard-user.json` を選択する
3. データソースの選択画面で、`Prometheus` と `CJob DB` をそれぞれ環境のデータソースに紐づける
4. `Import` を実行する

---

## 18. 初期セットアップ手順

新規クラスタへの初回セットアップ手順。§16 の計算ノード準備が完了していることが前提。

```bash
# 1. Secret の作成（Kustomize 管理対象外のため手動で作成する）
kubectl create namespace cjob-system
kubectl create secret generic postgres-secret -n cjob-system \
  --from-literal=POSTGRES_USER=cjob \
  --from-literal=POSTGRES_PASSWORD='<password>' \
  --from-literal=POSTGRES_DB=cjob

# 2. overlay の準備
# k8s/overlay-example/ をリポジトリ外にコピーし、環境に合わせて編集する
# - kustomization.yaml: base の ?ref=（バージョン）、image 名・タグ、StorageClass
# - configmap-cjob-config.yaml: チューニングしたい ConfigMap の値
cp -r k8s/overlay-example /path/to/my-overlay
# resources の ?ref= と images の newTag は同じバージョンに揃える

# 3. システムコンポーネント image のビルドと push
read -r VERSION < VERSION
docker build -t your-registry/cjob-submit-api:${VERSION} -f server/Dockerfile.api server/
docker build -t your-registry/cjob-dispatcher:${VERSION} -f server/Dockerfile.dispatcher server/
docker build -t your-registry/cjob-watcher:${VERSION} -f server/Dockerfile.watcher server/
docker push your-registry/cjob-submit-api:${VERSION}
docker push your-registry/cjob-dispatcher:${VERSION}
docker push your-registry/cjob-watcher:${VERSION}
# Job Pod（runtime image）は your-registry/cjob-jupyter:2.1.0 を使用する（別途管理）

# 4. Kustomize で全リソースをデプロイ
kubectl apply -k /path/to/my-overlay

# DB スキーマの初期化:
# postgres-schema ConfigMap の schema.sql が /docker-entrypoint-initdb.d/ にマウントされ、
# PostgreSQL 初回起動時に自動実行される。
# IF NOT EXISTS を使用しているため再デプロイ時も安全に再実行できる。

# 5. Kueue リソースの作成
#    Kueue は §15 の設定（integrations と featureGates）でインストールしておく。
#    Topology / ResourceFlavor / ClusterQueue の YAML は環境依存のため管理者が作成する。
#    §15.3 および architecture/kueue.md のテンプレートを参照。
kubectl apply -f <path-to-topology.yaml>
kubectl apply -f <path-to-resource-flavor.yaml>
kubectl apply -f <path-to-cluster-queue.yaml>

# 6. Kyverno のインストールとイメージ制限ポリシーの適用
helm repo add kyverno https://kyverno.github.io/kyverno/
helm repo update
helm upgrade kyverno kyverno/kyverno -n kyverno --install --create-namespace --version 3.7.1
kubectl apply -f policies/restrict-job-image.yaml

# 7. 各ユーザーの namespace 作成（引数: <namespace名> <ユーザー名>）
#    スクリプトは §11 の内容を保存したもの（リポジトリには含まれていない）
<path-to>/create-user-namespace.sh user-alice alice
<path-to>/create-user-namespace.sh user-bob bob

# 8. CLI バイナリの配置（§4.1 参照）
# cjobctl のビルドは build.md「管理 CLI（cjobctl）のビルド」を参照
cargo build --release --target x86_64-unknown-linux-musl --manifest-path cli/Cargo.toml
cjobctl cli deploy --binary ./cli/target/x86_64-unknown-linux-musl/release/cjob --version ${VERSION}
```
