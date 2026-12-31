#!/usr/bin/env bash
# Start cjob on a disposable local cluster and check that it works.
# See docs/testing.md section 3.
#
# Usage: scripts/verify-local-cluster.sh {all|up|check|down|kubectl <args>|cjobctl <args>}
#
# Every kubectl call goes through k(), which only uses the dedicated kubeconfig.
# Do not call kubectl, colima, or cjobctl directly: without KUBECONFIG they use
# ~/.kube/config, which may point to a live cluster.
#
# Must run on bash 3.2 (macOS default).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OVERLAY="$REPO_ROOT/k8s/overlay-local-verify"
STATE_DIR="$REPO_ROOT/.local-verify"
VERIFY_KUBECONFIG="$STATE_DIR/kubeconfig"

PROFILE="cjob-verify"
# Colima uses this name for the VM, the node, and the kubectl context
CONTEXT="colima-$PROFILE"

# First version confirmed to write the kubeconfig only to $KUBECONFIG
MIN_COLIMA_VERSION="0.10.3"
K3S_VERSION="${K3S_VERSION:-v1.36.4+k3s1}"
# Must match docs/deployment.md section 15 (checked by
# server/tests/test_deployment_config.py)
KUEUE_VERSION="v0.16.4"
KUEUE_FEATURE_GATES="{TASFailedNodeReplacementFailFast: false, TASReplaceNodeOnPodTermination: false}"
STABLE_SECONDS="${STABLE_SECONDS:-60}"

# Must be shorter than STABLE_SECONDS, so that a loop stuck in the first cycle is
# detected, and well above DISPATCH_BUDGET_CHECK_INTERVAL_SEC (checked by
# server/tests/test_deployment_config.py).
MAX_LOOP_AGE=45
# About two cycles
OPTIONAL_KEYS_SECONDS=20

NS="cjob-system"
USER_NS="verify-user"
COMPONENTS="submit-api dispatcher watcher"
IMAGE_TAG="local-verify"
# Build context inside the VM
VM_BUILD_DIR="/tmp/cjob-server"
MISSING_KEYS_WARNING="Config keys not set in ConfigMap"

log() { printf '\n==> %s\n' "$*"; }
ok() { printf '  ok: %s\n' "$*"; }
die() {
    printf '\nerror: %s\n' "$*" >&2
    exit 1
}

# retry <attempts> <interval> <command...>
retry() {
    local attempts="$1" interval="$2" i
    shift 2
    for ((i = 1; i <= attempts; i++)); do
        if "$@"; then
            return
        fi
        sleep "$interval"
    done
    return 1
}

k() { KUBECONFIG="$VERIFY_KUBECONFIG" kubectl --context "$CONTEXT" "$@"; }
colima_verify() { KUBECONFIG="$VERIFY_KUBECONFIG" colima --profile "$PROFILE" "$@"; }
vm() { colima_verify ssh -- "$@"; }
n() { colima_verify nerdctl -- --namespace k8s.io "$@"; }

# --- safety -----------------------------------------------------------------

check_tools() {
    local tool version
    for tool in colima kubectl curl; do
        command -v "$tool" >/dev/null || die "$tool not found"
    done
    version="$(colima version | awk '/^colima version/ {print $3}')"
    version="${version#v}"
    if ! printf '%s\n%s\n' "$MIN_COLIMA_VERSION" "$version" | sort -V -C; then
        die "colima $MIN_COLIMA_VERSION or later is required (found: ${version:-unknown})"
    fi
}

assert_local_server() {
    local server
    [ -s "$VERIFY_KUBECONFIG" ] || die "$VERIFY_KUBECONFIG not found. Run '$0 down' and then '$0 up'"
    server="$(k config view --minify -o jsonpath='{.clusters[0].cluster.server}')"
    case "$server" in
        https://127.0.0.1:*) ;;
        *) die "refusing to continue: API server is '$server', not 127.0.0.1" ;;
    esac
}

# No stdin, because kubectl prompts for credentials when it has none
node_names() { k get nodes --request-timeout=10s -o jsonpath='{.items[*].metadata.name}' </dev/null; }

has_node() { [ -n "$(node_names)" ]; }

