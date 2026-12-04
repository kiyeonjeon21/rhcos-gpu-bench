# shellcheck shell=bash
# Run lifecycle shared by all execution modes.
#
# Every run, whatever the mode, produces the same result directory:
#   run-spec.json   what was asked for (profile, command, image, parameters)
#   run.json        what happened (timestamps, exit status, image digest, cluster, node, notes)
#   raw/            files written by scripts/payload/entry.sh (stdout/stderr, telemetry, nvidia-smi)
#   events.log      new NVRM/Xid kernel messages on the node during the run
#   metrics.json    parsed benchmark metrics (benchlib/parse.py)
#   manifests.yaml  Kubernetes objects applied (Mode C) / podman-command.txt (Mode B)

RUN_ID=''
RUN_DIR=''
RUN_SPEC=''
RUN_NOTES=()
RUN_CLEANUP=()
RUN_CORDONED=()
RUN_IMAGE_ID=''
RUN_SECURITY_DEVIATIONS=()

run_note() {
  RUN_NOTES+=("$*")
  info "note: $*"
}

spec_get() { py json-get "$RUN_SPEC" "$1"; }

run_cleanup() {
  local i
  for ((i = ${#RUN_CLEANUP[@]} - 1; i >= 0; i--)); do
    eval "${RUN_CLEANUP[$i]}" >/dev/null 2>&1 || true
  done
  RUN_CLEANUP=()
  local n
  for n in "${RUN_CORDONED[@]}"; do
    oc adm uncordon "$n" >/dev/null 2>&1 && info "uncordoned $n"
    oc annotate node "$n" rhcos-gpu-bench.io/cordoned-by- >/dev/null 2>&1 || true
  done
  RUN_CORDONED=()
  node_disconnect
}

# ---------------------------------------------------------------------------
# Kernel GPU events (NVRM / Xid) during the run
# ---------------------------------------------------------------------------
_kernel_log() {
  local node="$1"
  if [[ -n "${RHEL_HOST:-}" && "$node" == "$RHEL_HOST" ]]; then
    rhel_kernel_log
  elif [[ -n "$NODE_AGENT_POD$NODE_SSH_HOST" && "$NODE_TARGET" == "$node" ]]; then
    node_sh 'dmesg 2>/dev/null || journalctl -k --no-pager -o short-monotonic'
  else
    local pod
    pod="$(driver_pod "$node")"
    [[ -n "$pod" ]] || return 1
    oc exec -n "$GPU_OPERATOR_NAMESPACE" "$pod" -c nvidia-driver-ctr -- dmesg 2>/dev/null
  fi
}

kernel_mark() {
  local node="$1" n
  if n="$(_kernel_log "$node" | wc -l)"; then
    printf '%s' "${n// /}"
  else
    printf '%s' -1
  fi
}

kernel_events_since() {
  local node="$1" mark="$2" out="$3"
  if [[ "$mark" == -1 ]]; then
    echo "kernel log not readable for $node; Xid events were not collected" >"$out"
    return 0
  fi
  _kernel_log "$node" | tail -n +"$((mark + 1))" | grep -E 'NVRM|Xid|nvidia|NVLink|nvswitch' >"$out" || true
  if grep -q 'Xid' "$out"; then
    warn "Xid events on $node during the run:"
    grep 'Xid' "$out" | head -n 10 | sed 's/^/      /'
  fi
}

# ---------------------------------------------------------------------------
# Mode C: Kubernetes Job
# ---------------------------------------------------------------------------
_pod_failure_reason() {
  oc get pod "$1" -n "$BENCH_NAMESPACE" -o json | python3 -c '
import json, sys
p = json.load(sys.stdin)
for c in p.get("status", {}).get("conditions", []):
    if c.get("type") == "PodScheduled" and c.get("status") == "False":
        print("unschedulable: " + c.get("message", "")); sys.exit()
for cs in p.get("status", {}).get("initContainerStatuses", []) + p.get("status", {}).get("containerStatuses", []):
    w = cs.get("state", {}).get("waiting") or {}
    if w.get("reason") in ("ErrImagePull", "ImagePullBackOff", "CreateContainerConfigError", "CreateContainerError", "InvalidImageName"):
        print(w["reason"] + ": " + w.get("message", "")); sys.exit()
'
}

_wait_pod_running() {
  local pod="$1" deadline=$((SECONDS + 1800)) phase reason
  while ((SECONDS < deadline)); do
    phase="$(oc get pod "$pod" -n "$BENCH_NAMESPACE" -o jsonpath='{.status.phase}' 2>/dev/null || true)"
    case "$phase" in
      Running | Succeeded | Failed) return 0 ;;
    esac
    reason="$(_pod_failure_reason "$pod" 2>/dev/null || true)"
    # Unschedulable is often transient (GPU still being released); give it 3 minutes.
    if [[ "$reason" == Err* || "$reason" == ImagePull* || "$reason" == Create* || "$reason" == Invalid* ]] \
      || { [[ "$reason" == unschedulable* ]] && ((SECONDS > deadline - 1800 + 180)); }; then
      bad "pod $pod cannot start: $reason"
      return 1
    fi
    sleep 5
  done
  bad "pod $pod not running after 30 min"
  return 1
}

_collect_from_pod() {
  local pod="$1"
  mkdir -p "$RUN_DIR/raw"
  oc exec -n "$BENCH_NAMESPACE" "$pod" -c bench -- tar -C /results -cf - . | tar -xf - -C "$RUN_DIR/raw"
  oc exec -n "$BENCH_NAMESPACE" "$pod" -c bench -- touch /results/.collected >/dev/null 2>&1 || true
}

run_mode_job() {
  local spec="$RUN_SPEC" sid cli_image='' nodes
  sid="$(python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest()[:8])' "$RUN_ID")"
  nodes="$(spec_get nodes | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')"
  if ((nodes > 1)); then
    cli_image="$(oc get istag cli:latest -n openshift -o jsonpath='{.image.dockerImageReference}')"
  fi
  py manifest-run --spec "$spec" --namespace "$BENCH_NAMESPACE" --cli-image "$cli_image" >"$RUN_DIR/manifests.yaml"
  [[ "$(spec_get storage.target 2>/dev/null || true)" != existing-pvc ]] || _assert_test_volume "$(spec_get storage.pvc)"
  if ((DRY_RUN)); then
    info "[dry-run] manifests written to $RUN_DIR/manifests.yaml"
    return 0
  fi
  RUN_CLEANUP+=("oc delete -f '$RUN_DIR/manifests.yaml' --ignore-not-found --wait=false")
  oc apply -f "$RUN_DIR/manifests.yaml" >/dev/null
  local pod
  if ((nodes > 1)); then
    pod="rgb-$(spec_get benchmark)-$sid-launcher"
  else
    local waited=0
    while ((waited < 120)); do
      pod="$(oc get pods -n "$BENCH_NAMESPACE" -l "job-name=rgb-$(spec_get benchmark)-$sid" -o name 2>/dev/null | head -n1)"
      pod="${pod#pod/}"
      [[ -n "$pod" ]] && break
      sleep 2
      waited=$((waited + 2))
    done
    [[ -n "$pod" ]] || {
      bad "Job created no pod"
      return 1
    }
  fi
  info "pod $pod"
  _wait_pod_running "$pod" || {
    oc describe pod "$pod" -n "$BENCH_NAMESPACE" >"$RUN_DIR/pod-describe.txt" 2>&1
    run_note "pod did not start; see pod-describe.txt"
    return 1
  }
  RUN_IMAGE_ID="$(oc get pod "$pod" -n "$BENCH_NAMESPACE" -o jsonpath='{.status.containerStatuses[0].imageID}')"
  oc logs -f "$pod" -n "$BENCH_NAMESPACE" -c bench >"$RUN_DIR/pod.log" 2>&1 &
  local logpid=$! timeout deadline phase
  timeout="$(spec_get timeout)"
  deadline=$((SECONDS + timeout + 600))
  while ((SECONDS < deadline)); do
    phase="$(oc get pod "$pod" -n "$BENCH_NAMESPACE" -o jsonpath='{.status.phase}' 2>/dev/null || true)"
    [[ "$phase" == Running ]] || break
    if oc exec -n "$BENCH_NAMESPACE" "$pod" -c bench -- test -f /results/.done >/dev/null 2>&1; then
      break
    fi
    sleep 10
  done
  if [[ "$phase" == Running ]]; then
    _collect_from_pod "$pod"
  else
    run_note "pod ended in phase ${phase:-unknown} before results could be collected"
    oc logs "$pod" -n "$BENCH_NAMESPACE" -c bench >"$RUN_DIR/pod.log" 2>&1 || true
  fi
  kill "$logpid" 2>/dev/null || true
  if ((nodes > 1)); then
    local w
    for w in $(oc get pods -n "$BENCH_NAMESPACE" -l "rhcos-gpu-bench.io/run=$sid,rhcos-gpu-bench.io/role=worker" -o name); do
      oc exec -n "$BENCH_NAMESPACE" "${w#pod/}" -- touch /tmp/.stop >/dev/null 2>&1 || true
    done
  fi
  # Let the pod reach a terminal phase (it exits once .collected exists), whether it passed or not.
  local waited=0
  while ((waited < 120)); do
    phase="$(oc get pod "$pod" -n "$BENCH_NAMESPACE" -o jsonpath='{.status.phase}' 2>/dev/null || true)"
    [[ "$phase" == Succeeded || "$phase" == Failed || -z "$phase" ]] && break
    sleep 2
    waited=$((waited + 2))
  done
  oc get pod "$pod" -n "$BENCH_NAMESPACE" -o json >"$RUN_DIR/pod.json" 2>/dev/null || true
}

# ---------------------------------------------------------------------------
# Shared Mode A/B preparation
# ---------------------------------------------------------------------------
HOST_DIR=''

_host_mode_prepare() {
  local node="$1" image="$2" sid
  sid="$(python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest()[:8])' "$RUN_ID")"
  # Modes A/B bypass the scheduler. Cordoning is the only thing that keeps Kubernetes from
  # placing a GPU pod on the node while the benchmark runs outside its view.
  if ! node_is_cordoned "$node"; then
    if ((OPT_CORDON)); then
      oc adm cordon "$node" >/dev/null || die "could not cordon $node"
      # The annotation lets `./bench cleanup` find nodes we cordoned if this process dies.
      oc annotate node "$node" --overwrite "rhcos-gpu-bench.io/cordoned-by=$RUN_ID" >/dev/null
      RUN_CORDONED+=("$node")
      ok "cordoned $node (uncordoned after the run)"
    else
      die "$node is schedulable. Modes A/B run outside Kubernetes, so the node must be cordoned first.
  Pass --cordon to cordon it for the duration of the run, or run: oc adm cordon $node"
    fi
  else
    ok "$node is cordoned"
  fi
  assert_gpus_idle "$node"

  head1 "Pre-pulling $image on $node through CRI-O"
  local pp="rgb-prepull-$sid"
  py manifest-prepull --namespace "$BENCH_NAMESPACE" --node "$node" --image "$image" --name "$pp" | oc apply -f - >/dev/null
  RUN_CLEANUP+=("oc delete pod '$pp' -n '$BENCH_NAMESPACE' --ignore-not-found --wait=false")
  oc wait --for=jsonpath='{.status.phase}'=Succeeded "pod/$pp" -n "$BENCH_NAMESPACE" --timeout=1800s >/dev/null \
    || die "pre-pull of $image on $node failed: $(_pod_failure_reason "$pp")"
  RUN_IMAGE_ID="$(oc get pod "$pp" -n "$BENCH_NAMESPACE" -o jsonpath='{.status.containerStatuses[0].imageID}')"
  oc delete pod "$pp" -n "$BENCH_NAMESPACE" --wait=false >/dev/null 2>&1 || true
  ok "image present: $RUN_IMAGE_ID"

  node_connect "$node" "$(($(spec_get timeout) + 3600))"
  HOST_DIR="/var/tmp/rhcos-gpu-bench/$RUN_ID"
  RUN_CLEANUP+=("node_sh 'rm -rf -- $HOST_DIR'")
  node_sh "set -e; mkdir -p $HOST_DIR/run/files $HOST_DIR/results; chmod 0711 $HOST_DIR; chmod 1777 $HOST_DIR/results"
  node_put "$BENCH_ROOT/scripts/payload/entry.sh" "$HOST_DIR/run/entry.sh" 0755
  node_put "$RUN_SPEC" "$HOST_DIR/run/run-spec.json"
  local f tmp
  tmp="$(mktemp -d)"
  python3 - "$RUN_SPEC" "$tmp" <<'PY'
import json, os, sys
spec = json.load(open(sys.argv[1]))
for name, content in (spec.get("files") or {}).items():
    open(os.path.join(sys.argv[2], name), "w").write(content)
PY
  for f in "$tmp"/*; do
    [[ -e "$f" ]] || continue
    node_put "$f" "$HOST_DIR/run/files/$(basename "$f")"
  done
  rm -rf "$tmp"
}

_host_versions() {
  # shellcheck disable=SC2016  # expands on the node
  node_sh 'echo "podman: $(podman --version 2>&1)"; echo "kernel: $(uname -r)"; echo "selinux: $(getenforce 2>&1)";
    echo "container_use_devices: $(getsebool container_use_devices 2>&1)"; rpm-ostree status --booted 2>/dev/null | sed -n 2,4p' \
    >"$RUN_DIR/host-environment.txt" 2>&1 || true
}

# ---------------------------------------------------------------------------
# Mode B: Podman on the node, outside Kubernetes
# ---------------------------------------------------------------------------
run_mode_podman() {
  local node image
  node="$(spec_get nodes.0)"
  image="$(spec_get image)"
  if ((DRY_RUN)); then
    info "[dry-run] would cordon-check $node, pre-pull $image, and run it with podman through CDI"
    return 0
  fi
  _host_mode_prepare "$node" "$image"
  _host_versions

  local devices=() needs_gpu
  needs_gpu="$(spec_get needs_gpu)"
  if [[ "$needs_gpu" == true ]]; then
    # shellcheck disable=SC2016  # expands on the node
    node_sh 'for f in /var/run/cdi/*.json /var/run/cdi/*.yaml /etc/cdi/*.json /etc/cdi/*.yaml; do [ -f "$f" ] && { echo "### $f"; cat "$f"; }; done; true' \
      >"$RUN_DIR/cdi-specs.txt"
    local n uuids
    n="$(spec_get gpu_count)"
    uuids="$(spec_get gpus | python3 -c "import json,sys; print(' '.join(g['uuid'] for g in json.load(sys.stdin)[:$n]))")"
    local all_flag=()
    [[ "$n" == "$(spec_get gpus | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')" ]] && all_flag=(--all)
    mapfile -t devices < <(py cdi-devices --specs "$RUN_DIR/cdi-specs.txt" --uuids "$uuids" "${all_flag[@]}")
    ((${#devices[@]})) || die "no usable NVIDIA CDI device on $node (see $RUN_DIR/cdi-specs.txt).
  Mode B needs the CDI specs the GPU Operator writes (CDI is on by default since operator 25.10).
  Generating specs on the host would modify the node and is not done automatically."
    ok "CDI devices: ${devices[*]}"
  fi

  local cname shm
  cname="rgb-$(basename "$HOST_DIR" | tail -c 9)"
  shm="$(spec_get shm)"
  local args=(run -d --name "$cname" --pull=never --network=none --ipc=private --shm-size "${shm%i}")
  args+=(-v "$HOST_DIR/run:/opt/rhcos-gpu-bench/run:ro,Z" -v "$HOST_DIR/results:/results:Z")
  # Same identity model as Mode C: never root inside the container unless the run is an explicit
  # privileged diagnostic. Rootful podman maps UID 1001 to host UID 1001, not to root.
  if [[ "$(spec_get security)" == privileged-diag ]]; then
    args+=(--privileged)
    RUN_SECURITY_DEVIATIONS+=("podman --privileged (DCGM_PRIVILEGED=1)")
  else
    args+=(--user 1001:0 --cap-drop=all --security-opt=no-new-privileges)
  fi
  local d
  for d in "${devices[@]}"; do args+=(--device "$d"); done
  if [[ "$(spec_get profile.PODMAN_LABEL_DISABLE 2>/dev/null)" == 1 ]]; then
    args+=(--security-opt label=disable)
    RUN_SECURITY_DEVIATIONS+=("podman --security-opt label=disable (SELinux separation off for this container)")
    warn "SELinux label separation disabled for this container (PODMAN_LABEL_DISABLE=1)"
  fi
  local storage_target
  storage_target="$(spec_get storage.target 2>/dev/null || true)"
  if [[ "$storage_target" == host-dir ]]; then
    local hd
    hd="$(spec_get storage.host_dir)"
    _verify_dedicated_mount "$hd"
    node_sh "mkdir -p '$hd/rhcos-gpu-bench-vdbench' && chmod 1777 '$hd/rhcos-gpu-bench-vdbench'"
    RUN_CLEANUP+=("node_sh \"rm -rf -- '$hd/rhcos-gpu-bench-vdbench'\"")
    args+=(-v "$hd/rhcos-gpu-bench-vdbench:/data/vdbench:z")
  fi
  local envs
  envs="$(
    python3 - "$RUN_SPEC" <<'PY'
import json, shlex, sys
s = json.load(open(sys.argv[1]))
env = {"BENCH_CMD": s["command"], "BENCH_RESULTS": "/results", "BENCH_TIMEOUT": str(s["timeout"]),
       "BENCH_TELEMETRY_INTERVAL": str(s["profile"].get("TELEMETRY_INTERVAL", "1")), "HOME": "/tmp"}
env.update(s.get("env") or {})
print(" ".join(shlex.quote(f"--env={k}={v}") for k, v in env.items()))
PY
  )"
  local q='' a
  for a in "${args[@]}"; do
    printf -v a '%q' "$a"
    q+="$a "
  done
  local cmdline qimage
  printf -v qimage '%q' "$image"
  cmdline="podman $q$envs $qimage /bin/sh /opt/rhcos-gpu-bench/run/entry.sh"
  printf '%s\n' "$cmdline" >"$RUN_DIR/podman-command.txt"
  RUN_CLEANUP+=("node_sh 'podman rm -f $cname'")
  node_sh "$cmdline" >/dev/null || die "podman run failed on $node (command in $RUN_DIR/podman-command.txt)"
  ok "container $cname started"
  local timeout deadline state
  timeout="$(spec_get timeout)"
  deadline=$((SECONDS + timeout + 600))
  while ((SECONDS < deadline)); do
    state="$(node_sh "podman inspect $cname --format '{{.State.Status}}'" 2>/dev/null || true)"
    [[ "$state" == running || "$state" == created ]] || break
    sleep 10
  done
  if [[ "$state" == running ]]; then
    run_note "container exceeded the timeout; stopped"
    node_sh "podman stop -t 30 $cname" >/dev/null || true
  fi
  node_sh "podman logs $cname" >"$RUN_DIR/container.log" 2>&1 || true
  node_fetch_dir "$HOST_DIR/results" "$RUN_DIR/raw"
}

# A PVC the user names is only written to when someone marked it as a test volume, so a typo or a
# copied profile cannot point a storage benchmark at a volume holding real data.
_assert_test_volume() {
  local pvc="$1" label
  label="$(oc get pvc "$pvc" -n "$BENCH_NAMESPACE" -o jsonpath='{.metadata.labels.rhcos-gpu-bench\.io/test-volume}' 2>/dev/null)" \
    || die "PVC $pvc not found in namespace $BENCH_NAMESPACE"
  [[ "$label" == true ]] || die "PVC $pvc is not labelled as a test volume. If it holds nothing you need:
  oc label pvc $pvc -n $BENCH_NAMESPACE rhcos-gpu-bench.io/test-volume=true"
  ok "PVC $pvc is labelled as a test volume"
  run_note "storage target: existing PVC $pvc (labelled test volume)"
}

_verify_dedicated_mount() {
  local dir="$1" out
  # Host storage tests only write into a directory that is its own mount point on a device other
  # than the one holding /sysroot (the RHCOS system disk).
  out="$(node_sh "set -e; d='$dir'; mountpoint -q \"\$d\" || { echo 'not-a-mount-point'; exit 0; };
    src=\$(findmnt -n -o SOURCE --target \"\$d\"); root=\$(findmnt -n -o SOURCE /sysroot 2>/dev/null || findmnt -n -o SOURCE /);
    pk() { lsblk -no PKNAME \"\$1\" 2>/dev/null | head -n1; }; [ \"\$(pk \$src)\" = \"\$(pk \$root)\" ] && echo 'system-disk' || echo \"ok \$src \$(findmnt -n -o FSTYPE --target \"\$d\")\"")"
  case "$out" in
    ok*)
      ok "dedicated host storage: $dir (${out#ok })"
      run_note "host storage target $dir: ${out#ok }"
      ;;
    not-a-mount-point) die "$dir is not a mount point. Host storage tests need a dedicated filesystem." ;;
    system-disk) die "$dir is on the same disk as the RHCOS system root. Refusing to benchmark the system disk." ;;
    *) die "could not verify $dir on the node: $out" ;;
  esac
}

# ---------------------------------------------------------------------------
# Mode A: binaries directly on the host
# ---------------------------------------------------------------------------
run_mode_host() {
  local node image
  node="$(spec_get nodes.0)"
  image="$(spec_get image)"
  if ((DRY_RUN)); then
    info "[dry-run] would cordon-check $node, copy the payload of $image to /var/tmp and run it with systemd-run"
    return 0
  fi
  _host_mode_prepare "$node" "$image"
  _host_versions
  local x="rgb-x-$RANDOM"
  # The payload is copied out of the image with podman; nothing is installed on the host and
  # /var/tmp is the writable, non-tmpfs location RHCOS provides.
  node_sh "set -e; podman create --name $x --pull=never '$image' true >/dev/null; podman cp $x:/opt/rhcos-gpu-bench/payload $HOST_DIR/payload; podman rm $x >/dev/null" \
    || die "could not extract the payload from $image on $node"
  ok "payload extracted to $HOST_DIR/payload"

  local needs_gpu driver_lib='' smi='nvidia-smi'
  needs_gpu="$(spec_get needs_gpu)"
  if [[ "$needs_gpu" == true ]]; then
    local probe
    # shellcheck disable=SC2016  # expands on the node
    probe="$(node_sh 'for d in /run/nvidia/driver/usr/lib64 /run/nvidia/driver/usr/lib/x86_64-linux-gnu /usr/lib64; do
        [ -e "$d/libcuda.so.1" ] && { echo "lib $d"; break; }; done
      for s in /run/nvidia/driver/usr/bin/nvidia-smi /usr/bin/nvidia-smi; do [ -x "$s" ] && { echo "smi $s"; break; }; done
      for n in /dev/nvidiactl /dev/nvidia-uvm /dev/nvidia0; do [ -e "$n" ] || echo "missing $n"; done')"
    printf '%s\n' "$probe" >"$RUN_DIR/host-driver-probe.txt"
    driver_lib="$(awk '$1=="lib"{print $2}' <<<"$probe")"
    smi="$(awk '$1=="smi"{print $2}' <<<"$probe")"
    [[ -n "$driver_lib" ]] || die "no libcuda.so.1 on the host or under /run/nvidia/driver.
  Mode A needs the user-space driver library from the GPU Operator's driver container root."
    if grep -q '^missing' <<<"$probe"; then
      die "GPU device nodes missing on the host: $(grep '^missing' <<<"$probe" | cut -d' ' -f2 | tr '\n' ' ')
  Creating device nodes would modify the host and is not done. See docs/execution-modes.md."
    fi
    run_note "host driver libraries from $driver_lib (GPU Operator driver container root mount)"
  fi
  if [[ "$(spec_get storage.target 2>/dev/null || true)" == host-dir ]]; then
    local hd
    hd="$(spec_get storage.host_dir)"
    _verify_dedicated_mount "$hd"
    node_sh "mkdir -p '$hd/rhcos-gpu-bench-vdbench'"
    RUN_CLEANUP+=("node_sh \"rm -rf -- '$hd/rhcos-gpu-bench-vdbench'\"")
  fi

  local cmd envs unit
  cmd="$(spec_get command)"
  cmd="${cmd//\/opt\/rhcos-gpu-bench\/payload/$HOST_DIR/payload}"
  cmd="${cmd//\/opt\/rhcos-gpu-bench\/run/$HOST_DIR/run}"
  unit="rgb-$(basename "$HOST_DIR" | tail -c 9)"
  envs="$(
    python3 - "$RUN_SPEC" "$HOST_DIR" "$driver_lib" "${smi:-nvidia-smi}" "$cmd" <<'PY'
import json, shlex, sys
s = json.load(open(sys.argv[1]))
host_dir, driver_lib, smi, cmd = sys.argv[2:6]
p = f"{host_dir}/payload"
ld = ":".join(x for x in (f"{p}/lib", f"{p}/openmpi/lib", driver_lib) if x)
path = ":".join((f"{p}/bin", f"{p}/openmpi/bin", f"{p}/vdbench", f"{p}/jre/bin", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin"))
env = {"BENCH_CMD": cmd, "BENCH_RESULTS": f"{host_dir}/results", "BENCH_WORKDIR": f"{host_dir}/results",
       "BENCH_TIMEOUT": str(s["timeout"]), "BENCH_NVIDIA_SMI": smi,
       "BENCH_TELEMETRY_INTERVAL": str(s["profile"].get("TELEMETRY_INTERVAL", "1")),
       "LD_LIBRARY_PATH": ld, "PATH": path, "OPAL_PREFIX": f"{p}/openmpi", "JAVA_HOME": f"{p}/jre", "HOME": "/tmp"}
if s.get("needs_gpu") and s.get("gpus") and s["gpu_count"] < len(s["gpus"]):
    env["CUDA_VISIBLE_DEVICES"] = ",".join(str(g["index"]) for g in s["gpus"][: s["gpu_count"]])
env.update(s.get("env") or {})
print(" ".join(shlex.quote(f"--setenv={k}={v}") for k, v in env.items()))
PY
  )"
  local cmdline="systemd-run --unit=$unit --collect --quiet --property=RuntimeMaxSec=$(($(spec_get timeout) + 300)) $envs /bin/sh $HOST_DIR/run/entry.sh"
  printf '%s\n' "$cmdline" >"$RUN_DIR/host-command.txt"
  RUN_CLEANUP+=("node_sh 'systemctl stop $unit'")
  node_sh "$cmdline" || die "systemd-run failed on $node (command in $RUN_DIR/host-command.txt)"
  ok "transient unit $unit started"
  local deadline=$((SECONDS + $(spec_get timeout) + 600)) state
  while ((SECONDS < deadline)); do
    state="$(node_sh "systemctl is-active $unit" 2>/dev/null || true)"
    [[ "$state" == active || "$state" == activating ]] || break
    sleep 10
  done
  node_sh "journalctl -u $unit --no-pager -o cat" >"$RUN_DIR/unit.log" 2>&1 || true
  node_fetch_dir "$HOST_DIR/results" "$RUN_DIR/raw"
}
