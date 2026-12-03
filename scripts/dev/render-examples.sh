#!/usr/bin/env bash
# Renders the Kubernetes objects the toolkit creates into manifests/examples/, so a reviewer can
# read exactly what will be applied to a cluster without running anything. CI checks that the
# committed files match what the code renders (--check).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
export BENCH_ROOT="$ROOT" PYTHONPATH="$ROOT" PYTHONDONTWRITEBYTECODE=1
zeros() { printf '%064d' "$1"; }
IMAGE_GPU_BURN="registry.example.com/rhcos-gpu-bench/gpu-burn@sha256:$(zeros 1)"
IMAGE_NCCL="registry.example.com/rhcos-gpu-bench/nccl@sha256:$(zeros 2)"
IMAGE_VDBENCH="registry.example.com/rhcos-gpu-bench/vdbench@sha256:$(zeros 3)"
IMAGE_DCGM="nvcr.io/nvidia/cloud-native/dcgm@sha256:$(zeros 4)"
export IMAGE_GPU_BURN IMAGE_NCCL IMAGE_VDBENCH IMAGE_DCGM
check=0
[[ "${1:-}" != --check ]] || check=1
out="$ROOT/manifests/examples"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
facts="$ROOT/tests/fixtures/gpu-facts/l4x4.csv"
ns=rhcos-gpu-bench
cli="quay.io/openshift-release-dev/ocp-v4.0-art-dev@sha256:$(zeros 5)"
tools="quay.io/openshift-release-dev/ocp-v4.0-art-dev@sha256:$(zeros 6)"
py() { python3 -m benchlib "$@"; }

header() { printf '# Rendered by scripts/dev/render-examples.sh: %s\n# Example values (node names, image digests, cluster id) are placeholders.\n' "$1"; }

{
  header "./bench setup (no optional features)"
  py manifest-setup --namespace $ns --cluster-id 00000000-0000-0000-0000-000000000000
} >"$tmp/setup.yaml"
{
  header "./bench setup host-modes privileged-diag rdma"
  py manifest-setup --namespace $ns --cluster-id 00000000-0000-0000-0000-000000000000 \
    --feature host-modes --feature privileged-diag --feature rdma
} >"$tmp/setup-all-features.yaml"

render_run() {
  local name="$1" bench="$2" profile="$3" nodes="$4" extra=("${@:5}") facts_args=(--gpu-facts "$facts")
  [[ "$bench" != vdbench ]] || facts_args=()
  py run-spec "$bench" --profile "$profile" --mode job --nodes "$nodes" "${facts_args[@]}" \
    --run-id "20261204T000000Z-$name" --out "$tmp/$name.json" "${extra[@]}"
  {
    header "./bench run $bench --profile $profile --node $nodes"
    py manifest-run --spec "$tmp/$name.json" --namespace $ns --cli-image "$cli"
  } >"$tmp/run-$name.yaml"
}
render_run gpu-burn-smoke gpu-burn gpu-burn-smoke worker-gpu-0
render_run nccl-4gpu nccl nccl worker-gpu-0
render_run nccl-multinode-tcp nccl nccl-multinode-tcp worker-gpu-0,worker-gpu-1
render_run nccl-multinode-rdma nccl nccl-multinode-rdma worker-gpu-0,worker-gpu-1
render_run hpl hpl hpl worker-gpu-0
render_run hpl-mxp hpl-mxp hpl-mxp worker-gpu-0
render_run dcgm-r1 dcgm dcgm-r1 worker-gpu-0
render_run vdbench-pvc vdbench vdbench worker-gpu-0
{
  header "Mode A/B node agent (only with ./bench setup host-modes)"
  py manifest-node-agent --namespace $ns --node worker-gpu-0 --image "$tools" --lifetime 7200 --name rgb-agent-example
} >"$tmp/node-agent.yaml"
{
  header "Mode B image pre-pull through CRI-O"
  py manifest-prepull --namespace $ns --node worker-gpu-0 --image "$IMAGE_GPU_BURN" --name rgb-prepull-example
} >"$tmp/prepull.yaml"
rm -f "$tmp"/*.json

if ((check)); then
  diff -ru "$out" "$tmp" || {
    echo "manifests/examples is stale: run scripts/dev/render-examples.sh" >&2
    exit 1
  }
  echo "manifests/examples is up to date"
else
  rm -rf "$out"
  mkdir -p "$out"
  cp "$tmp"/*.yaml "$out/"
  ls "$out"
fi
