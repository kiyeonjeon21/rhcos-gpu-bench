# shellcheck shell=bash
# Mode R: a standalone RHEL server without OpenShift, driven on the server itself.
#
# For hardware acceptance before a cluster exists: the server has the NVIDIA driver installed the
# usual RHEL way (RPMs, plus the fabric manager on NVSwitch systems), and a hardware team runs
# ./bench on it like any other command-line tool. Results use the same format as Modes A-C, so a
# RHEL baseline can later be compared with the same benchmark on OpenShift (./bench compare).
#
#   gpu-burn, nccl, vdbench  payload binaries from the images, run as processes of the invoking user
#   hpl, hpl-mxp             the NGC image under podman, GPUs passed through CDI
#   dcgm                     the DCGM packages installed on the server (dcgmi, nv-hostengine)
#
# The payload comes from the offline bundle's OCI archives (images/<name>.oci.tar next to the
# toolkit, or BENCH_IMAGES_DIR), unpacked by benchlib/ociextract.py into .cache/payload/. Nothing
# is installed on the server; the toolkit never runs dnf, nvidia-ctk or systemctl.

RHEL_HOST=''
RHEL_OS=''
RHEL_KERNEL=''

_rhel_os_release() { cat "${BENCH_OS_RELEASE:-/etc/os-release}" 2>/dev/null; }

_rhel_os_field() { sed -n "s/^$1=\"\{0,1\}\([^\"]*\)\"\{0,1\}\$/\1/p" <<<"$2" | head -n1; }

# Mode R targets the machine it runs on. Refuse anything that is not a standalone Linux server:
# on an OpenShift node, benchmarks go through the cluster (Modes A-C) so the scheduler knows.
rhel_target() {
  local osr id
  osr="$(_rhel_os_release)"
  [[ -n "$osr" ]] || die "Mode R runs on the GPU server itself (a Linux host with the NVIDIA driver installed).
  No ${BENCH_OS_RELEASE:-/etc/os-release} here: copy the toolkit to the server and run it there."
  id="$(_rhel_os_field ID "$osr")"
  if [[ "$id" == rhcos || "$id" == scos || "$id" == fedora-coreos || -n "$(_rhel_os_field OPENSHIFT_VERSION "$osr")" ]]; then
    die "this is an OpenShift node ($id). Mode R is for standalone servers without OpenShift.
  Benchmark OpenShift nodes from a bastion: ./bench run <benchmark> --node <node> [--mode job|podman|host]"
  fi
  case "$id" in
    rhel | centos | rocky | almalinux | ol) ;;
    *) warn "this is $id, not RHEL; the run is recorded with the OS it ran on" ;;
  esac
  RHEL_HOST="$(uname -n)"
  RHEL_HOST="${RHEL_HOST%%.*}"
  RHEL_OS="$(_rhel_os_field PRETTY_NAME "$osr")"
  RHEL_KERNEL="$(uname -r)"
  if [[ -n "$OPT_NODE" && "$OPT_NODE" != "$RHEL_HOST" && "${OPT_NODE%%.*}" != "$RHEL_HOST" ]]; then
    die "Mode R runs on this server ($RHEL_HOST) only; --node names $OPT_NODE"
  fi
}

rhel_print_target() {
  info "server  : $RHEL_HOST ($RHEL_OS, kernel $RHEL_KERNEL)"
  info "user    : $(id -un)$( ((EUID == 0)) || printf ' (not root: the kernel log or DCGM may need root)')"
}

