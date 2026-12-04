# shellcheck shell=bash
# ./bench preflight [--kubeconfig PATH]
# ./bench preflight --mode rhel             this standalone RHEL server (Mode R)
#
# Read-only checks in three groups. Each group is skipped when it does not apply:
#   local    tools on this machine (bastion or laptop)
#   aws      only when .env defines an AWS lab (AWS_PROFILE + CLUSTER_NAME)
#   cluster  only when a target cluster is selected (--kubeconfig, the lab, or $KUBECONFIG)

_pf_failed=0
_pf_fail() {
  bad "$*"
  _pf_failed=1
}

_pf_local() {
  head1 "Local tools"
  ok "bash ${BASH_VERSION%%(*}"
  local pyv
  pyv="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)" || pyv=''
  if [[ -z "$pyv" ]]; then
    _pf_fail "python3 not found (3.9+ required; standard library only)"
  elif python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
    ok "python3 $pyv"
  else
    _pf_fail "python3 $pyv is older than 3.9"
  fi
  local c
  for c in tar gzip base64 awk sed; do
    command -v "$c" >/dev/null || _pf_fail "$c not found"
  done
  if command -v sha256sum >/dev/null || command -v shasum >/dev/null; then ok "sha256 tool"; else _pf_fail "sha256sum/shasum not found"; fi
  if command -v oc >/dev/null; then
    ok "oc $(oc version --client 2>/dev/null | awk '/Client Version/{print $3}') ($(command -v oc))"
  else
    _pf_fail "oc not found (./bench tools fetch oc, or install from the OpenShift mirror)"
  fi
  if command -v podman >/dev/null; then
    ok "podman $(podman --version | awk '{print $3}') (image build/push)"
  elif command -v docker >/dev/null; then
    ok "docker $(docker version --format '{{.Client.Version}}' 2>/dev/null) (image build/push)"
  else
    info "no podman/docker: ./bench images is unavailable here (benchmarks still run)"
  fi
  if command -v skopeo >/dev/null; then ok "skopeo $(skopeo --version | awk '{print $3}') (bundle push)"; fi
  if command -v oc-mirror >/dev/null; then ok "oc-mirror (operator catalog mirroring)"; else info "no oc-mirror (only needed to mirror operator catalogs; Linux only)"; fi
  if [[ -f "$BENCH_ROOT/.env" ]]; then ok ".env present"; else info "no .env (only needed for the AWS lab)"; fi
  return 0
}

_pf_aws() {
  head1 "AWS lab"
  require_cmds aws
  ok "aws $(aws --version 2>&1 | awk '{print $1}' | cut -d/ -f2), profile $AWS_PROFILE, region $REGION"
  # A cheap, real read call. sts get-caller-identity is avoided on purpose: it overwrites the
  # access key's "last used" data that the account owner relies on for key hygiene.
  if aws_r ec2 describe-availability-zones --zone-names "$AZ" --query 'AvailabilityZones[0].State' --output text >/dev/null 2>&1; then
    ok "credentials work for $REGION (zone $AZ)"
  else
    _pf_fail "cannot call EC2 in $REGION with profile $AWS_PROFILE (expired SSO session or wrong profile?)"
    return 0
  fi
  if [[ -x "$BENCH_ROOT/bin/openshift-install" ]]; then
    local v
    v="$("$BENCH_ROOT/bin/openshift-install" version 2>/dev/null | awk 'NR==1{print $2}')"
    if [[ "$v" == "$OCP_VERSION" ]]; then
      ok "openshift-install $v"
    else
      _pf_fail "bin/openshift-install is $v, .env wants $OCP_VERSION (./bench tools fetch)"
    fi
  else
    _pf_fail "bin/openshift-install missing (./bench tools fetch)"
  fi
  if [[ -f "$PULL_SECRET_PATH" ]]; then
    if python3 - "$PULL_SECRET_PATH" <<'PY'
import json, sys
auths = json.load(open(sys.argv[1])).get("auths", {})
need = ["cloud.openshift.com", "quay.io", "registry.redhat.io", "registry.connect.redhat.com"]
missing = [r for r in need if r not in auths]
if missing:
    print("  pull secret lacks: " + ", ".join(missing)); sys.exit(1)
PY
    then
      ok "pull secret has the Red Hat registries ($PULL_SECRET_PATH)"
    else
      _pf_fail "pull secret incomplete; download a fresh one from console.redhat.com/openshift/install/pull-secret"
    fi
    local mode
    mode="$(stat -f %Lp "$PULL_SECRET_PATH" 2>/dev/null || stat -c %a "$PULL_SECRET_PATH")"
    [[ "$mode" == 600 || "$mode" == 400 ]] || warn "pull secret mode is $mode; chmod 600 $PULL_SECRET_PATH"
  else
    _pf_fail "pull secret not found: $PULL_SECRET_PATH"
  fi
  if [[ -f "${SSH_KEY_PATH}.pub" ]]; then
    ok "SSH public key ${SSH_KEY_PATH}.pub"
  else
    _pf_fail "SSH key ${SSH_KEY_PATH}.pub missing (ssh-keygen -t ed25519 -N '' -f $SSH_KEY_PATH)"
  fi
  if find_hosted_zone_id >/dev/null 2>&1; then
    ok "public hosted zone $BASE_DOMAIN"
  else
    _pf_fail "no public Route 53 hosted zone for $BASE_DOMAIN"
  fi
  if offered_in_az "$GPU_INSTANCE_TYPE" "$AZ"; then
    ok "$GPU_INSTANCE_TYPE offered in $AZ"
  else
    _pf_fail "$GPU_INSTANCE_TYPE not offered in $AZ (offered in: $(azs_offering "$GPU_INSTANCE_TYPE" | tr '\n' ' '))"
  fi
  check_quota_headroom "$GPU_INSTANCE_TYPE" 1 || _pf_failed=1
  if [[ -d "$CLUSTER_DIR" && -f "$CLUSTER_DIR/metadata.json" ]]; then
    warn "a cluster named $CLUSTER_NAME already exists locally ($CLUSTER_DIR); ./bench aws status"
  fi
}

