# shellcheck shell=bash
# ./bench run <gpu-burn|nccl|hpl|hpl-mxp|vdbench|dcgm> --node NODE[,NODE...] [--mode job|podman|host]
#     [--profile NAME] [--gpus N|all] [--duration S] [--set K=V] [--approve-load] [--cordon] [--dry-run]
# ./bench run <benchmark> --mode rhel [...]   on a standalone RHEL server itself (Mode R, no OpenShift)

_resolve_dcgm_image() {
  # The DCGM image the GPU Operator already runs: same version as the operator expects, and
  # already mirrored in a disconnected cluster.
  oc get clusterpolicy -o json 2>/dev/null | python3 -c '
import json, sys
items = json.load(sys.stdin).get("items") or []
d = (items[0]["spec"].get("dcgm") or {}) if items else {}
repo, image, ver = d.get("repository"), d.get("image"), d.get("version")
if repo and image and ver:
    sep = "@" if ver.startswith("sha256:") else ":"
    print(f"{repo}/{image}{sep}{ver}")
' || true
}

_resolve_dcgm_image_from_operator() {
  oc get deploy gpu-operator -n "$GPU_OPERATOR_NAMESPACE" -o json 2>/dev/null | python3 -c '
import json, sys
d = json.load(sys.stdin)
for c in d["spec"]["template"]["spec"]["containers"]:
    for e in c.get("env") or []:
        if e.get("name") == "DCGM_IMAGE":
            print(e.get("value", ""))
' || true
}

_run_id_for() {
  local bench="$1" mode="$2" node="$3" short
  short="${node%%.*}"
  printf '%s-%s-%s-%s' "$(timestamp)" "$bench" "$mode" "$short"
}

# Shown before every run, whatever the mode: what will run, and the notes the spec builder made.
run_show_spec() {
  local bench="$1" profile="$2" mode="$3" target="$4" image note
  image="$(spec_get image)"
  info "benchmark : $bench ($(spec_get result_class)), profile $profile"
  info "mode      : $mode   target: $target   GPUs: $(spec_get gpu_count)"
  # Mode R's native runner uses the image's payload, reported when it is unpacked, not the image.
  [[ -z "$image" || "$(spec_get runner)" == native ]] || info "image     : $image"
  info "command   : $(spec_get command)"
  info "timeout   : $(spec_get timeout)s   load: $(spec_get load)   security: $(spec_get security)"
  while read -r note; do [[ -n "$note" ]] && warn "$note"; done < <(spec_get notes | python3 -c 'import json,sys; [print(n) for n in json.load(sys.stdin)]')
}

run_gate_load() {
  if [[ "$(spec_get load)" == sustained ]] && ((! APPROVE_LOAD)) && ((! DRY_RUN)); then
    die "this is a sustained-load / intrusive run. Re-run with --approve-load after checking the target:
  $1"
  fi
}

# Parse the output and write run.json. Extra arguments go to run-finalize. Returns 0 when passed.
run_finish() {
  head1 "Result"
  py parse "$RUN_DIR" | sed 's/^/  /' || warn "could not parse the output (raw files kept in $RUN_DIR/raw)"
  local fin_args=(--image-id "$RUN_IMAGE_ID" "$@") note status
  for note in "${RUN_NOTES[@]}"; do fin_args+=(--note "$note"); done
  for note in "${RUN_SECURITY_DEVIATIONS[@]}"; do fin_args+=(--security-deviation "$note"); done
  status="$(py run-finalize "$RUN_DIR" "${fin_args[@]}")"
  case "$status" in
    passed) ok "status: passed" ;;
    *) bad "status: $status (see $RUN_DIR)" ;;
  esac
  info "results: $RUN_DIR"
  [[ "$status" == passed ]]
}

