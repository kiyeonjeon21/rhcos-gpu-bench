# shellcheck shell=bash
# bench tools fetch [oc] [openshift-install] [oc-mirror]
# Downloads the OpenShift clients for OCP_VERSION into ./bin and verifies their SHA-256.

MIRROR_BASE="${OPENSHIFT_MIRROR_BASE:-https://mirror.openshift.com/pub/openshift-v4/clients/ocp}"

_platform_suffix() {
  local os arch
  os="$(uname -s)"
  arch="$(uname -m)"
  case "$os/$arch" in
    Darwin/arm64) echo mac-arm64 ;;
    Darwin/x86_64) echo mac ;;
    Linux/x86_64) echo linux ;;
    Linux/aarch64) echo linux-arm64 ;;
    *) die "unsupported platform: $os/$arch" ;;
  esac
}

_fetch_one() {
  local name="$1" archive="$2" sums="$3" tmp="$4"
  local want got
  want="$(awk -v f="$archive" '$2 == f { print $1 }' "$sums")"
  [[ -n "$want" ]] || die "$archive is not listed in sha256sum.txt for $OCP_VERSION"
  info "downloading $archive"
  curl -fsSL --retry 3 -o "$tmp/$archive" "$MIRROR_BASE/$OCP_VERSION/$archive"
  got="$(shasum -a 256 "$tmp/$archive" 2>/dev/null || sha256sum "$tmp/$archive")"
  got="${got%% *}"
  [[ "$got" == "$want" ]] || die "checksum mismatch for $archive: got $got, want $want"
  ok "$archive sha256 verified"
  tar -xzf "$tmp/$archive" -C "$tmp"
  case "$name" in
    oc) install -m 0755 "$tmp/oc" "$BENCH_ROOT/bin/oc" ;;
    openshift-install) install -m 0755 "$tmp/openshift-install" "$BENCH_ROOT/bin/openshift-install" ;;
    oc-mirror) install -m 0755 "$tmp/oc-mirror" "$BENCH_ROOT/bin/oc-mirror" ;;
  esac
  # macOS quarantines downloaded binaries; the attribute only exists there.
  if [[ "$(uname -s)" == Darwin ]]; then xattr -d com.apple.quarantine "$BENCH_ROOT/bin/$name" 2>/dev/null || true; fi
}

cmd_tools() {
  parse_flags "$@"
  load_env
  local sub="${POSITIONAL[0]:-}"
  [[ "$sub" == fetch ]] || die "usage: ./bench tools fetch [oc] [openshift-install] [oc-mirror]"
  local wanted=("${POSITIONAL[@]:1}")
  ((${#wanted[@]})) || wanted=(oc openshift-install)
  require_cmds curl tar
  local plat tmp
  plat="$(_platform_suffix)"
  tmp="$(mktemp -d)"
  # shellcheck disable=SC2064
  trap "rm -rf '$tmp'" RETURN
  mkdir -p "$BENCH_ROOT/bin"
  head1 "OpenShift clients $OCP_VERSION ($plat)"
  curl -fsSL --retry 3 -o "$tmp/sha256sum.txt" "$MIRROR_BASE/$OCP_VERSION/sha256sum.txt" \
    || die "cannot download $MIRROR_BASE/$OCP_VERSION/sha256sum.txt (is OCP_VERSION=$OCP_VERSION right?)"
  local name
  for name in "${wanted[@]}"; do
    case "$name" in
      oc) _fetch_one oc "openshift-client-$plat-$OCP_VERSION.tar.gz" "$tmp/sha256sum.txt" "$tmp" ;;
      openshift-install) _fetch_one openshift-install "openshift-install-$plat-$OCP_VERSION.tar.gz" "$tmp/sha256sum.txt" "$tmp" ;;
      oc-mirror)
        [[ "$plat" == linux ]] || die "oc-mirror is only published for linux/amd64"
        _fetch_one oc-mirror "oc-mirror.tar.gz" "$tmp/sha256sum.txt" "$tmp"
        ;;
      *) die "unknown tool: $name" ;;
    esac
  done
  "$BENCH_ROOT/bin/oc" version --client 2>/dev/null | head -n1 | sed 's/^/  /' || true
  [[ -x "$BENCH_ROOT/bin/openshift-install" ]] && "$BENCH_ROOT/bin/openshift-install" version | head -n1 | sed 's/^/  /'
  return 0
}
