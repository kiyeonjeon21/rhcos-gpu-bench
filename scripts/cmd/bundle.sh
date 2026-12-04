# shellcheck shell=bash
# ./bench bundle create [--out DIR] [--set GPU_CHANNEL=v26.7] [--set GPU_DRIVER_VERSION=...]
#                       [--set INCLUDE_VDBENCH=1] [--set MIRROR_OPERATORS=1]
# ./bench bundle verify BUNDLE_DIR|BUNDLE.tar
# ./bench bundle push [BUNDLE_DIR] --set REGISTRY=<host[:port]/namespace> [--set TLS_VERIFY=false]
#
# create runs on a connected machine. verify and push run on the disconnected bastion, from the
# extracted bundle, with bash, python3, oc and skopeo only.
#
# Layout:
#   rhcos-gpu-bench/            this toolkit (source, profiles, manifests, docs)
#   images/<name>.oci.tar       benchmark images as OCI archives (digests preserved)
#   images/images.jsonl         name, source reference, digest, archive file
#   operators/imageset-config.yaml   oc-mirror v2 config for NFD + GPU Operator (+ driver image)
#   operators/mirror/           oc-mirror output, when MIRROR_OPERATORS=1 and oc-mirror is available
#   tools/openshift-client-linux-amd64-rhel9-<ver>.tar.gz   checksum-verified oc for the bastion
#   LICENSES/                   license texts and a notice for every bundled component
#   MANIFEST.json, SHA256SUMS

_bundle_source_tree() {
  local dest="$1"
  mkdir -p "$dest"
  if git -C "$BENCH_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
    # Tracked plus untracked-but-not-ignored files: never results, secrets, clusters or caches.
    (cd "$BENCH_ROOT" && git ls-files -co --exclude-standard -z | tar --null -T - -cf -) | tar -xf - -C "$dest"
    git -C "$BENCH_ROOT" describe --always --dirty >"$dest/VERSION.git" 2>/dev/null || true
  else
    (cd "$BENCH_ROOT" && tar --exclude=./results --exclude=./reports --exclude=./clusters --exclude=./secrets \
      --exclude=./.cache --exclude=./bin --exclude=./dist --exclude=./.env --exclude=./images.env -cf - .) | tar -xf - -C "$dest"
  fi
  # The toolkit version a bastion reports is the one the bundle was built from.
  py_toolkit_version >"$dest/VERSION"
}

_bundle_add_image() {
  local name="$1" src="$2" dir="$3" lines="$4" archive digest
  archive="images/$name.oci.tar"
  info "image $name <- $src"
  # Always the linux/amd64 image: from a multi-arch source (the NGC image also ships arm64), skopeo
  # would otherwise pick the platform of the machine building the bundle.
  skopeo copy --quiet --override-os linux --override-arch amd64 "$src" "oci-archive:$dir/$archive:$name" \
    || die "could not save $src"
  digest="$(skopeo inspect --format '{{.Digest}}' "oci-archive:$dir/$archive:$name")"
  python3 -c 'import json,sys; print(json.dumps({"name":sys.argv[1],"source":sys.argv[2],"digest":sys.argv[3],"archive":sys.argv[4]}))' \
    "$name" "$src" "$digest" "$archive" >>"$lines"
  ok "$name $digest"
}

