# shellcheck shell=bash
# ./bench setup [host-modes] [privileged-diag] [rdma]
# ./bench setup disable <feature>...
#
# Onboards a cluster: the namespace (labelled and stamped with this cluster's ID), the runner and
# launcher service accounts, and nothing privileged. Each extra privilege is a named feature the
# operator turns on explicitly, and the namespace records which ones are on.

_features_on_cluster() {
  oc get ns "$BENCH_NAMESPACE" -o jsonpath='{.metadata.annotations.rhcos-gpu-bench\.io/features}' 2>/dev/null \
    | tr ',' '\n' | grep -v '^none$' | grep -v '^$' || true
}

_feature_risk() {
  case "$1" in
    host-modes) echo "privileged pods with the host filesystem mounted (Modes A/B: podman and binaries run as root on the node)" ;;
    privileged-diag) echo "privileged DCGM diagnostic pods (dcgmi diag levels that need full device access)" ;;
    rdma) echo "a custom SCC 'rhcos-gpu-bench-rdma' (restricted-v2 + IPC_LOCK) for RDMA/EFA transports" ;;
  esac
}

cmd_setup() {
  parse_flags "$@"
  reject_flags --node --mode --gpus --duration --profile --out --via --cordon --approve-load
  load_env
  need_cluster
  local disable=0 f
  if [[ "${POSITIONAL[0]:-}" == disable ]]; then
    disable=1
    POSITIONAL=("${POSITIONAL[@]:1}")
  fi
  for f in "${POSITIONAL[@]}"; do
    case "$f" in host-modes | privileged-diag | rdma) ;; *) die "unknown feature: $f (host-modes, privileged-diag, rdma)" ;; esac
  done

  head1 "Onboard cluster for benchmarking"
  print_target
  local existing_id
  existing_id="$(oc get ns "$BENCH_NAMESPACE" -o jsonpath='{.metadata.annotations.rhcos-gpu-bench\.io/cluster-id}' 2>/dev/null || true)"
  if [[ -n "$existing_id" && "$existing_id" != "$CLUSTER_ID" ]]; then
    die "namespace $BENCH_NAMESPACE carries cluster id $existing_id, not $CLUSTER_ID.
  It was created for another cluster (restored backup or cloned etcd?). Inspect it before reusing."
  fi

  local current=() wanted=()
  mapfile -t current < <(_features_on_cluster)
  if ((disable)); then
    for f in "${current[@]}"; do
      [[ " ${POSITIONAL[*]} " == *" $f "* ]] || wanted+=("$f")
    done
  else
    wanted=("${current[@]}")
    for f in "${POSITIONAL[@]}"; do
      [[ " ${wanted[*]} " == *" $f "* ]] || wanted+=("$f")
    done
  fi
  info "namespace: $BENCH_NAMESPACE"
  info "features : ${wanted[*]:-none (restricted-v2 only)}"

  local new=()
  for f in "${wanted[@]}"; do
    [[ " ${current[*]} " == *" $f "* ]] || new+=("$f")
  done
  if ((${#new[@]})); then
    warn "this grants additional privileges in $BENCH_NAMESPACE:"
    for f in "${new[@]}"; do info "  - $f: $(_feature_risk "$f")"; done
  fi

  local feat_args=() out
  for f in "${wanted[@]}"; do feat_args+=(--feature "$f"); done
  out="$(mktemp)"
  py manifest-setup --namespace "$BENCH_NAMESPACE" --cluster-id "$CLUSTER_ID" "${feat_args[@]}" >"$out"
  if ((DRY_RUN)); then
    cat "$out"
    rm -f "$out"
    return 0
  fi

  if [[ -z "$existing_id" ]]; then
    local word
    word="$(oc get infrastructure cluster -o jsonpath='{.status.infrastructureName}')"
    confirm_typed "$word" "Onboarding marks this cluster as a benchmark target. Confirm it is the cluster you mean." \
      || die "cancelled"
  elif ((${#new[@]})); then
    confirm_typed "${new[0]}" "Enabling privileged features is a security-relevant change." || die "cancelled"
  fi

  oc apply -f "$out" | sed 's/^/  /'
  rm -f "$out"
  if ((disable)); then
    local sa scc
    for f in "${POSITIONAL[@]}"; do
      case "$f" in
        host-modes) sa=rhcos-gpu-bench-node-agent scc=privileged ;;
        privileged-diag) sa=rhcos-gpu-bench-diag scc=privileged ;;
        rdma) sa=rhcos-gpu-bench-rdma scc=rhcos-gpu-bench-rdma ;;
      esac
      oc delete "rolebinding/$sa-scc-$scc" "sa/$sa" -n "$BENCH_NAMESPACE" --ignore-not-found 2>&1 | sed 's/^/  /'
      [[ "$f" != rdma ]] || oc delete scc rhcos-gpu-bench-rdma --ignore-not-found | sed 's/^/  /'
    done
  fi
  ok "cluster onboarded (features: ${wanted[*]:-none})"
}