# Abort unless the dedicated kubeconfig points to the local verification cluster.
assert_verify_cluster() {
    local nodes
    assert_local_server
    nodes="$(node_names)" ||
        die "cannot reach the verification cluster. Run '$0 up'"
    [ "$nodes" = "$CONTEXT" ] || die "refusing to continue: nodes are '$nodes', expected '$CONTEXT'"
}

# --- up ---------------------------------------------------------------------

start_cluster() {
    log "Starting Colima profile $PROFILE (k3s $K3S_VERSION)"
    mkdir -p "$STATE_DIR"
    chmod 700 "$STATE_DIR"
    # --runtime containerd: with docker, the Watcher cannot tell that a container
    # failed to start (docs/architecture/watcher.md section 3)
    # --activate=false: keep the current docker / kubectl contexts
    # --template=false: do not inherit the user's default settings
    colima_verify start \
        --kubernetes --kubernetes-version "$K3S_VERSION" \
        --runtime containerd --cpus 4 --memory 8 --disk 40 \
        --mount none --activate=false --ssh-config=false --template=false
    # The node may not be registered yet when colima returns
    assert_local_server
    retry 30 2 has_node || die "the node was not registered"
    assert_verify_cluster
    k wait --for=condition=Ready "node/$CONTEXT" --timeout=180s
    k label node "$CONTEXT" cjob.io/flavor=cpu --overwrite
}

# The VM cannot read the host's files (--mount none).
copy_build_context() {
    vm rm -rf "$VM_BUILD_DIR"
    vm mkdir "$VM_BUILD_DIR"
    # Without the macOS extended attributes, which the tar in the VM warns about
    (cd "$REPO_ROOT/server" &&
        COPYFILE_DISABLE=1 tar --no-xattrs --exclude __pycache__ -cf - \
            pyproject.toml uv.lock src Dockerfile.*) |
        vm tar -xf - -C "$VM_BUILD_DIR"
}

# Build in the containerd namespace that k3s uses, so that no registry is needed.
build_image() {
    n build -t "cjob-$1:$IMAGE_TAG" \
        -f "$VM_BUILD_DIR/Dockerfile.${1#submit-}" "$VM_BUILD_DIR"
}

install_kueue() {
    local manifest="$STATE_DIR/kueue-$KUEUE_VERSION.yaml"
    curl -fsSL -o "$manifest.orig" \
        "https://github.com/kubernetes-sigs/kueue/releases/download/$KUEUE_VERSION/manifests.yaml"
    # Configure Kueue as in docs/deployment.md section 15. With frameworks other
    # than batch/job, Kueue would also manage the submit-client Pod.
    awk -v gates="$KUEUE_FEATURE_GATES" '
        /^ *kind: Configuration$/ { print; sub(/kind:.*/, "featureGates: " gates); configs++ }
        /^ *frameworks:$/ { in_list = 1; print; next }
        in_list && /^ *- / { if ($0 ~ /"batch\/job"/) { print; kept++ } next }
        { in_list = 0; print }
        END { exit kept == 1 && configs == 1 ? 0 : 1 }
    ' "$manifest.orig" >"$manifest" || die "unexpected controller_manager_config.yaml in the Kueue manifest"
    k apply --server-side -f "$manifest" >/dev/null
    k -n kueue-system rollout status deployment/kueue-controller-manager --timeout=300s
}

# Build the images and install Kueue in parallel.
prepare_cluster() {
    local c job jobs="" failed=""
    log "Building images and installing Kueue $KUEUE_VERSION"
    copy_build_context
    for c in $COMPONENTS; do
        build_image "$c" >"$STATE_DIR/build-$c.log" 2>&1 &
        jobs="$jobs build-$c:$!"
    done
    install_kueue >"$STATE_DIR/install-kueue.log" 2>&1 &
    jobs="$jobs install-kueue:$!"

    for job in $jobs; do
        wait "${job#*:}" || failed="$failed ${job%%:*}"
    done
    for job in $failed; do
        echo "--- $job (last 40 lines)" >&2
        tail -n 40 "$STATE_DIR/$job.log" >&2
    done
    [ -z "$failed" ] || die "failed:$failed"
    ok "built the images for $COMPONENTS and installed Kueue"
}

apply_cluster_resources() {
    log "Creating Kueue resources and the user namespace"
    # The Kueue webhook can refuse connections for a while after the rollout
    retry 12 5 k apply -f "$OVERLAY/cluster-resources.yaml" ||
        die "could not create the cluster resources"
    k -n "$USER_NS" wait --for=condition=Ready pod/submit-client --timeout=120s
}