_bundle_create() {
  require_cmds skopeo tar curl
  local gpu_channel='' driver='' include_vdbench=0 mirror_ops=0 s
  for s in "${OPT_EXTRA[@]}"; do
    case "$s" in
      GPU_CHANNEL=*) gpu_channel="${s#*=}" ;;
      GPU_DRIVER_VERSION=*) driver="${s#*=}" ;;
      INCLUDE_VDBENCH=1) include_vdbench=1 ;;
      MIRROR_OPERATORS=1) mirror_ops=1 ;;
      *) die "unknown --set for bundle create: $s" ;;
    esac
  done
  local version stamp root
  version="$(python3 -c 'import benchlib; print(benchlib.__version__)')"
  stamp="$(timestamp)"
  root="${OPT_OUT:-$BENCH_ROOT/dist}/rhcos-gpu-bench-$version-$stamp"
  if ((DRY_RUN)); then
    info "[dry-run] would create $root"
    return 0
  fi
  mkdir -p "$root"/{images,operators,tools,LICENSES}
  head1 "Bundle $root"

  _bundle_source_tree "$root/rhcos-gpu-bench"
  ok "toolkit source"

  local lines="$root/images/images.jsonl" engine n ref excluded=()
  : >"$lines"
  engine="$(_engine)"
  for n in gpu-burn nccl vdbench; do
    ref="$(_local_ref "$n")"
    if [[ "$n" == vdbench ]] && ((! include_vdbench)); then
      excluded+=("vdbench image: Oracle Vdbench redistribution terms not confirmed; build it at the site from the user's own archive (INCLUDE_VDBENCH=1 to include)")
      continue
    fi
    "$engine" image inspect "$ref" >/dev/null 2>&1 || die "$ref is not built (./bench images build $n)"
    local src="docker-daemon:$ref"
    [[ "$engine" == podman ]] && src="containers-storage:$ref"
    _bundle_add_image "$n" "$src" "$root" "$lines"
  done
  local hpc
  hpc="$(python3 -c 'import os; from benchlib.benchmarks import load_images; print(load_images(os.environ["BENCH_ROOT"]).get("IMAGE_HPC_BENCHMARKS", ""))')"
  [[ "$hpc" == *@sha256:* ]] || die "IMAGE_HPC_BENCHMARKS must be digest-pinned for a bundle: $hpc"
  _bundle_add_image hpc-benchmarks "docker://${hpc}" "$root" "$lines"
  excluded+=("DCGM image: comes with the GPU Operator mirror (operators/), as the ClusterPolicy references it")

  local minor="${OCP_VERSION%.*}"
  local imgargs=(--ocp-minor "$minor")
  [[ -z "$gpu_channel" ]] || imgargs+=(--channel "$gpu_channel")
  if [[ -n "$driver" ]]; then
    imgargs+=(--driver-version "$driver")
  else
    warn "GPU_DRIVER_VERSION not set: the driver image (nvcr.io/nvidia/driver:<version>-rhcos$minor) is not in the image set"
    info "set it to the driver version of the chosen GPU Operator release, or add it to operators/imageset-config.yaml"
  fi
  py bundle-imageset "${imgargs[@]}" >"$root/operators/imageset-config.yaml"
  ok "operators/imageset-config.yaml"
  if ((mirror_ops)); then
    command -v oc-mirror >/dev/null || die "MIRROR_OPERATORS=1 needs oc-mirror (Linux only; ./bench tools fetch oc-mirror)"
    oc-mirror --v2 -c "$root/operators/imageset-config.yaml" "file://$root/operators/mirror" \
      || die "oc-mirror failed"
    ok "operator catalogs mirrored to operators/mirror"
  else
    excluded+=("operator catalogs: run oc-mirror with operators/imageset-config.yaml (MIRROR_OPERATORS=1 on Linux)")
  fi

  local sums
  sums="$(mktemp)"
  curl -fsSL --retry 3 -o "$sums" "${OPENSHIFT_MIRROR_BASE:-https://mirror.openshift.com/pub/openshift-v4/clients/ocp}/$OCP_VERSION/sha256sum.txt"
  local octar="openshift-client-linux-amd64-rhel9-$OCP_VERSION.tar.gz" want got
  want="$(awk -v f="$octar" '$2 == f {print $1}' "$sums")"
  rm -f "$sums"
  [[ -n "$want" ]] || die "$octar not listed for $OCP_VERSION"
  curl -fsSL --retry 3 -o "$root/tools/$octar" "${OPENSHIFT_MIRROR_BASE:-https://mirror.openshift.com/pub/openshift-v4/clients/ocp}/$OCP_VERSION/$octar"
  got="$(python3 -c 'import sys; from benchlib.offline import sha256_file; print(sha256_file(sys.argv[1]))' "$root/tools/$octar")"
  [[ "$got" == "$want" ]] || die "checksum mismatch for $octar"
  ok "tools/$octar (sha256 verified against mirror.openshift.com)"

  _bundle_licenses "$root" "$engine" "$include_vdbench"

  local ex_args=() e
  for e in "${excluded[@]}"; do ex_args+=(--excluded "$e"); done
  py bundle-manifest "$root" --images "$lines" --version "$(py_toolkit_version)" --created-at "$(iso_now)" \
    --ocp-version "$OCP_VERSION" "${ex_args[@]}"
  py bundle-sums "$root" | sed 's/^/  /'
  local tarball="$root.tar"
  tar -C "$(dirname "$root")" -cf "$tarball" "$(basename "$root")"
  python3 -c 'import sys,os; from benchlib.offline import sha256_file; print(sha256_file(sys.argv[1]) + "  " + os.path.basename(sys.argv[1]))' "$tarball" >"$tarball.sha256"
  ok "bundle: $tarball ($(du -h "$tarball" | cut -f1))"
  info "sha256: $(cut -d' ' -f1 "$tarball.sha256")"
  for e in "${excluded[@]}"; do info "not included: $e"; done
}