bench_run() {
  local bench="$1"
  local mode="${OPT_MODE:-job}"
  case "$bench" in gpu-burn | nccl | hpl | hpl-mxp | vdbench | dcgm) ;; *) die "unknown benchmark: $bench" ;; esac
  if [[ "$mode" == rhel ]]; then
    bench_run_rhel "$bench"
    return
  fi
  need_cluster
  ensure_onboarded
  [[ -n "$OPT_NODE" ]] || die "--node is required. Benchmarks never pick a node for you."
  keep_awake
  local nodes=() n
  IFS=',' read -r -a nodes <<<"$OPT_NODE"
  for n in "${nodes[@]}"; do oc get node "$n" >/dev/null 2>&1 || die "node not found: $n"; done

  local profile="${OPT_PROFILE:-$(py default-profile "$bench")}"
  RUN_ID="$(_run_id_for "$bench" "$mode" "${nodes[0]}")"
  RUN_DIR="${OPT_OUT:-$BENCH_ROOT/results}/$RUN_ID"
  mkdir -p "$RUN_DIR"
  RUN_SPEC="$RUN_DIR/run-spec.json"
  RUN_NOTES=()
  RUN_SECURITY_DEVIATIONS=()
  RUN_IMAGE_ID=''

  head1 "Run $RUN_ID"
  print_target

  local facts="$RUN_DIR/gpu-facts.csv" facts_args=()
  if [[ "$bench" != vdbench ]]; then
    for n in "${nodes[@]}"; do
      local alloc
      alloc="$(node_gpu_allocatable "$n")"
      [[ "${alloc:-0}" -gt 0 ]] || die "$n has no allocatable nvidia.com/gpu (is the GPU Operator ready? ./bench operators status)"
    done
    driver_smi "${nodes[0]}" --query-gpu=index,name,memory.total,compute_cap,uuid --format=csv,noheader,nounits >"$facts" \
      || die "cannot query GPUs on ${nodes[0]} through the driver pod"
    facts_args=(--gpu-facts "$facts")
  fi

  if [[ "$bench" == dcgm && -z "${IMAGE_DCGM:-}" ]]; then
    IMAGE_DCGM="$(_resolve_dcgm_image)"
    [[ -n "$IMAGE_DCGM" ]] || IMAGE_DCGM="$(_resolve_dcgm_image_from_operator)"
    [[ -n "$IMAGE_DCGM" ]] || die "cannot determine the DCGM image from the ClusterPolicy; set IMAGE_DCGM"
    export IMAGE_DCGM
  fi

  # HPL-MxP keeps its FP64 matrix in host memory: size it by what a pod can still get on the node.
  if [[ "$bench" == hpl-mxp ]]; then
    local free min_free='' tmpd
    tmpd="$(mktemp -d)"
    for n in "${nodes[@]}"; do
      oc get node "$n" -o json >"$tmpd/node.json" || die "cannot read node $n"
      oc get pods -A --field-selector "spec.nodeName=$n" -o json >"$tmpd/pods.json" \
        || die "cannot list the pods on node $n"
      free="$(py node-free --node "$tmpd/node.json" --pods "$tmpd/pods.json")"
      [[ -z "$min_free" || "$free" -lt "$min_free" ]] && min_free="$free"
    done
    rm -rf "$tmpd"
    facts_args+=(--node-free-memory "$min_free")
  fi

  local set_args=() s
  for s in "${OPT_EXTRA[@]}"; do set_args+=(--set "$s"); done
  [[ -n "$OPT_DURATION" ]] && set_args+=(--duration "$OPT_DURATION")
  py run-spec "$bench" --profile "$profile" --mode "$mode" --nodes "$OPT_NODE" --gpus "${OPT_GPUS:-all}" \
    "${facts_args[@]}" "${set_args[@]}" --run-id "$RUN_ID" --out "$RUN_SPEC"

  local image
  image="$(spec_get image)"
  [[ -n "$image" ]] || die "no image configured for $(spec_get image_key) (images.env)"
  [[ "$image" != localhost/* ]] || die "$image is a local build name the cluster cannot pull.
  Push the images first: ./bench images push --set REGISTRY=<registry the cluster can pull from>"

  run_show_spec "$bench" "$profile" "$mode" "node(s) $OPT_NODE"
  run_gate_load "cluster $CLUSTER_API, node(s) $OPT_NODE"
  if [[ "$mode" == job && "$(spec_get needs_gpu)" == true ]] && ((! DRY_RUN)); then
    for n in "${nodes[@]}"; do assert_gpus_idle "$n"; done
  fi
  ((DRY_RUN)) || confirm "Start this run?" || die "cancelled"

  trap 'run_cleanup' EXIT
  trap 'run_cleanup; exit 130' INT TERM
  local marks=()
  ((DRY_RUN)) || for n in "${nodes[@]}"; do marks+=("$(kernel_mark "$n")"); done

  case "$mode" in
    job) run_mode_job || run_note "Mode C run did not complete normally" ;;
    podman) run_mode_podman ;;
    host) run_mode_host ;;
    *) die "--mode must be job, podman or host" ;;
  esac
  if ((DRY_RUN)); then
    run_cleanup
    trap - EXIT INT TERM
    ok "dry run complete: $RUN_DIR"
    return 0
  fi

  local i=0
  : >"$RUN_DIR/events.log"
  for n in "${nodes[@]}"; do
    kernel_events_since "$n" "${marks[$i]}" "$RUN_DIR/events-$n.log"
    sed "s/^/$n: /" "$RUN_DIR/events-$n.log" >>"$RUN_DIR/events.log"
    i=$((i + 1))
  done
  run_cleanup
  trap - EXIT INT TERM
  run_finish --cluster-api "$CLUSTER_API" --cluster-id "$CLUSTER_ID" --cluster-version "$CLUSTER_VERSION"
}

cmd_run() {
  parse_flags "$@"
  load_env
  [[ -n "${POSITIONAL[0]:-}" ]] || die "usage: ./bench run <gpu-burn|nccl|hpl|hpl-mxp|vdbench|dcgm> --node NODE [flags]"
  bench_run "${POSITIONAL[0]}"
}
