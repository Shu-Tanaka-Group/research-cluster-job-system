#!/usr/bin/env bash
# Start cjob on a disposable local cluster and check that it works.
# See docs/testing.md section 3.
#
# Usage: scripts/verify-local-cluster.sh {all|up|check|down|kubectl <args>}
#
# Every kubectl call goes through k(), which only uses the dedicated kubeconfig.
# Do not call kubectl or colima directly: without KUBECONFIG both of them use
# ~/.kube/config, which may point to a live cluster.
#
# Must run on bash 3.2 (macOS default).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OVERLAY="$REPO_ROOT/k8s/overlay-local-verify"
STATE_DIR="$REPO_ROOT/.local-verify"
VERIFY_KUBECONFIG="$STATE_DIR/kubeconfig"

PROFILE="cjob-verify"
# Colima uses this name for the VM, the node, and the docker / kubectl contexts
CONTEXT="colima-$PROFILE"

# First version checked to write the kubeconfig only to $KUBECONFIG
MIN_COLIMA_VERSION="0.10.3"
K3S_VERSION="${K3S_VERSION:-v1.36.4+k3s1}"
# Keep in sync with docs/deployment.md section 15
KUEUE_VERSION="v0.16.4"
STABLE_SECONDS="${STABLE_SECONDS:-60}"

# A cycle takes about DISPATCH_BUDGET_CHECK_INTERVAL_SEC (10 s). Must be shorter
# than STABLE_SECONDS, so that a loop stuck in the first cycle is detected.
MAX_LOOP_AGE=45

NS="cjob-system"
USER_NS="verify-user"
COMPONENTS="submit-api dispatcher watcher"
IMAGE_TAG="local-verify"

log() { printf '\n==> %s\n' "$*"; }
ok() { printf '  ok: %s\n' "$*"; }
die() {
    printf '\nerror: %s\n' "$*" >&2
    exit 1
}

k() { KUBECONFIG="$VERIFY_KUBECONFIG" kubectl --context "$CONTEXT" "$@"; }
d() { env -u DOCKER_HOST docker --context "$CONTEXT" "$@"; }
colima_verify() { KUBECONFIG="$VERIFY_KUBECONFIG" colima "$@" --profile "$PROFILE"; }

# --- safety -----------------------------------------------------------------

check_tools() {
    local tool version
    for tool in colima docker kubectl curl; do
        command -v "$tool" >/dev/null || die "$tool not found"
    done
    version="$(colima version | awk '/^colima version/ {print $3}')"
    version="${version#v}"
    if [ "$(printf '%s\n%s\n' "$MIN_COLIMA_VERSION" "$version" | sort -V | head -n 1)" != "$MIN_COLIMA_VERSION" ]; then
        die "colima $MIN_COLIMA_VERSION or later is required (found: ${version:-unknown})"
    fi
}

# Abort unless the dedicated kubeconfig points to the local verification cluster.
assert_verify_cluster() {
    local server nodes
    [ -s "$VERIFY_KUBECONFIG" ] || die "$VERIFY_KUBECONFIG not found. Run '$0 down' and then '$0 up'"
    server="$(k config view --minify -o jsonpath='{.clusters[0].cluster.server}')"
    case "$server" in
        https://127.0.0.1:*) ;;
        *) die "refusing to continue: API server is '$server', not 127.0.0.1" ;;
    esac
    # No stdin, because kubectl prompts for credentials when it has none
    nodes="$(k get nodes --request-timeout=10s -o jsonpath='{.items[*].metadata.name}' </dev/null)" ||
        die "cannot reach the verification cluster. Run '$0 up'"
    [ "$nodes" = "$CONTEXT" ] || die "refusing to continue: nodes are '$nodes', expected '$CONTEXT'"
}

# --- up ---------------------------------------------------------------------