_pf_cluster() {
  head1 "Target cluster"
  local kc
  kc="$(resolve_kubeconfig)" || {
    info "no cluster selected (--kubeconfig or KUBECONFIG); skipped"
    return 0
  }
  need_cluster
  print_target
  local nodes gpu_nodes
  nodes="$(oc get nodes --no-headers 2>/dev/null | wc -l | tr -d ' ')"
  gpu_nodes="$(oc get nodes -l nvidia.com/gpu.present=true -o name 2>/dev/null | wc -l | tr -d ' ')"
  ok "$nodes node(s), $gpu_nodes with nvidia.com/gpu.present"
  if oc auth can-i '*' '*' --all-namespaces >/dev/null 2>&1; then
    ok "cluster-admin"
  else
    warn "not cluster-admin: setup, operators and host facts need it; runs need edit rights in $BENCH_NAMESPACE"
  fi
  local state
  state="$(oc get clusterpolicy -o jsonpath='{.items[0].status.state}' 2>/dev/null || true)"
  if [[ "$state" == ready ]]; then
    ok "GPU Operator ClusterPolicy ready"
  elif [[ -n "$state" ]]; then
    warn "ClusterPolicy state: $state"
  else
    info "GPU Operator not installed (./bench operators install)"
  fi
  local id
  id="$(oc get ns "$BENCH_NAMESPACE" -o jsonpath='{.metadata.annotations.rhcos-gpu-bench\.io/cluster-id}' 2>/dev/null || true)"
  if [[ "$id" == "$CLUSTER_ID" ]]; then ok "onboarded ($BENCH_NAMESPACE)"; else info "not onboarded (./bench setup)"; fi
  if oc get istag tools:latest -n openshift >/dev/null 2>&1; then
    ok "release tools image available (Modes A/B node agent)"
  else
    warn "imagestream openshift/tools:latest not found; Modes A/B cannot start a node agent"
  fi
}

