# shellcheck shell=bash
# ./bench export RUN_DIR|INVENTORY_DIR... [--out DIR]
# Sanitized archive for transfer out of a restricted site. See benchlib/sanitize.py for what is
# replaced. The mapping file stays local; the archive still needs human review before release.

cmd_export() {
  parse_flags "$@"
  reject_flags --node --mode --gpus --duration --profile --via --cordon --approve-load --kubeconfig
  ((${#POSITIONAL[@]})) || die "usage: ./bench export RUN_DIR... [--out DIR]"
  local out="${OPT_OUT:-$BENCH_ROOT/reports}"
  mkdir -p "$out"
  py export "${POSITIONAL[@]}" --out "$out" | sed 's/^/  /'
  warn "review the archive before releasing it; sanitizing is best effort"
}