_bundle_licenses() {
  local root="$1" engine="$2" include_vdbench="$3" n ref cid
  local L="$root/LICENSES"
  cp "$BENCH_ROOT/LICENSE" "$L/rhcos-gpu-bench.LICENSE" 2>/dev/null || true
  for n in gpu-burn nccl vdbench; do
    [[ "$n" == vdbench ]] && ((! include_vdbench)) && continue
    ref="$(_local_ref "$n")"
    cid="$("$engine" create --platform linux/amd64 "$ref" true)"
    mkdir -p "$L/$n"
    "$engine" cp "$cid:/opt/rhcos-gpu-bench/payload/licenses/." "$L/$n/" >/dev/null 2>&1 || true
    "$engine" cp "$cid:/opt/rhcos-gpu-bench/payload/VERSION.json" "$L/$n/VERSION.json" >/dev/null 2>&1 || true
    "$engine" rm "$cid" >/dev/null
  done
  cat >"$L/NOTICE.md" <<'EOF'
# Third-party components in this bundle

| Component | Where | License |
| --- | --- | --- |
| rhcos-gpu-bench | rhcos-gpu-bench/ | MIT (rhcos-gpu-bench.LICENSE) |
| gpu-burn | images/gpu-burn.oci.tar | BSD-2-Clause (gpu-burn/) |
| CUDA runtime libraries (cuBLAS, cudart) | images/gpu-burn.oci.tar, images/nccl.oci.tar | NVIDIA CUDA EULA, redistributable runtime components (*/CUDA-EULA.txt) |
| NCCL 2.32 | images/nccl.oci.tar | Apache-2.0, some parts BSD-3-Clause (nccl/nccl.LICENSE) |
| nccl-tests | images/nccl.oci.tar | BSD-3-Clause (nccl/nccl-tests.LICENSE) |
| Open MPI | images/nccl.oci.tar | BSD-3-Clause-style Open MPI license (nccl/) |
| UBI 9 base layers | all built images | Red Hat UBI EULA (freely redistributable) |
| NVIDIA HPC Benchmarks | images/hpc-benchmarks.oci.tar | NVIDIA license shown on the NGC catalog page; unmodified NGC image |
| OpenShift client | tools/ | Apache-2.0 |
| Oracle Vdbench | only if included at the user's request | Oracle terms; supplied by the user |

The license texts copied from each image's payload are in the per-image directories.
EOF
  ok "LICENSES/"
}

_bundle_root_arg() {
  local p="${1:-}"
  if [[ -z "$p" && -f "$BENCH_ROOT/../MANIFEST.json" ]]; then
    p="$(cd "$BENCH_ROOT/.." && pwd -P)"
  fi
  [[ -n "$p" ]] || die "give the bundle directory (or run from the toolkit inside an extracted bundle)"
  if [[ -f "$p" && "$p" == *.tar ]]; then
    if [[ -f "$p.sha256" ]]; then
      local want got
      want="$(cut -d' ' -f1 "$p.sha256")"
      got="$(python3 -c 'import sys; from benchlib.offline import sha256_file; print(sha256_file(sys.argv[1]))' "$p")"
      [[ "$want" == "$got" ]] || die "$p does not match $p.sha256"
      ok "archive checksum matches $p.sha256" >&2
    fi
    local dest
    dest="$(dirname "$p")"
    tar -xf "$p" -C "$dest"
    p="$dest/$(basename "$p" .tar)"
  fi
  [[ -f "$p/MANIFEST.json" ]] || die "$p is not a bundle (no MANIFEST.json)"
  printf '%s' "$p"
}

