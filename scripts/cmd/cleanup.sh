# shellcheck shell=bash
# ./bench cleanup [--node NODE] [--dry-run]
#
# Removes what runs left behind: Jobs, pods, ConfigMaps and tool-created PVCs in the benchmark
# namespace, and the cordon on nodes this tool cordoned (only those: the node annotation says so).
# With --node and host-modes enabled, also removes rgb-* containers/units and
# /var/tmp/rhcos-gpu-bench on that node. Never touches anything without the tool's labels.

cmd_cleanup() {
  parse_flags "$@"
  reject_flags --mode --gpus --duration --profile --cordon --approve-load
  load_env
  need_cluster
  ensure_onboarded
  head1 "Cleanup on $CLUSTER_API"
  local sel='app.kubernetes.io/part-of=rhcos-gpu-bench'
  local objs
  objs="$(oc get jobs,pods,configmaps,pvc -n "$BENCH_NAMESPACE" -l "$sel" -o name 2>/dev/null || true)"
  local nodes
  nodes="$(oc get nodes -o jsonpath='{range .items[?(@.metadata.annotations.rhcos-gpu-bench\.io/cordoned-by)]}{.metadata.name}{"\n"}{end}')"
  if [[ -n "$objs" ]]; then
    info "objects in $BENCH_NAMESPACE:"
    sed 's/^/      /' <<<"$objs"
  fi
  [[ -z "$nodes" ]] || info "nodes cordoned by this tool: $(tr '\n' ' ' <<<"$nodes")"
  if [[ -z "$objs$nodes" && -z "$OPT_NODE" ]]; then
    ok "nothing to clean up"
    return 0
  fi
  if ((DRY_RUN)); then
    info "[dry-run] nothing changed"
    return 0
  fi
  confirm "Delete these objects and uncordon these nodes?" || die "cancelled"
  if [[ -n "$objs" ]]; then
    # PVCs labelled as test volumes were created by runs; the label check keeps user PVCs safe.
    oc delete jobs,pods,configmaps -n "$BENCH_NAMESPACE" -l "$sel" --wait=false | sed 's/^/  /'
    oc delete pvc -n "$BENCH_NAMESPACE" -l "$sel,rhcos-gpu-bench.io/run" --wait=false 2>/dev/null | sed 's/^/  /' || true
  fi
  local n
  while read -r n; do
    [[ -n "$n" ]] || continue
    oc adm uncordon "$n" | sed 's/^/  /'
    oc annotate node "$n" rhcos-gpu-bench.io/cordoned-by- >/dev/null
  done <<<"$nodes"
  if [[ -n "$OPT_NODE" ]]; then
    node_connect "$OPT_NODE" 900
    # shellcheck disable=SC2016  # expands on the node
    node_sh 'for c in $(podman ps -a --format "{{.Names}}" | grep "^rgb-"); do podman rm -f "$c"; done
      for u in $(systemctl list-units --plain --no-legend "rgb-*" | cut -d" " -f1); do systemctl stop "$u"; done
      rm -rf /var/tmp/rhcos-gpu-bench' | sed 's/^/  /'
    node_disconnect
    ok "host leftovers removed on $OPT_NODE"
  fi
  ok "cleanup done"
}