cmd_up() {
    check_tools
    start_cluster
    prepare_cluster
    apply_cluster_resources
}

# --- check ------------------------------------------------------------------

restart_components() {
    local c
    for c in $COMPONENTS; do
        k -n "$NS" rollout restart "deployment/$c"
    done
}

has_only_wanted_pods() {
    local want pods
    want="$(k -n "$NS" get deployment "$1" -o jsonpath='{.spec.replicas}')"
    pods="$(k -n "$NS" get pods -l "app=$1" -o name)"
    [ "$(printf '%s\n' "$pods" | grep -c .)" = "$want" ]
}

# Wait until every component is Ready and the Pods of older revisions are gone.
wait_components() {
    local c
    for c in $COMPONENTS; do
        k -n "$NS" rollout status "deployment/$c" --timeout=180s
        retry 60 2 has_only_wanted_pods "$c" || die "old Pods of $c did not terminate"
    done
}

apply_overlay() { k apply -k "$OVERLAY" >/dev/null; }

# Over TCP, because the temporary server that runs initdb only listens on a Unix
# socket.
has_schema() {
    k -n "$NS" exec postgres-0 -- sh -c \
        'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -qtAc "SELECT 1 FROM jobs LIMIT 1"' \
        >/dev/null 2>&1
}

# After a failed schema script, PostgreSQL restarts and skips the rest of it.
assert_postgres_not_restarted() {
    local restarts
    restarts="$(k -n "$NS" get pod postgres-0 -o jsonpath='{.status.containerStatuses[0].restartCount}')"
    [ "$restarts" = 0 ] ||
        die "PostgreSQL has restarted ($restarts times), so the schema may be incomplete. Check its previous log, then run '$0 down' and '$0 up'"
}

deploy_cjob() {
    log "Applying the overlay"
    apply_overlay
    k -n "$NS" rollout status statefulset/postgres --timeout=300s
    retry 60 2 has_schema || die "PostgreSQL did not become ready"
    assert_postgres_not_restarted
    # Components started before PostgreSQL was ready may have crashed. Restart
    # them so that logs and restart counts start from a clean state.
    restart_components
    wait_components
}

# Print "<pod> <restart count>" for every component Pod.
pod_restarts() {
    k -n "$NS" get pods -l "app in (${COMPONENTS// /,})" \
        -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.containerStatuses[0].restartCount}{"\n"}{end}' | sort
}

component_logs() { k -n "$NS" logs -l "app=$1" --tail=-1; }

check_jobs() {
    log "[2] Running jobs"
    k -n "$USER_NS" exec -i submit-client -- python - <"$OVERLAY/smoke_job.py"
    ok "the jobs finished and added usage as expected"
    assert_topology_assigned
}

# Kueue also admits the jobs when Topology Aware Scheduling is not in effect.
assert_topology_assigned() {
    local levels
    levels="$(k -n "$USER_NS" get workloads \
        -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.admission.podSetAssignments[0].topologyAssignment.levels[*]}{"\n"}{end}')"
    [ -n "$levels" ] || die "no Kueue workloads found"
    if printf '%s\n' "$levels" | grep -qv ' kubernetes.io/hostname$'; then
        die "workloads without a node assigned by Kueue:
$levels"
    fi
    ok "Kueue assigned a node to every job"
}

# Abort if the Pods differ from <before>, the earlier output of pod_restarts, or
# have ever restarted.
assert_no_restarts() {
    local before="$1" after
    after="$(pod_restarts)"
    [ "$before" = "$after" ] || die "Pods changed or restarted. before:
$before
after:
$after"
    if printf '%s\n' "$after" | grep -qv ' 0$'; then
        die "Pods have restarted:
$after"
    fi
}