start_cluster() {
    log "Starting Colima profile $PROFILE (k3s $K3S_VERSION)"
    mkdir -p "$STATE_DIR"
    chmod 700 "$STATE_DIR"
    # --activate=false: keep the current docker / kubectl contexts
    # --template=false: do not inherit the user's default settings
    colima_verify start \
        --kubernetes --kubernetes-version "$K3S_VERSION" \
        --runtime docker --cpus 4 --memory 8 --disk 40 \
        --mount none --activate=false --ssh-config=false --template=false
    assert_verify_cluster
    k wait --for=condition=Ready "node/$CONTEXT" --timeout=180s
    k label node "$CONTEXT" cjob.io/flavor=cpu --overwrite
}

build_image() {
    d build -t "cjob-$1:$IMAGE_TAG" -f "$REPO_ROOT/server/Dockerfile.$2" "$REPO_ROOT/server"
}

build_images() {
    local c failed="" api_pid dispatcher_pid watcher_pid
    log "Building images"
    build_image submit-api api >"$STATE_DIR/build-submit-api.log" 2>&1 &
    api_pid=$!
    build_image dispatcher dispatcher >"$STATE_DIR/build-dispatcher.log" 2>&1 &
    dispatcher_pid=$!
    build_image watcher watcher >"$STATE_DIR/build-watcher.log" 2>&1 &
    watcher_pid=$!
    wait "$api_pid" || failed="$failed submit-api"
    wait "$dispatcher_pid" || failed="$failed dispatcher"
    wait "$watcher_pid" || failed="$failed watcher"
    for c in $failed; do
        tail -n 40 "$STATE_DIR/build-$c.log" >&2
    done
    [ -z "$failed" ] || die "failed to build:$failed"
    ok "built the images for $COMPONENTS"
}

install_kueue() {
    local manifest="$STATE_DIR/kueue-$KUEUE_VERSION.yaml"
    log "Installing Kueue $KUEUE_VERSION"
    curl -fsSL -o "$manifest.orig" \
        "https://github.com/kubernetes-sigs/kueue/releases/download/$KUEUE_VERSION/manifests.yaml"
    # Keep only batch/job, as in docs/deployment.md section 15. Otherwise Kueue
    # also manages the submit-client Pod.
    awk '
        /^ *frameworks:$/ { in_list = 1; print; next }
        in_list && /^ *- / { if ($0 ~ /"batch\/job"/) { print; kept++ } next }
        { in_list = 0; print }
        END { exit kept == 1 ? 0 : 1 }
    ' "$manifest.orig" >"$manifest" || die "unexpected integrations.frameworks in the Kueue manifest"
    k apply --server-side -f "$manifest" >/dev/null
    k -n kueue-system rollout status deployment/kueue-controller-manager --timeout=300s
}

apply_cluster_resources() {
    local i
    log "Creating Kueue resources and the user namespace"
    # The Kueue webhook can refuse connections for a while after the rollout
    for i in 1 2 3 4 5 6 7 8 9 10 11 12; do
        if k apply -f "$OVERLAY/cluster-resources.yaml"; then
            k -n "$USER_NS" wait --for=condition=Ready pod/submit-client --timeout=120s
            return
        fi
        echo "  retrying ($i)"
        sleep 5
    done
    die "could not create the cluster resources"
}

cmd_up() {
    check_tools
    start_cluster
    build_images
    install_kueue
    apply_cluster_resources
}

# --- check ------------------------------------------------------------------

pod_names() { k -n "$NS" get pods -l "app=$1" -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}'; }

restart_components() {
    local c
    for c in $COMPONENTS; do
        k -n "$NS" rollout restart "deployment/$c"
    done
}

# Wait until every component is Ready and the Pods of older revisions are gone.
wait_components() {
    local c want i
    for c in $COMPONENTS; do
        k -n "$NS" rollout status "deployment/$c" --timeout=180s
        want="$(k -n "$NS" get deployment "$c" -o jsonpath='{.spec.replicas}')"
        i=0
        while [ "$(pod_names "$c" | grep -c .)" != "$want" ]; do
            i=$((i + 1))
            [ "$i" -le 60 ] || die "old Pods of $c did not terminate"
            sleep 2
        done
    done
}