# The NVIDIA driver must work before anything else is worth trying.
rhel_require_driver() {
  command -v nvidia-smi >/dev/null || die "nvidia-smi not found: the NVIDIA driver is not installed on this server.
  Install it the RHEL way (NVIDIA's CUDA repository for RHEL, driver RPMs), then run ./bench preflight --mode rhel."
  local err
  err="$(nvidia-smi -L 2>&1)" || die "nvidia-smi does not work: $err"
  [[ -n "$err" ]] || die "nvidia-smi lists no GPU"
}

# NVSwitch systems (HGX H100/H200/B200/B300) need the fabric up before CUDA can use the GPUs.
rhel_check_fabric() {
  local xml problems
  xml="$(mktemp)"
  nvidia-smi -q -x >"$xml" 2>/dev/null || {
    rm -f "$xml"
    return 0
  }
  if ! problems="$(py smi-fabric "$xml")"; then
    rm -f "$xml"
    bad "NVSwitch fabric not ready:"
    sed 's/^/      /' <<<"$problems"
    die "CUDA cannot use these GPUs until the fabric is trained. On RHEL the nvidia-fabricmanager service
  does this (systemctl status nvidia-fabricmanager; its version must match the driver)."
  fi
  rm -f "$xml"
}

rhel_assert_gpus_idle() {
  local procs
  procs="$(nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv,noheader 2>/dev/null)" \
    || die "cannot query GPU processes with nvidia-smi"
  if [[ -n "${procs//[[:space:]]/}" ]]; then
    bad "GPU compute processes on $RHEL_HOST:"
    printf '      %s\n' "$procs"
    die "refusing to run: the GPUs are in use."
  fi
  ok "no GPU compute processes on $RHEL_HOST"
}

rhel_kernel_log() {
  local out
  if out="$(dmesg 2>/dev/null)" && [[ -n "$out" ]]; then
    printf '%s\n' "$out"
  else
    journalctl -k -b --no-pager -o short-monotonic 2>/dev/null
  fi
}

# Bytes of memory available for a new process (HPL-MxP keeps its FP64 matrix in host memory).
_rhel_mem_available() {
  awk '/^MemAvailable:/ {printf "%d", $2 * 1024}' /proc/meminfo
}

# Directory of OCI archives: BENCH_IMAGES_DIR, or images/ of the offline bundle around the toolkit.
_rhel_archive() {
  local name="$1" d
  for d in "${BENCH_IMAGES_DIR:-}" "$BENCH_ROOT/../images"; do
    [[ -n "$d" && -f "$d/$name.oci.tar" ]] && {
      printf '%s' "$(cd "$d" && pwd -P)/$name.oci.tar"
      return 0
    }
  done
  return 1
}

# Payload directory for an image built here (gpu-burn, nccl, vdbench). Sets RHEL_PAYLOAD_DIR, and
# RUN_IMAGE_ID to the image digest it came from. Not for $(...): both are globals of this shell.
RHEL_PAYLOAD_DIR=''
rhel_payload() {
  local name="$1" ref="$2" archive cache="$BENCH_ROOT/.cache/payload" dir
  if archive="$(_rhel_archive "$name")"; then
    log "payload of $name from $archive"
    dir="$(py oci-extract --archive "$archive" --name "$name" --cache "$cache")" || die "could not unpack $archive"
    # "<archive>@sha256:..." so run.json records the digest the binaries came from.
    RUN_IMAGE_ID="$(basename "$archive")@$(cat "$dir/.image-digest")"
  elif command -v podman >/dev/null && podman image exists "$ref" 2>/dev/null; then
    local id x
    id="$(podman image inspect "$ref" --format '{{.Id}}')"
    dir="$cache/$name-podman-${id:0:12}"
    if [[ ! -d "$dir" ]]; then
      log "payload of $name from the local image $ref"
      mkdir -p "$cache"
      x="rgb-x-$RANDOM"
      podman create --name "$x" --pull=never "$ref" true >/dev/null || die "podman create $ref failed"
      podman cp "$x:/opt/rhcos-gpu-bench/payload" "$dir.tmp" && mv "$dir.tmp" "$dir"
      podman rm "$x" >/dev/null
      [[ -d "$dir" ]] || die "could not copy the payload out of $ref"
    fi
    RUN_IMAGE_ID="$ref@$(podman image inspect "$ref" --format '{{.Digest}}')"
  else
    die "no $name payload on this server. Mode R reads it from the offline bundle:
  images/$name.oci.tar next to the toolkit directory, or set BENCH_IMAGES_DIR=<dir with $name.oci.tar>.
  (With podman and the image $ref already loaded, that works too.)"
  fi
  RHEL_PAYLOAD_DIR="$dir"
}

# Version of the DCGM installed here, or "none". `dcgmi --version` starts with a blank line.
rhel_dcgm_version() {
  local v=''
  command -v dcgmi >/dev/null && v="$(dcgmi --version 2>/dev/null | sed -n 's/.*[Vv]ersion *: *//p' | head -n1)"
  printf '%s' "${v:-none}"
}

# SELinux keeps containers off the GPU device nodes (labelled xserver_misc_device_t) unless an
# administrator turned on container_use_devices: NVML in the container then fails with
# "Insufficient Permissions" and HPL reports no driver. True when that would block a podman run.
rhel_selinux_blocks_gpu() {
  command -v getenforce >/dev/null || return 1
  [[ "$(getenforce 2>/dev/null)" == Enforcing ]] || return 1
  [[ "$(getsebool container_use_devices 2>/dev/null)" != *"--> on" ]]
}
RHEL_SELINUX_HINT="SELinux is enforcing and container_use_devices is off, so a container cannot open the GPUs.
  Either an administrator allows containers to use devices (once, for the server):
    setsebool -P container_use_devices on
  or this run alone turns off SELinux separation for its container (recorded in run.json):
    --set PODMAN_LABEL_DISABLE=1"

# The podman image to run for an NGC image, loaded from the bundle when needed. Sets RHEL_IMAGE
# (what to pass to podman run) and RUN_IMAGE_ID (what the run record names). Not for $(...).
RHEL_IMAGE=''
rhel_podman_image() {
  local name="$1" ref="$2" archive
  if podman image exists "$ref" 2>/dev/null; then
    RHEL_IMAGE="$ref"
    RUN_IMAGE_ID="$ref"
  elif archive="$(_rhel_archive "$name")"; then
    info "loading $name into podman from $archive (once)"
    RHEL_IMAGE="$(podman pull -q "oci-archive:$archive")" || die "podman could not load $archive"
    RUN_IMAGE_ID="$(basename "$archive")@$(py oci-digest --archive "$archive")"
  else
    info "pulling $ref"
    podman pull -q "$ref" >/dev/null || die "cannot pull $ref and no images/$name.oci.tar in the bundle"
    RHEL_IMAGE="$ref"
    RUN_IMAGE_ID="$ref"
  fi
}

_rhel_versions() {
  {
    echo "os: $RHEL_OS"
    echo "kernel: $RHEL_KERNEL"
    echo "user: $(id -un) (uid $EUID)"
    echo "driver: $(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -n1)"
    echo "nvidia module: $(head -n1 /proc/driver/nvidia/version 2>/dev/null)"
    echo "fabric manager: $(systemctl is-active nvidia-fabricmanager 2>/dev/null || echo n/a)"
    echo "persistenced: $(systemctl is-active nvidia-persistenced 2>/dev/null || echo n/a)"
    echo "podman: $(podman --version 2>/dev/null || echo none)"
    echo "selinux: $(getenforce 2>/dev/null || echo n/a)"
    echo "container_use_devices: $(getsebool container_use_devices 2>/dev/null | awk '{print $3}')"
    echo "dcgm: $(rhel_dcgm_version)"
  } >"$RUN_DIR/host-environment.txt" 2>&1
}

_rhel_write_run_dir() {
  local work="$1"
  mkdir -p "$work/files" "$RUN_DIR/raw"
  cp "$BENCH_ROOT/scripts/payload/entry.sh" "$work/entry.sh"
  chmod 0755 "$work/entry.sh"
  cp "$RUN_SPEC" "$work/run-spec.json"
  python3 - "$RUN_SPEC" "$work/files" <<'PY'
import json, os, sys
spec = json.load(open(sys.argv[1]))
for name, content in (spec.get("files") or {}).items():
    open(os.path.join(sys.argv[2], name), "w").write(content)
PY
}

_rhel_payload_name() {
  case "$(spec_get image_key)" in
    IMAGE_GPU_BURN) echo gpu-burn ;;
    IMAGE_NCCL) echo nccl ;;
    IMAGE_VDBENCH) echo vdbench ;;
    IMAGE_HPC_BENCHMARKS) echo hpc-benchmarks ;;
    *) echo '' ;;
  esac
}

