# shellcheck shell=bash
# ./bench operators install|status
# Installs Node Feature Discovery and the NVIDIA GPU Operator through OLM (certified catalog).
# Works the same on a disconnected cluster once the two packages are mirrored (docs/airgap.md).

: "${NFD_NAMESPACE:=openshift-nfd}"
: "${GPU_OPERATOR_CHANNEL:=}"
: "${NFD_CHANNEL:=}"

_operators_status() {
  head1 "Operators"
  oc get csv -n "$NFD_NAMESPACE" 2>/dev/null | sed 's/^/  /' || info "NFD not installed"
  oc get csv -n "$GPU_OPERATOR_NAMESPACE" 2>/dev/null | sed 's/^/  /' || info "GPU Operator not installed"
  head1 "ClusterPolicy"
  oc get clusterpolicy -o custom-columns='NAME:.metadata.name,STATE:.status.state' 2>/dev/null | sed 's/^/  /' || info "none"
  head1 "GPU nodes"
  oc get nodes -l feature.node.kubernetes.io/pci-10de.present=true \
    -o custom-columns='NAME:.metadata.name,PRODUCT:.metadata.labels.nvidia\.com/gpu\.product,GPUS:.status.allocatable.nvidia\.com/gpu,DRIVER:.metadata.labels.nvidia\.com/cuda\.driver-version\.full' \
    2>/dev/null | sed 's/^/  /'
  head1 "GPU Operator pods"
  oc get pods -n "$GPU_OPERATOR_NAMESPACE" -o wide 2>/dev/null | sed 's/^/  /'
}

_wait_gpu_ready() {
  local waited=0 state alloc
  head1 "Waiting for the driver and device plugin (driver build: 5-20 min)"
  while ((waited < 2400)); do
    state="$(oc get clusterpolicy -o jsonpath='{.items[0].status.state}' 2>/dev/null || true)"
    alloc="$(oc get nodes -o jsonpath='{range .items[*]}{.status.allocatable.nvidia\.com/gpu}{"\n"}{end}' | awk '$1>0{s+=$1} END{print s+0}')"
    if [[ "$state" == ready && "$alloc" -gt 0 ]]; then
      ok "ClusterPolicy ready, $alloc GPU(s) allocatable"
      return 0
    fi
    log "ClusterPolicy=${state:-none}, allocatable GPUs=$alloc ($((waited / 60)) min)"
    sleep 30
    waited=$((waited + 30))
  done
  bad "GPU stack not ready after 40 min"
  oc get pods -n "$GPU_OPERATOR_NAMESPACE" | sed 's/^/  /'
  info "see docs/troubleshooting.md (driver build, NFD labels, entitlement-free DTK builds)"
  return 1
}

cmd_operators() {
  parse_flags "$@"
  load_env
  need_cluster
  case "${POSITIONAL[0]:-status}" in
    status) _operators_status ;;
    install)
      head1 "Target"
      print_target
      confirm "Install NFD and the NVIDIA GPU Operator on this cluster?" || die "cancelled"

      head1 "1. Node Feature Discovery"
      # The GPU Operator acts only on nodes NFD labels with PCI vendor 10de. Without NFD it
      # installs cleanly and then does nothing, with no error anywhere.
      olm_subscribe nfd "$NFD_NAMESPACE" "$NFD_CHANNEL"
      ((DRY_RUN)) && {
        info "[dry-run] stopping here"
        return 0
      }
      local csv
      csv="$(olm_wait_csv "$NFD_NAMESPACE" nfd)"
      oc get nodefeaturediscovery -n "$NFD_NAMESPACE" -o name 2>/dev/null | grep -q . \
        || olm_apply_example "$NFD_NAMESPACE" "$csv" NodeFeatureDiscovery "$NFD_NAMESPACE"

      head1 "2. NVIDIA GPU Operator"
      olm_subscribe gpu-operator-certified "$GPU_OPERATOR_NAMESPACE" "$GPU_OPERATOR_CHANNEL"
      csv="$(olm_wait_csv "$GPU_OPERATOR_NAMESPACE" gpu-operator-certified)"
      # The example ClusterPolicy is used unmodified. kernelModuleType defaults to "auto",
      # which picks the open kernel modules that Blackwell requires (driver R570+).
      oc get clusterpolicy -o name 2>/dev/null | grep -q . \
        || olm_apply_example "$GPU_OPERATOR_NAMESPACE" "$csv" ClusterPolicy

      # NFD labels a node a minute or two after it joins (or after NFD itself starts), so give it
      # that long before concluding there is no GPU node.
      local gpu_nodes waited=0
      while :; do
        gpu_nodes="$(oc get nodes -l feature.node.kubernetes.io/pci-10de.present=true -o name 2>/dev/null | wc -l | tr -d ' ')"
        ((gpu_nodes == 0 && waited < 180)) || break
        ((waited > 0)) || info "waiting up to 3 min for NFD to label GPU nodes"
        sleep 10
        waited=$((waited + 10))
      done
      if ((gpu_nodes == 0)); then
        warn "no node carries feature.node.kubernetes.io/pci-10de.present=true yet"
        info "on a GPU-less cluster this is expected; otherwise check NFD worker pods tolerate the GPU node taints"
        return 0
      fi
      _wait_gpu_ready
      _operators_status
      ;;
    *) die "usage: ./bench operators install|status" ;;
  esac
}
