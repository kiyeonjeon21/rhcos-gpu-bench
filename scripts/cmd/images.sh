# shellcheck shell=bash
# ./bench images build [gpu-burn] [nccl] [vdbench]
# ./bench images push [name...] --set REGISTRY=<host[:port]/namespace>|internal [--set TLS_VERIFY=false]
# ./bench images list
#
# Images built here are for internal use: they go to a registry you control or into the offline
# bundle, never to a public registry. `push` records the pushed digests in ./images.env, which
# runs then use, so every result names the exact image it ran.

IMAGE_NAMES=(gpu-burn nccl vdbench)

_image_version() { python3 -c 'import benchlib; print(benchlib.__version__)'; }
_local_ref() { printf 'localhost/rhcos-gpu-bench/%s:%s' "$1" "$(_image_version)"; }
_image_var() {
  local n="${1//-/_}"
  printf 'IMAGE_%s' "${n^^}"
}

_engine() {
  if command -v podman >/dev/null; then
    echo podman
  elif command -v docker >/dev/null; then
    echo docker
  else
    die "no container engine (podman or docker) found"
  fi
}

_images_build() {
  local engine names=("$@") n
  engine="$(_engine)"
  ((${#names[@]})) || names=("${IMAGE_NAMES[@]}")
  for n in "${names[@]}"; do
    [[ -f "$BENCH_ROOT/containers/$n/Containerfile" ]] || die "no containers/$n/Containerfile"
    if [[ "$n" == vdbench && ! -f "$BENCH_ROOT/containers/vdbench/dist/vdbench.zip" ]]; then
      warn "vdbench skipped: place the Oracle Vdbench archive at containers/vdbench/dist/vdbench.zip (see the README there)"
      continue
    fi
    head1 "Build $n"
    local ref log
    ref="$(_local_ref "$n")"
    log="$BENCH_ROOT/.cache/build/$n.log"
    mkdir -p "$(dirname "$log")"
    local cmd=("$engine")
    [[ "$engine" == docker ]] && cmd+=(buildx build --load) || cmd+=(build)
    cmd+=(--platform linux/amd64 -t "$ref" -f "$BENCH_ROOT/containers/$n/Containerfile" "$BENCH_ROOT/containers/$n")
    if ((DRY_RUN)); then
      info "[dry-run] $(quote_cmd "${cmd[@]}")"
      continue
    fi
    info "log: $log"
    "${cmd[@]}" >"$log" 2>&1 || {
      tail -n 20 "$log" | sed 's/^/      /'
      die "build of $n failed"
    }
    local arch
    arch="$("$engine" image inspect "$ref" --format '{{.Architecture}}')"
    [[ "$arch" == amd64 ]] || die "$ref is $arch, expected amd64"
    ok "$ref ($arch)"
  done
}

_registry_creds_args() {
  # Fills SKOPEO_DEST_ARGS for the target registry.
  local reg="$1"
  SKOPEO_DEST_ARGS=()
  if [[ "${TLS_VERIFY:-true}" == false ]]; then
    warn "TLS verification disabled for $reg (TLS_VERIFY=false)"
    SKOPEO_DEST_ARGS+=(--dest-tls-verify=false)
  elif [[ -n "${REGISTRY_CA_DIR:-}" ]]; then
    SKOPEO_DEST_ARGS+=(--dest-cert-dir "$REGISTRY_CA_DIR")
  fi
  [[ -z "${REGISTRY_AUTHFILE:-}" ]] || SKOPEO_DEST_ARGS+=(--dest-authfile "$REGISTRY_AUTHFILE")
}

# REGISTRY=internal: the cluster's integrated registry through its default route.
# Exposing the route is a cluster change, so it is never done here; the error says how.
_internal_registry() {
  need_cluster
  ensure_onboarded
  local host
  host="$(oc get route default-route -n openshift-image-registry -o jsonpath='{.spec.host}' 2>/dev/null || true)"
  [[ -n "$host" ]] || die "the integrated registry has no external route. To expose it (a cluster change):
  oc patch configs.imageregistry.operator.openshift.io/cluster --type merge -p '{\"spec\":{\"defaultRoute\":true}}'"
  local dir="$BENCH_ROOT/.cache/registry-$CLUSTER_ID"
  mkdir -p "$dir/certs"
  chmod 700 "$dir"
  # The route is served with the ingress certificate; trust exactly that CA, nothing broader.
  oc get configmap default-ingress-cert -n openshift-config-managed -o jsonpath='{.data.ca-bundle\.crt}' >"$dir/certs/ca.crt"
  REGISTRY_CA_DIR="$dir/certs"
  REGISTRY_AUTHFILE="$dir/auth.json"
  local user token
  if token="$(oc whoami -t 2>/dev/null)" && [[ -n "$token" ]]; then
    user="$(oc whoami | tr -d ':')"
  else
    # Certificate kubeconfigs (such as the installer's system:admin) carry no token. Use a
    # one-hour token of the namespace's builder service account, which can push to this
    # namespace only.
    token="$(oc create token builder -n "$BENCH_NAMESPACE" --duration=1h)" && [[ -n "$token" ]] \
      || die "no registry token: the kubeconfig has none and 'oc create token builder -n $BENCH_NAMESPACE' failed"
    user=builder
  fi
  (umask 077 && printf '{"auths":{"%s":{"auth":"%s"}}}\n' "$host" \
    "$(printf '%s:%s' "$user" "$token" | base64 | tr -d '\n')" >"$REGISTRY_AUTHFILE")
  INTERNAL_PUSH_HOST="$host"
  REGISTRY="$host/$BENCH_NAMESPACE"
  # Pods pull through the service name, not the route.
  REGISTRY_PULL_PREFIX="image-registry.openshift-image-registry.svc:5000/$BENCH_NAMESPACE"
}

_write_images_env() {
  local var="$1" ref="$2" f="$BENCH_ROOT/images.env"
  touch "$f"
  python3 - "$f" "$var" "$ref" <<'PY'
import sys
path, var, ref = sys.argv[1:]
lines = [l for l in open(path).read().splitlines() if not l.startswith(var + "=")]
if not lines:
    lines = ["# Written by ./bench images push / ./bench bundle push. Site-specific; not committed."]
lines.append(f"{var}={ref}")
open(path, "w").write("\n".join(lines) + "\n")
PY
}

_images_push() {
  require_cmds skopeo
  local names=("$@") s
  for s in "${OPT_EXTRA[@]}"; do
    case "$s" in
      REGISTRY=*) REGISTRY="${s#REGISTRY=}" ;;
      TLS_VERIFY=*) TLS_VERIFY="${s#TLS_VERIFY=}" ;;
      *) die "unknown --set for images push: $s" ;;
    esac
  done
  [[ -n "${REGISTRY:-}" ]] || die "--set REGISTRY=<host[:port]/namespace> (or REGISTRY=internal) is required"
  REGISTRY_PULL_PREFIX=''
  if [[ "$REGISTRY" == internal ]]; then
    _internal_registry
  fi
  [[ "$REGISTRY" != *docker.io* && "$REGISTRY" != quay.io/* && "$REGISTRY" != ghcr.io/* ]] \
    || warn "$REGISTRY looks like a public registry host; make sure the repository is private"
  _registry_creds_args "$REGISTRY"
  ((${#names[@]})) || names=("${IMAGE_NAMES[@]}")
  local engine n ref dest digestfile digest pull
  engine="$(_engine)"
  for n in "${names[@]}"; do
    ref="$(_local_ref "$n")"
    if ! "$engine" image inspect "$ref" >/dev/null 2>&1; then
      warn "$ref not built; skipped"
      continue
    fi
    dest="$REGISTRY/$n:$(_image_version)"
    if ((DRY_RUN)); then
      info "[dry-run] would push $ref -> $dest"
      continue
    fi
    digestfile="$(mktemp)"
    local src="$engine-daemon:$ref"
    [[ "$engine" == podman ]] && src="containers-storage:$ref"
    skopeo copy --quiet "${SKOPEO_DEST_ARGS[@]}" --digestfile "$digestfile" "$src" "docker://$dest" \
      || die "push of $ref to $dest failed"
    digest="$(cat "$digestfile")"
    rm -f "$digestfile"
    pull="${REGISTRY_PULL_PREFIX:-$REGISTRY}/$n@$digest"
    _write_images_env "$(_image_var "$n")" "$pull"
    ok "$n -> $pull"
  done
  [[ -n "${REGISTRY_AUTHFILE:-}" ]] && rm -f "$REGISTRY_AUTHFILE"
  ((DRY_RUN)) || info "recorded in images.env"
}

_images_list() {
  python3 - "$BENCH_ROOT" <<'PY'
import os, sys
sys.path.insert(0, sys.argv[1])
from benchlib.benchmarks import load_images
for k, v in sorted(load_images(sys.argv[1]).items()):
    print(f"  {k:22} {v or '(from ClusterPolicy at run time)'}")
PY
}

cmd_images() {
  parse_flags "$@"
  reject_flags --node --mode --gpus --duration --profile --via --cordon --approve-load
  load_env
  local sub="${POSITIONAL[0]:-list}"
  local rest=("${POSITIONAL[@]:1}")
  case "$sub" in
    build) _images_build "${rest[@]}" ;;
    push) _images_push "${rest[@]}" ;;
    list) _images_list ;;
    *) die "usage: ./bench images build|push|list" ;;
  esac
}