# Mode R: what this standalone server can run. Driver problems fail; missing optional parts
# (podman for HPL, DCGM) only say which benchmarks are unavailable.
_pf_rhel() {
  head1 "This server (Mode R)"
  rhel_target
  rhel_print_target
  ok "bash ${BASH_VERSION%%(*}"
  local pyv
  pyv="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)" || pyv=''
  if [[ -n "$pyv" ]] && python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
    ok "python3 $pyv"
  else
    _pf_fail "python3 3.9 or newer is required (found: ${pyv:-none})"
  fi

  head1 "NVIDIA driver"
  if ! command -v nvidia-smi >/dev/null; then
    _pf_fail "nvidia-smi not found: install the NVIDIA driver (NVIDIA's CUDA repository for RHEL)"
    return 0
  fi
  local gpus
  if ! gpus="$(nvidia-smi -L 2>&1)" || [[ -z "$gpus" ]]; then
    _pf_fail "nvidia-smi does not list GPUs: ${gpus:-no output}"
    return 0
  fi
  ok "driver $(nvidia-smi --query-gpu=driver_version --format=csv,noheader | head -n1), $(wc -l <<<"$gpus" | tr -d ' ') GPU(s)"
  sed 's/ (UUID.*//; s/^/      /' <<<"$gpus"
  info "kernel module: $(head -n1 /proc/driver/nvidia/version 2>/dev/null | sed 's/  */ /g' || echo unknown)"
  local xml problems
  xml="$(mktemp)"
  if nvidia-smi -q -x >"$xml" 2>/dev/null; then
    if problems="$(py smi-fabric "$xml")"; then
      ok "NVSwitch fabric: ready or not applicable"
    else
      _pf_fail "NVSwitch fabric not ready (nvidia-fabricmanager must run, matching the driver version):"
      sed 's/^/      /' <<<"$problems"
    fi
  fi
  rm -f "$xml"
  local pm
  pm="$(nvidia-smi --query-gpu=persistence_mode --format=csv,noheader | sort -u | tr '\n' ' ')"
  if [[ "$pm" == "Enabled " ]]; then
    ok "persistence mode enabled"
  else
    info "persistence mode: $pm(nvidia-persistenced keeps the driver loaded between runs; recommended)"
  fi

  head1 "Benchmarks available here"
  local n archive key ref
  for n in gpu-burn nccl; do
    key="IMAGE_${n//-/_}"
    ref="$(python3 -c 'import os,sys; from benchlib.benchmarks import load_images; print(load_images(os.environ["BENCH_ROOT"]).get(sys.argv[1], ""))' "${key^^}")"
    if archive="$(_rhel_archive "$n")"; then
      ok "$n: payload from $archive"
    elif command -v podman >/dev/null && podman image exists "$ref" 2>/dev/null; then
      ok "$n: payload from the local podman image"
    else
      _pf_fail "$n: no payload (images/$n.oci.tar from the offline bundle, or BENCH_IMAGES_DIR)"
    fi
  done
  if command -v podman >/dev/null; then
    local spec cdi=''
    for spec in /etc/cdi/*.yaml /etc/cdi/*.json /var/run/cdi/*.yaml /var/run/cdi/*.json; do
      [[ -f "$spec" ]] && grep -q 'nvidia.com/gpu' "$spec" && cdi="$spec"
    done
    if [[ -n "$cdi" ]]; then
      ok "hpl, hpl-mxp: podman $(podman --version | awk '{print $3}') with an NVIDIA CDI spec"
    else
      warn "hpl, hpl-mxp: podman is here but no NVIDIA CDI spec (nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml)"
    fi
    if _rhel_archive hpc-benchmarks >/dev/null; then
      ok "hpl, hpl-mxp: NGC image from $(_rhel_archive hpc-benchmarks)"
    else
      info "hpl, hpl-mxp: no images/hpc-benchmarks.oci.tar; the image is pulled from nvcr.io (needs network)"
    fi
  else
    warn "hpl, hpl-mxp: unavailable (NVIDIA ships HPL only as a container image; needs podman)"
  fi
  if command -v dcgmi >/dev/null; then
    ok "dcgm: $(dcgmi --version 2>/dev/null | sed -n 's/.*[Vv]ersion *: *//p' | head -n1)"
  else
    info "dcgm: not installed (NVIDIA datacenter-gpu-manager-4 packages); DCGM diagnostics unavailable"
  fi
  ((EUID == 0)) || warn "not root: the kernel log (Xid events) and DCGM may be unreadable; sudo -i is simplest"
}

cmd_preflight() {
  parse_flags "$@"
  reject_flags --node --gpus --duration --profile --via --cordon --approve-load
  load_env
  if [[ "${OPT_MODE:-}" == rhel ]]; then
    _pf_rhel
    echo
    if ((_pf_failed)); then
      bad "preflight found problems"
      return 1
    fi
    ok "preflight passed"
    return 0
  fi
  [[ -z "$OPT_MODE" ]] || die "--mode for preflight: only rhel (this standalone server)"
  _pf_local
  if [[ -n "${AWS_PROFILE:-}" && -n "${CLUSTER_NAME:-}" ]]; then
    require_aws_env
    _pf_aws
  else
    head1 "AWS lab"
    info "not configured in .env; skipped"
  fi
  _pf_cluster
  echo
  if ((_pf_failed)); then
    bad "preflight found problems"
    return 1
  fi
  ok "preflight passed"
}