# Native runner: entry.sh as a process of the invoking user, in the foreground. For long runs over
# SSH, start ./bench inside tmux or screen so a dropped connection does not end the run.
_rhel_native() {
  local work="$1" name payload='' cmd
  name="$(_rhel_payload_name)"
  if [[ "$(spec_get benchmark)" == dcgm ]]; then
    if ! command -v dcgmi >/dev/null || ! command -v nv-hostengine >/dev/null; then
      die "DCGM is not installed on this server (dcgmi, nv-hostengine).
  Install NVIDIA's datacenter-gpu-manager-4 packages for this CUDA major version, or skip DCGM."
    fi
    RUN_IMAGE_ID="host DCGM $(rhel_dcgm_version)"
  elif ((DRY_RUN)); then
    local src
    if src="$(_rhel_archive "$name")"; then
      info "[dry-run] payload from $src"
    elif command -v podman >/dev/null && podman image exists "$(spec_get image)" 2>/dev/null; then
      info "[dry-run] payload from the local podman image $(spec_get image)"
    else
      warn "no $name payload here (images/$name.oci.tar or BENCH_IMAGES_DIR): a real run would stop"
    fi
  else
    rhel_payload "$name" "$(spec_get image)"
    payload="$RHEL_PAYLOAD_DIR"
    ok "payload $payload ($RUN_IMAGE_ID)"
  fi
  if [[ "$(spec_get storage.target 2>/dev/null || true)" == host-dir ]]; then
    local hd
    hd="$(spec_get storage.host_dir)"
    _rhel_verify_dedicated_mount "$hd"
    mkdir -p "$hd/rhcos-gpu-bench-vdbench"
    RUN_CLEANUP+=("rm -rf -- '$hd/rhcos-gpu-bench-vdbench'")
  fi
  cmd="$(spec_get command)"
  cmd="${cmd//\/opt\/rhcos-gpu-bench\/payload/$payload}"
  cmd="${cmd//\/opt\/rhcos-gpu-bench\/run/$work}"
  local envs=()
  mapfile -d '' -t envs < <(
    python3 - "$RUN_SPEC" "$payload" "$cmd" "$RUN_DIR/raw" <<'PY'
import json, os, sys
s = json.load(open(sys.argv[1]))
p, cmd, results = sys.argv[2:5]
paths = [f"{p}/bin", f"{p}/openmpi/bin", f"{p}/vdbench", f"{p}/jre/bin"] if p else []
libs = [f"{p}/lib", f"{p}/openmpi/lib"] if p else []
env = {"BENCH_CMD": cmd, "BENCH_RESULTS": results, "BENCH_WORKDIR": results, "BENCH_TIMEOUT": str(s["timeout"]),
       "BENCH_TELEMETRY_INTERVAL": str(s["profile"].get("TELEMETRY_INTERVAL", "1")),
       "PATH": ":".join(paths + [os.environ.get("PATH", "/usr/sbin:/usr/bin")])}
ld = ":".join(libs + [x for x in [os.environ.get("LD_LIBRARY_PATH", "")] if x])
if ld:
    env["LD_LIBRARY_PATH"] = ld
if p:
    env.update({"OPAL_PREFIX": f"{p}/openmpi", "JAVA_HOME": f"{p}/jre"})
if s.get("needs_gpu") and s.get("gpus") and s["gpu_count"] < len(s["gpus"]):
    env["CUDA_VISIBLE_DEVICES"] = ",".join(str(g["index"]) for g in s["gpus"][: s["gpu_count"]])
env.update(s.get("env") or {})
for k, v in env.items():
    sys.stdout.write(f"{k}={v}\0")
PY
  )
  printf '%s\n' "${envs[@]}" "/bin/sh $work/entry.sh" >"$RUN_DIR/host-command.txt"
  if ((DRY_RUN)); then
    info "[dry-run] would run entry.sh here as $(id -un) (environment in $RUN_DIR/host-command.txt)"
    return 0
  fi
  head1 "Running on $RHEL_HOST"
  env "${envs[@]}" /bin/sh "$work/entry.sh" || true
}

