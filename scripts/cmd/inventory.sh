# shellcheck shell=bash
# ./bench inventory [--node NODE[,NODE]] [--out DIR] [--set HOST_FACTS=0]
# ./bench inventory --mode rhel             this standalone RHEL server (Mode R)
#
# Read-only. Collects cluster objects, nvidia-smi output from the GPU Operator's driver pods, and
# (unless HOST_FACTS=0) host facts through `oc debug node`, which starts a temporary debug pod and
# runs scripts/inventory/node-facts.sh in chroot without changing anything on the host.

_inventory_gpu_nodes() {
  if [[ -n "$OPT_NODE" ]]; then
    tr ',' '\n' <<<"$OPT_NODE"
  else
    oc get nodes -l feature.node.kubernetes.io/pci-10de.present=true -o name 2>/dev/null | sed 's|^node/||'
    oc get nodes -l nvidia.com/gpu.present=true -o name 2>/dev/null | sed 's|^node/||'
  fi | sort -u
}

# Mode R: the server this runs on. Same raw layout as a cluster node, without the cluster part.
_inventory_rhel() {
  rhel_target
  local dir nd
  dir="${OPT_OUT:-$BENCH_ROOT/results}/inventory-$(timestamp)-rhel-$RHEL_HOST"
  if ((DRY_RUN)); then
    info "[dry-run] would collect this server ($RHEL_HOST) into $dir"
    return 0
  fi
  nd="$dir/raw/nodes/$RHEL_HOST"
  mkdir -p "$nd"
  head1 "Inventory of $RHEL_HOST (standalone server)"
  rhel_print_target
  if command -v nvidia-smi >/dev/null && nvidia-smi -q -x >"$nd/nvidia-smi-q.xml" 2>/dev/null; then
    nvidia-smi topo -m >"$nd/topo.txt" 2>&1 || true
    nvidia-smi nvlink -s >"$nd/nvlink.txt" 2>&1 || true
    nvidia-smi -q -d PERFORMANCE,CLOCK,POWER >"$nd/nvidia-smi-perf.txt" 2>&1 || true
    ok "nvidia-smi"
  else
    rm -f "$nd/nvidia-smi-q.xml"
    warn "nvidia-smi not usable: no GPU facts (is the NVIDIA driver installed?)"
  fi
  bash "$BENCH_ROOT/scripts/inventory/node-facts.sh" >"$nd/node-facts.txt" 2>"$nd/node-facts.err" || true
  ok "host facts$( ((EUID == 0)) || printf ' (as %s; some facts need root)' "$(id -un)")"
  python3 - "$dir/collection.json" "$RHEL_HOST" "$(iso_now)" "$(py_toolkit_version)" <<'PY'
import json, sys
json.dump({"target": "rhel", "host": sys.argv[2], "collected_at": sys.argv[3], "toolkit_version": sys.argv[4],
           "host_facts": True}, open(sys.argv[1], "w"), indent=2)
PY
  head1 "Summary"
  py inventory-build "$dir" | sed 's/^/  /'
  ok "inventory: $dir/inventory.json"
}

cmd_inventory() {
  parse_flags "$@"
  reject_flags --gpus --duration --profile --via --cordon --approve-load
  load_env
  if [[ "${OPT_MODE:-}" == rhel ]]; then
    _inventory_rhel
    return
  fi
  [[ -z "$OPT_MODE" ]] || die "--mode for inventory: only rhel (this standalone server)"
  need_cluster
  local host_facts=1 s
  for s in "${OPT_EXTRA[@]}"; do
    case "$s" in
      HOST_FACTS=0) host_facts=0 ;;
      HOST_FACTS=1) host_facts=1 ;;
      *) die "unknown --set for inventory: $s" ;;
    esac
  done
  local dir
  dir="${OPT_OUT:-$BENCH_ROOT/results}/inventory-$(timestamp)"
  if ((DRY_RUN)); then
    info "[dry-run] would collect into $dir from $CLUSTER_API"
    info "[dry-run] GPU nodes: $(_inventory_gpu_nodes | tr '\n' ' ')"
    return 0
  fi
  mkdir -p "$dir/raw/cluster" "$dir/raw/nodes"
  head1 "Inventory of $CLUSTER_API"
  print_target

  local r="$dir/raw/cluster"
  oc get clusterversion version -o json >"$r/clusterversion.json"
  oc get infrastructure cluster -o json >"$r/infrastructure.json" 2>/dev/null || true
  oc get nodes -o json >"$r/nodes.json"
  oc get csv -A -o json >"$r/csvs.json" 2>/dev/null || true
  oc get clusterpolicy -o json >"$r/clusterpolicy.json" 2>/dev/null || true
  oc get storageclass -o json >"$r/storageclasses.json" 2>/dev/null || true
  oc get mcp -o json >"$r/machineconfigpools.json" 2>/dev/null || true
  oc get pods -n "$GPU_OPERATOR_NAMESPACE" -o wide >"$r/gpu-operator-pods.txt" 2>/dev/null || true
  ok "cluster objects"

  local node nd payload
  payload="$(base64 <"$BENCH_ROOT/scripts/inventory/node-facts.sh" | tr -d '\n')"
  while read -r node; do
    [[ -n "$node" ]] || continue
    nd="$dir/raw/nodes/$node"
    mkdir -p "$nd"
    if driver_smi "$node" -q -x >"$nd/nvidia-smi-q.xml" 2>/dev/null; then
      driver_smi "$node" topo -m >"$nd/topo.txt" 2>&1 || true
      driver_smi "$node" nvlink -s >"$nd/nvlink.txt" 2>&1 || true
      driver_smi "$node" -q -d PERFORMANCE,CLOCK,POWER >"$nd/nvidia-smi-perf.txt" 2>&1 || true
      ok "$node: nvidia-smi through the driver pod"
    else
      rm -f "$nd/nvidia-smi-q.xml"
      warn "$node: no driver pod; nvidia-smi not collected"
    fi
    if ((host_facts)); then
      if oc debug "node/$node" -q -- chroot /host /bin/bash -c "echo $payload | base64 -d | /bin/bash" \
        >"$nd/node-facts.txt" 2>"$nd/node-facts.err"; then
        ok "$node: host facts (oc debug, read-only)"
      else
        warn "$node: host facts not collected ($(tail -n1 "$nd/node-facts.err"))"
      fi
    fi
  done < <(_inventory_gpu_nodes)

  python3 - "$dir/collection.json" "$CLUSTER_API" "$(iso_now)" "$(py_toolkit_version)" "$host_facts" <<'PY'
import json, sys
json.dump({"cluster_api": sys.argv[2], "collected_at": sys.argv[3], "toolkit_version": sys.argv[4],
           "host_facts": sys.argv[5] == "1"}, open(sys.argv[1], "w"), indent=2)
PY
  head1 "Summary"
  py inventory-build "$dir" | sed 's/^/  /'
  ok "inventory: $dir/inventory.json"
}
