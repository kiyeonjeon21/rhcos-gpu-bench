# shellcheck shell=bash
# Cluster access and the safety checks that guard every non-read-only action.

: "${GPU_OPERATOR_NAMESPACE:=nvidia-gpu-operator}"
ONBOARD_LABEL='rhcos-gpu-bench.io/enabled'
CLUSTER_ID_ANNOTATION='rhcos-gpu-bench.io/cluster-id'

# Which kubeconfig to use, in order:
#   1. --kubeconfig
#   2. the AWS lab cluster from .env (clusters/<name>/auth/kubeconfig)
#   3. $KUBECONFIG
# ~/.kube/config is never used implicitly. On a laptop that file usually points at
# whatever cluster was used last, and that is how benchmarks end up on the wrong cluster.
resolve_kubeconfig() {
  load_env
  if [[ -n "$OPT_KUBECONFIG" ]]; then
    printf '%s' "$OPT_KUBECONFIG"
  elif [[ -n "${CLUSTER_DIR:-}" && -f "$CLUSTER_DIR/auth/kubeconfig" ]]; then
    printf '%s' "$CLUSTER_DIR/auth/kubeconfig"
  elif [[ -n "${KUBECONFIG:-}" ]]; then
    printf '%s' "$KUBECONFIG"
  else
    return 1
  fi
}

CLUSTER_API=''
CLUSTER_ID=''
CLUSTER_VERSION=''
need_cluster() {
  require_cmds oc
  local kc
  kc="$(resolve_kubeconfig)" || die "no cluster selected.
  Pass --kubeconfig <path> or export KUBECONFIG. ~/.kube/config is never used implicitly."
  [[ -f "$kc" ]] || die "kubeconfig not found: $kc"
  export KUBECONFIG="$kc"
  oc whoami >/dev/null 2>&1 || die "cannot authenticate to the cluster in $kc"
  CLUSTER_API="$(oc whoami --show-server)"
  CLUSTER_ID="$(oc get clusterversion version -o jsonpath='{.spec.clusterID}' 2>/dev/null)" \
    || die "$CLUSTER_API does not look like OpenShift (no clusterversion). This tool targets OpenShift only."
  CLUSTER_VERSION="$(oc get clusterversion version -o jsonpath='{.status.desired.version}' 2>/dev/null)"
  export CLUSTER_API CLUSTER_ID CLUSTER_VERSION
}

# Write actions only run on clusters that were explicitly onboarded with `bench setup`.
# The marker is a label on the benchmark namespace plus the cluster ID it was created for.
# A kubeconfig that silently points at another (production) cluster fails here.
ensure_onboarded() {
  local label id
  label="$(oc get ns "$BENCH_NAMESPACE" -o jsonpath="{.metadata.labels.${ONBOARD_LABEL//./\\.}}" 2>/dev/null || true)"
  id="$(oc get ns "$BENCH_NAMESPACE" -o jsonpath="{.metadata.annotations.${CLUSTER_ID_ANNOTATION//./\\.}}" 2>/dev/null || true)"
  [[ "$label" == true && "$id" == "$CLUSTER_ID" ]] || die "cluster $CLUSTER_API is not onboarded for benchmarking.
  Run './bench setup' against it first. Only onboarded clusters accept benchmark workloads."
}

print_target() {
  info "cluster : $CLUSTER_API (OpenShift $CLUSTER_VERSION)"
  info "id      : $CLUSTER_ID"
  info "kubeconf: $KUBECONFIG"
}

# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------
require_node_flag() {
  [[ -n "$OPT_NODE" ]] || die "--node is required. Stress and benchmark runs never pick a node for you.
  GPU nodes: oc get nodes -l nvidia.com/gpu.present=true"
  oc get node "$OPT_NODE" >/dev/null 2>&1 || die "node not found: $OPT_NODE"
}

node_gpu_allocatable() {
  oc get node "$1" -o jsonpath='{.status.allocatable.nvidia\.com/gpu}' 2>/dev/null
}

node_is_cordoned() {
  [[ "$(oc get node "$1" -o jsonpath='{.spec.unschedulable}')" == true ]]
}

# Pods on the node that hold GPUs through the device plugin.
# Pods in our own namespace are listed too: a leftover benchmark pod is still a conflict.
node_gpu_pods() {
  oc get pods -A --field-selector "spec.nodeName=$1" -o json | py gpu-pods
}

# The driver container is where NVIDIA documents running nvidia-smi on an operator-managed node.
# Returns the pod name or nothing (pre-installed host driver, or the operator is missing).
driver_pod() {
  oc get pods -n "$GPU_OPERATOR_NAMESPACE" --field-selector "spec.nodeName=$1" \
    -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null \
    | grep '^nvidia-driver-daemonset' | head -n1 || true
}

driver_smi() {
  local node="$1" pod
  shift
  pod="$(driver_pod "$node")"
  [[ -n "$pod" ]] || return 1
  oc exec -n "$GPU_OPERATOR_NAMESPACE" "$pod" -c nvidia-driver-ctr -- nvidia-smi "$@"
}

# The GPU-idle gate. Fails when anything holds a GPU on the node:
#   - a pod with an nvidia.com/gpu request or limit, or
#   - any compute process visible to nvidia-smi (catches Podman or host processes too).
assert_gpus_idle() {
  local node="$1" pods procs
  pods="$(node_gpu_pods "$node")"
  if [[ -n "$pods" ]]; then
    bad "GPU pods are running on $node:"
    sed 's/^/      /' <<<"$pods"
    die "refusing to run: the target GPUs are in use. Wait for those pods or pick another node."
  fi
  if procs="$(driver_smi "$node" --query-compute-apps=pid,process_name,used_memory --format=csv,noheader 2>/dev/null)"; then
    if [[ -n "${procs//[[:space:]]/}" ]]; then
      bad "GPU compute processes found on $node:"
      printf '      %s\n' "$procs"
      die "refusing to run: something outside Kubernetes is using the GPUs."
    fi
    ok "no GPU pods and no GPU compute processes on $node"
  else
    warn "could not query nvidia-smi through the driver pod on $node; checked pods only"
  fi
}