_bundle_verify() {
  local root
  root="$(_bundle_root_arg "${1:-}")"
  head1 "Verify $root"
  if py bundle-sums "$root" --verify | sed 's/^/  /'; then
    ok "bundle intact"
  else
    die "bundle verification failed"
  fi
  python3 - "$root/MANIFEST.json" <<'PY'
import json, sys
m = json.load(open(sys.argv[1]))
print(f"  toolkit {m['toolkit_version']}, OpenShift {m['ocp_version']}, created {m['created_at']}")
for i in m["images"]:
    print(f"  image {i['name']:16} {i['digest']}")
for e in m.get("excluded", []):
    print(f"  not included: {e}")
PY
}

_bundle_push() {
  require_cmds skopeo
  local root s
  root="$(_bundle_root_arg "${1:-}")"
  for s in "${OPT_EXTRA[@]}"; do
    case "$s" in
      REGISTRY=*) REGISTRY="${s#REGISTRY=}" ;;
      TLS_VERIFY=*) TLS_VERIFY="${s#TLS_VERIFY=}" ;;
      *) die "unknown --set for bundle push: $s" ;;
    esac
  done
  [[ -n "${REGISTRY:-}" ]] || die "--set REGISTRY=<mirror registry host[:port]/namespace> is required"
  REGISTRY_PULL_PREFIX=''
  [[ "$REGISTRY" != internal ]] || _internal_registry
  _registry_creds_args "$REGISTRY"
  py bundle-sums "$root" --verify >/dev/null || die "bundle checksums do not match; run ./bench bundle verify"
  head1 "Push bundle images to $REGISTRY"
  local name digest archive dest pushed var
  while IFS=$'\t' read -r name digest archive; do
    dest="$REGISTRY/$name:$(python3 -c 'import benchlib; print(benchlib.__version__)')"
    [[ "$name" == hpc-benchmarks ]] && dest="$REGISTRY/$name:mirrored"
    if ((DRY_RUN)); then
      info "[dry-run] $archive -> $dest"
      continue
    fi
    local df
    df="$(mktemp)"
    skopeo copy --quiet --preserve-digests "${SKOPEO_DEST_ARGS[@]}" --digestfile "$df" "oci-archive:$root/$archive:$name" "docker://$dest" \
      || die "push of $name failed"
    pushed="$(cat "$df")"
    rm -f "$df"
    [[ "$pushed" == "$digest" ]] || die "$name: pushed digest $pushed differs from the bundle's $digest"
    var="$(_image_var "$name")"
    _write_images_env "$var" "${REGISTRY_PULL_PREFIX:-$REGISTRY}/$name@$digest"
    ok "$name -> ${REGISTRY_PULL_PREFIX:-$REGISTRY}/$name@$digest"
  done < <(python3 -c '
import json, sys
for l in open(sys.argv[1]):
    if l.strip():
        i = json.loads(l); print(i["name"], i["digest"], i["archive"], sep="\t")' "$root/images/images.jsonl")
  [[ -z "${REGISTRY_AUTHFILE:-}" ]] || rm -f "$REGISTRY_AUTHFILE"
  ((DRY_RUN)) || info "image references recorded in $BENCH_ROOT/images.env"
  info "operators: mirror operators/ with oc-mirror (disk-to-mirror), then apply the generated IDMS/ITMS and CatalogSources"
}

cmd_bundle() {
  parse_flags "$@"
  reject_flags --node --mode --gpus --duration --profile --via --cordon --approve-load
  load_env
  # shellcheck source=scripts/cmd/images.sh
  source "$BENCH_ROOT/scripts/cmd/images.sh"
  local sub="${POSITIONAL[0]:-}"
  case "$sub" in
    create) _bundle_create ;;
    verify) _bundle_verify "${POSITIONAL[1]:-}" ;;
    push) _bundle_push "${POSITIONAL[1]:-}" ;;
    *) die "usage: ./bench bundle create|verify|push" ;;
  esac
}