# The time spent on the jobs counts toward STABLE_SECONDS.
check_stable() {
    local before="$1" started="$2" remaining
    log "[1] Checking that no component restarts for ${STABLE_SECONDS}s"
    remaining=$((STABLE_SECONDS - (SECONDS - started)))
    [ "$remaining" -le 0 ] || sleep "$remaining"
    assert_no_restarts "$before"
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
    local c flavors before logs bad
    log "[4] Starting without the optional ConfigMap keys"
    flavors="$(k -n "$NS" get configmap cjob-config -o jsonpath='{.data.RESOURCE_FLAVORS}')"
    k -n "$NS" create configmap cjob-config --from-literal=RESOURCE_FLAVORS="$flavors" \
        --save-config --dry-run=client -o yaml | k replace -f -
    restart_components
    wait_components
    # The dispatcher and watcher have no readinessProbe, so they are Ready even if
    # they fail right after logging the warning
    before="$(pod_restarts)"
    sleep "$OPTIONAL_KEYS_SECONDS"
    assert_no_restarts "$before"
    for c in $COMPONENTS; do
        logs="$(component_logs "$c")"
        case "$logs" in
            *"$MISSING_KEYS_WARNING"*) ;;
            *) die "$c did not warn about the missing keys" ;;
        esac
        bad="$(printf '%s\n' "$logs" | { grep -vF "$MISSING_KEYS_WARNING" || true; } | log_problems)"
        [ -z "$bad" ] || die "$c logged problems:
$bad"
        ok "$c started with only the expected warning"
    done
}

stops_without_flavors() {
    case "$(k -n "$NS" get pods -l "app=$1" \
        -o jsonpath='{range .items[*]}{.status.containerStatuses[0].state.waiting.reason}{" "}{.status.containerStatuses[0].state.waiting.message}{"\n"}{end}')" in
        *CreateContainerConfigError*RESOURCE_FLAVORS*) return 0 ;;
        *) return 1 ;;
    esac
}

check_required_key() {
    local c
    log "[5] Starting without RESOURCE_FLAVORS"
    apply_overlay
    k -n "$NS" patch configmap cjob-config --type=json \
        -p '[{"op": "remove", "path": "/data/RESOURCE_FLAVORS"}]'
    restart_components
    for c in $COMPONENTS; do
        retry 30 2 stops_without_flavors "$c" ||
            die "$c did not stop with CreateContainerConfigError"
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
    check_jobs
    check_stable "$before" "$started"
    check_main_loops
    check_logs
    check_optional_keys
    check_required_key
    trap - EXIT
    log "All checks passed"
}

# --- cjobctl ----------------------------------------------------------------

# Run cjobctl from the working tree against the verification cluster.
cmd_cjobctl() {
    local config_home="$STATE_DIR/config"
    local manifest="$REPO_ROOT/ctl/Cargo.toml"
    command -v cargo >/dev/null || die "cargo not found"
    assert_verify_cluster
    # cjobctl has no --context option. This only changes the dedicated kubeconfig.
    k config use-context "$CONTEXT" >/dev/null
    mkdir -p "$config_home/cjobctl"
    printf '[database]\ndatabase = "cjob"\nuser = "cjob"\n' >"$config_home/cjobctl/config.toml"
    # Build first, because downloading the crates may need the proxy. The kube crate
    # ignores NO_PROXY and would use the proxy even for 127.0.0.1.
    cargo build --quiet --locked --manifest-path "$manifest"
    # The kube crate also lets KUBE_RS_DEBUG_* replace the server and the user of the
    # kubeconfig. kubectl ignores them, so assert_verify_cluster cannot notice.
    env -u HTTPS_PROXY -u https_proxy -u KUBE_RS_DEBUG_OVERRIDE_URL \
        -u KUBE_RS_DEBUG_IMPERSONATE_USER -u KUBE_RS_DEBUG_IMPERSONATE_GROUP \
        KUBECONFIG="$VERIFY_KUBECONFIG" XDG_CONFIG_HOME="$config_home" \
        cargo run --quiet --locked --manifest-path "$manifest" -- "$@"
}

# --- down -------------------------------------------------------------------

cmd_down() {
    check_tools
    log "Deleting Colima profile $PROFILE"
    mkdir -p "$STATE_DIR"
    if ! colima_verify delete --data --force >"$STATE_DIR/down.log" 2>&1; then
        tail -n 40 "$STATE_DIR/down.log" >&2
        die "failed to delete the Colima profile"
    fi
    # Colima leaves working copies of the dedicated kubeconfig in this directory
    rm -rf "$HOME/.kube/.$CONTEXT" "$STATE_DIR"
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
    cjobctl)
        shift
        cmd_cjobctl "$@"
        ;;
    *)
        echo "usage: $0 {all|up|check|down|kubectl <args>|cjobctl <args>}" >&2
        exit 2
        ;;
esac