apply_overlay() { k apply -k "$OVERLAY" >/dev/null; }

deploy_cjob() {
    local i=0
    log "Applying the overlay"
    apply_overlay
    k -n "$NS" rollout status statefulset/postgres --timeout=300s
    # Over TCP, because the temporary server that runs initdb only listens on a
    # Unix socket
    until k -n "$NS" exec postgres-0 -- \
        env PGPASSWORD=local-verify psql -h 127.0.0.1 -U cjob -d cjob -qtAc 'SELECT 1 FROM jobs LIMIT 1' >/dev/null 2>&1; do
        i=$((i + 1))
        [ "$i" -le 60 ] || die "PostgreSQL did not become ready"
        sleep 2
    done
    # Components started before PostgreSQL was ready may have crashed. Restart
    # them so that logs and restart counts start from a clean state.
    restart_components
    wait_components
}

# Print "<pod> <restart count>" for every component Pod.
pod_restarts() {
    k -n "$NS" get pods -l "app in (submit-api, dispatcher, watcher)" \
        -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.containerStatuses[0].restartCount}{"\n"}{end}' | sort
}

component_logs() {
    local pod
    for pod in $(pod_names "$1"); do
        k -n "$NS" logs "$pod" --tail=-1 || return 1
    done
}

check_job() {
    log "[2] Running a job"
    k -n "$USER_NS" exec -i submit-client -- python - <"$OVERLAY/smoke_job.py"
    ok "the job succeeded"
}

# The time spent on the job counts toward STABLE_SECONDS.
check_stable() {
    local before="$1" started="$2" after remaining
    log "[1] Checking that no component restarts for ${STABLE_SECONDS}s"
    remaining=$((STABLE_SECONDS - (SECONDS - started)))
    [ "$remaining" -le 0 ] || sleep "$remaining"
    after="$(pod_restarts)"
    [ "$before" = "$after" ] || die "Pods changed or restarted. before:
$before
after:
$after"
    if printf '%s\n' "$after" | grep -qv ' 0$'; then
        die "Pods have restarted:
$after"
    fi
    wait_components
    ok "all components are Ready without restarts"
}

# The livenessProbe needs up to 210 seconds to notice a stuck main loop. Check
# the file that the loop touches instead, and run the probe command itself once.
check_main_loops() {
    local c probe age
    for c in dispatcher watcher; do
        probe="$(k -n "$NS" get deployment "$c" \
            -o jsonpath='{.spec.template.spec.containers[0].livenessProbe.exec.command[2]}')"
        [ -n "$probe" ] || die "$c has no livenessProbe command"
        k -n "$NS" exec "deployment/$c" -- sh -c "$probe" || die "the livenessProbe of $c fails"
        age="$(k -n "$NS" exec "deployment/$c" -- \
            sh -c 'echo $(( $(date +%s) - $(stat -c %Y /tmp/liveness) ))')"
        [ "$age" -lt "$MAX_LOOP_AGE" ] || die "the main loop of $c has not finished a cycle for ${age}s"
        ok "the main loop of $c is running (last cycle ${age}s ago)"
    done
}

# Filter stdin to the WARNING and higher lines and the tracebacks.
log_problems() { grep -E -A 40 '(^| )(WARNING|ERROR|CRITICAL)[: ]|^Traceback' || true; }

check_logs() {
    local c logs bad
    log "[3] Checking logs"
    for c in $COMPONENTS; do
        logs="$(component_logs "$c")"
        [ -n "$logs" ] || die "$c has no logs"
        bad="$(printf '%s\n' "$logs" | log_problems)"
        [ -z "$bad" ] || die "$c logged problems:
$bad"
        ok "$c has no warnings or errors"
    done
}

