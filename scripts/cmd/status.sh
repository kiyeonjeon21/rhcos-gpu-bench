# shellcheck shell=bash
# ./bench status: what this tool has running or left behind on the target cluster. Read-only.

cmd_status() {
  parse_flags "$@"
  reject_flags --mode --gpus --duration --profile --via --cordon --approve-load
  load_env
  need_cluster
  head1 "Target"
  print_target
  if oc get ns "$BENCH_NAMESPACE" >/dev/null 2>&1; then
    local id features
    id="$(oc get ns "$BENCH_NAMESPACE" -o jsonpath='{.metadata.annotations.rhcos-gpu-bench\.io/cluster-id}')"
    features="$(oc get ns "$BENCH_NAMESPACE" -o jsonpath='{.metadata.annotations.rhcos-gpu-bench\.io/features}')"
    if [[ "$id" == "$CLUSTER_ID" ]]; then
      ok "onboarded (namespace $BENCH_NAMESPACE, features: ${features:-none})"
    else
      warn "namespace $BENCH_NAMESPACE exists but carries cluster id '$id'"
    fi
  else
    info "not onboarded (no namespace $BENCH_NAMESPACE)"
  fi

  head1 "Benchmark workloads"
  local out
  out="$(oc get jobs,pods,pvc,configmaps -n "$BENCH_NAMESPACE" -l app.kubernetes.io/part-of=rhcos-gpu-bench \
    -o custom-columns='KIND:.kind,NAME:.metadata.name,RUN:.metadata.labels.rhcos-gpu-bench\.io/run,STATUS:.status.phase,AGE:.metadata.creationTimestamp' 2>/dev/null || true)"
  if [[ -n "$out" && "$(wc -l <<<"$out")" -gt 1 ]]; then
    sed 's/^/  /' <<<"$out"
  else
    ok "none"
  fi

  head1 "Nodes"
  oc get nodes -l nvidia.com/gpu.present=true \
    -o custom-columns='NODE:.metadata.name,GPUS:.status.allocatable.nvidia\.com/gpu,PRODUCT:.metadata.labels.nvidia\.com/gpu\.product,CORDONED:.spec.unschedulable,CORDONED-BY:.metadata.annotations.rhcos-gpu-bench\.io/cordoned-by' \
    2>/dev/null | sed 's/^/  /'
  local leftover
  leftover="$(oc get nodes -o jsonpath='{range .items[?(@.metadata.annotations.rhcos-gpu-bench\.io/cordoned-by)]}{.metadata.name}{"\n"}{end}' 2>/dev/null || true)"
  [[ -z "$leftover" ]] || warn "nodes still cordoned by this tool: $(tr '\n' ' ' <<<"$leftover")(./bench cleanup)"

  head1 "GPU MachineSets (AWS lab)"
  oc get machinesets -n openshift-machine-api -l rhcos-gpu-bench.io/gpu=true \
    -o custom-columns='NAME:.metadata.name,REPLICAS:.spec.replicas,TYPE:.spec.template.spec.providerSpec.value.instanceType,EXPIRES:.metadata.annotations.rhcos-gpu-bench\.io/expires-at' \
    2>/dev/null | sed 's/^/  /' || info "none"
}