# Podman runner for the NGC image (HPL, HPL-MxP). GPUs come from the CDI spec the administrator
# generated with nvidia-ctk; the toolkit only reads it.
_rhel_podman() {
  local work="$1" name image
  command -v podman >/dev/null || die "$(spec_get benchmark) runs from NVIDIA's container image and needs podman on this server
  (dnf install podman), plus a CDI spec for the GPUs (nvidia-container-toolkit: nvidia-ctk cdi generate)."
  if rhel_selinux_blocks_gpu && [[ "$(spec_get profile.PODMAN_LABEL_DISABLE 2>/dev/null)" != 1 ]]; then
    if ((DRY_RUN)); then
      warn "$RHEL_SELINUX_HINT
  A real run would stop here."
    else
      die "$RHEL_SELINUX_HINT"
    fi
  fi
  name="$(_rhel_payload_name)"
  local specs="$RUN_DIR/cdi-specs.txt" f
  : >"$specs"
  for f in /etc/cdi/*.yaml /etc/cdi/*.json /var/run/cdi/*.yaml /var/run/cdi/*.json; do
    [[ -f "$f" ]] && {
      echo "### $f"
      cat "$f"
    } >>"$specs"
  done
  local n uuids indices all_flag=() devices=()
  n="$(spec_get gpu_count)"
  uuids="$(spec_get gpus | python3 -c "import json,sys; print(' '.join(g['uuid'] for g in json.load(sys.stdin)[:$n]))")"
  indices="$(spec_get gpus | python3 -c "import json,sys; print(' '.join(str(g['index']) for g in json.load(sys.stdin)[:$n]))")"
  [[ "$n" == "$(spec_get gpus | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')" ]] && all_flag=(--all)
  mapfile -t devices < <(py cdi-devices --specs "$specs" --uuids "$uuids" --indices "$indices" "${all_flag[@]}")
  ((${#devices[@]})) || die "no NVIDIA CDI device for the GPUs on this server (read /etc/cdi and /var/run/cdi).
  An administrator generates the spec once with the NVIDIA Container Toolkit:
    nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml"
  ok "CDI devices: ${devices[*]}"
  if ((DRY_RUN)); then
    info "[dry-run] would run $(spec_get image) under podman with ${devices[*]}"
    return 0
  fi
  # Digest only: skopeo, and so podman's oci and docker transports, refuse "name:tag@sha256:...".
  rhel_podman_image "$name" "$(py image-ref "$(spec_get image_key)" --pull)"
  image="$RHEL_IMAGE"

  chmod 1777 "$RUN_DIR/raw"
  local cname shm args
  cname="rgb-$(printf '%s' "$RUN_ID" | python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest()[:8])')"
  shm="$(spec_get shm)"
  args=(run --rm --name "$cname" --pull=never --network=none --ipc=private --shm-size "${shm%i}")
  args+=(-v "$work:/opt/rhcos-gpu-bench/run:ro,Z" -v "$RUN_DIR/raw:/results:Z")
  # Never root inside the container: UID 1001 under rootful podman, the invoking user's own IDs
  # under rootless podman (so the result files stay theirs).
  if ((EUID == 0)); then
    args+=(--user 1001:0)
  else
    args+=(--userns=keep-id --user "$(id -u):$(id -g)")
  fi
  args+=(--cap-drop=all --security-opt=no-new-privileges)
  local d
  for d in "${devices[@]}"; do args+=(--device "$d"); done
  if [[ "$(spec_get profile.PODMAN_LABEL_DISABLE 2>/dev/null)" == 1 ]]; then
    args+=(--security-opt label=disable)
    RUN_SECURITY_DEVIATIONS+=("podman --security-opt label=disable (SELinux separation off for this container)")
    warn "SELinux label separation disabled for this container (PODMAN_LABEL_DISABLE=1)"
  fi
  local envs=()
  mapfile -d '' -t envs < <(
    python3 - "$RUN_SPEC" <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))
env = {"BENCH_CMD": s["command"], "BENCH_RESULTS": "/results", "BENCH_TIMEOUT": str(s["timeout"]),
       "BENCH_TELEMETRY_INTERVAL": str(s["profile"].get("TELEMETRY_INTERVAL", "1")), "HOME": "/tmp"}
env.update(s.get("env") or {})
for k, v in env.items():
    sys.stdout.write(f"--env={k}={v}\0")
PY
  )
  args+=("${envs[@]}" "$image" /bin/sh /opt/rhcos-gpu-bench/run/entry.sh)
  quote_cmd podman "${args[@]}" >"$RUN_DIR/podman-command.txt"
  RUN_CLEANUP+=("podman rm -f $cname")
  head1 "Running $(spec_get benchmark) under podman on $RHEL_HOST"
  podman "${args[@]}" || true
}

_rhel_verify_dedicated_mount() {
  local dir="$1" src root pk_src pk_root
  mountpoint -q "$dir" || die "$dir is not a mount point. Host storage tests need a dedicated filesystem."
  src="$(findmnt -n -o SOURCE --target "$dir")"
  root="$(findmnt -n -o SOURCE /)"
  pk_src="$(lsblk -no PKNAME "$src" 2>/dev/null | head -n1)"
  pk_root="$(lsblk -no PKNAME "$root" 2>/dev/null | head -n1)"
  [[ "$src" != "$root" && (-z "$pk_src" || "$pk_src" != "$pk_root") ]] \
    || die "$dir is on the same disk as the root filesystem. Refusing to benchmark the system disk."
  ok "dedicated storage: $dir ($src $(findmnt -n -o FSTYPE --target "$dir"))"
  run_note "host storage target $dir: $src"
}

bench_run_rhel() {
  local bench="$1"
  rhel_target
  keep_awake
  local profile="${OPT_PROFILE:-$(py default-profile "$bench")}"
  RUN_ID="$(timestamp)-$bench-rhel-$RHEL_HOST"
  RUN_DIR="${OPT_OUT:-$BENCH_ROOT/results}/$RUN_ID"
  mkdir -p "$RUN_DIR"
  RUN_SPEC="$RUN_DIR/run-spec.json"
  RUN_NOTES=()
  RUN_SECURITY_DEVIATIONS=()
  RUN_IMAGE_ID=''

  head1 "Run $RUN_ID"
  rhel_print_target

  local facts_args=()
  if [[ "$bench" != vdbench ]]; then
    rhel_require_driver
    rhel_check_fabric
    nvidia-smi --query-gpu=index,name,memory.total,compute_cap,uuid --format=csv,noheader,nounits >"$RUN_DIR/gpu-facts.csv" \
      || die "cannot query the GPUs with nvidia-smi"
    facts_args=(--gpu-facts "$RUN_DIR/gpu-facts.csv")
  fi
  [[ "$bench" != hpl-mxp ]] || facts_args+=(--node-free-memory "$(_rhel_mem_available)")

  local set_args=() s
  for s in "${OPT_EXTRA[@]}"; do set_args+=(--set "$s"); done
  [[ -n "$OPT_DURATION" ]] && set_args+=(--duration "$OPT_DURATION")
  py run-spec "$bench" --profile "$profile" --mode rhel --nodes "$RHEL_HOST" --gpus "${OPT_GPUS:-all}" \
    "${facts_args[@]}" "${set_args[@]}" --run-id "$RUN_ID" --out "$RUN_SPEC"

  run_show_spec "$bench" "$profile" "rhel ($(spec_get runner))" "$RHEL_HOST"
  run_gate_load "server $RHEL_HOST"
  [[ "$(spec_get needs_gpu)" != true ]] || ((DRY_RUN)) || rhel_assert_gpus_idle
  ((DRY_RUN)) || confirm "Start this run?" || die "cancelled"

  trap 'run_cleanup' EXIT
  trap 'run_cleanup; exit 130' INT TERM
  local mark=''
  ((DRY_RUN)) || mark="$(kernel_mark "$RHEL_HOST")"
  local work="$RUN_DIR/run"
  _rhel_write_run_dir "$work"
  _rhel_versions
  case "$(spec_get runner)" in
    native) _rhel_native "$work" ;;
    podman) _rhel_podman "$work" ;;
    *) die "no Mode R runner for $bench" ;;
  esac
  if ((DRY_RUN)); then
    run_cleanup
    trap - EXIT INT TERM
    ok "dry run complete: $RUN_DIR"
    return 0
  fi
  kernel_events_since "$RHEL_HOST" "$mark" "$RUN_DIR/events.log"
  run_cleanup
  trap - EXIT INT TERM
  run_finish --host-name "$RHEL_HOST" --host-os "$RHEL_OS" --host-kernel "$RHEL_KERNEL"
}