check_optional_keys() {
    local c flavors logs
    log "[4] Starting without the optional ConfigMap keys"
    flavors="$(k -n "$NS" get configmap cjob-config -o jsonpath='{.data.RESOURCE_FLAVORS}')"
    k -n "$NS" create configmap cjob-config --from-literal=RESOURCE_FLAVORS="$flavors" \
        --save-config --dry-run=client -o yaml | k replace -f -
    restart_components
    wait_components
    for c in $COMPONENTS; do
        logs="$(component_logs "$c")"
        case "$logs" in
            *"Config keys not set in ConfigMap"*) ok "$c started with a warning" ;;
            *) die "$c did not warn about the missing keys" ;;
        esac
    done
}

check_required_key() {
    local c i waiting
    log "[5] Starting without RESOURCE_FLAVORS"
    apply_overlay
    k -n "$NS" patch configmap cjob-config --type=json \
        -p '[{"op": "remove", "path": "/data/RESOURCE_FLAVORS"}]'
    restart_components
    for c in $COMPONENTS; do
        i=0
        while :; do
            waiting="$(k -n "$NS" get pods -l "app=$c" \
                -o jsonpath='{range .items[*]}{.status.containerStatuses[0].state.waiting.reason}{" "}{.status.containerStatuses[0].state.waiting.message}{"\n"}{end}')"
            case "$waiting" in
                *CreateContainerConfigError*RESOURCE_FLAVORS*) break ;;
            esac
            i=$((i + 1))
            [ "$i" -le 30 ] || die "$c did not stop with CreateContainerConfigError"
            sleep 2
        done
        ok "$c stops with CreateContainerConfigError"
    done
}

show_state() {
    local c
    log "State at the time of failure"
    for c in $COMPONENTS; do
        echo "--- problems in the $c log (last 60 lines)"
        component_logs "$c" | log_problems | tail -n 60 || true
    done
    k -n "$NS" get pods -o wide || true
    k -n "$USER_NS" get jobs,pods || true
    k -n "$NS" get events --sort-by=.lastTimestamp | tail -n 20 || true
    echo
    echo "The cluster is still running. Investigate with '$0 kubectl ...', then run '$0 down'."
}

cmd_check() {
    local before started
    check_tools
    [ "$STABLE_SECONDS" -gt "$MAX_LOOP_AGE" ] || die "STABLE_SECONDS must be greater than $MAX_LOOP_AGE"
    assert_verify_cluster
    trap '[ $? -eq 0 ] || show_state >&2' EXIT
    deploy_cjob
    before="$(pod_restarts)"
    started=$SECONDS
    check_job
    check_stable "$before" "$started"
    check_main_loops
    check_logs
    check_optional_keys
    check_required_key
    trap - EXIT
    log "All checks passed"
}

# --- down -------------------------------------------------------------------

cmd_down() {
    local colima_kube_dir="$HOME/.kube/.$CONTEXT"
    check_tools
    log "Deleting Colima profile $PROFILE"
    mkdir -p "$STATE_DIR"
    if ! colima_verify delete --data --force >"$STATE_DIR/down.log" 2>&1; then
        tail -n 40 "$STATE_DIR/down.log" >&2
        die "failed to delete the Colima profile"
    fi
    # Working copies of the dedicated kubeconfig that Colima leaves behind
    rm -f "$colima_kube_dir"/colima-temp "$colima_kube_dir"/config-bak-*
    if [ -d "$colima_kube_dir" ]; then
        rmdir "$colima_kube_dir"
    fi
    rm -rf "$STATE_DIR"
}

case "${1:-}" in
    all)
        cmd_up
        cmd_check
        cmd_down
        ;;
    up) cmd_up ;;
    check)
        cmd_check
        # Leave a working cluster behind for further use
        deploy_cjob
        ;;
    down) cmd_down ;;
    kubectl)
        shift
        assert_verify_cluster
        k "$@"
        ;;
    *)
        echo "usage: $0 {all|up|check|down|kubectl <args>}" >&2
        exit 2
        ;;
esac
