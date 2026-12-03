# shellcheck shell=bash
# ./bench report [RUN_DIR|RESULTS_DIR ...] [--out DIR] [--set TITLE=...]
# Read-only. Defaults to every run under ./results.

cmd_report() {
  parse_flags "$@"
  reject_flags --node --mode --gpus --duration --profile --via --cordon --approve-load --kubeconfig
  local paths=("${POSITIONAL[@]}") title='' s
  ((${#paths[@]})) || paths=("$BENCH_ROOT/results")
  for s in "${OPT_EXTRA[@]}"; do
    case "$s" in TITLE=*) title="${s#TITLE=}" ;; *) die "unknown --set for report: $s" ;; esac
  done
  local out="${OPT_OUT:-$BENCH_ROOT/reports/report-$(timestamp)}"
  local args=(--out "$out")
  [[ -z "$title" ]] || args+=(--title "$title")
  py report "${paths[@]}" "${args[@]}"
  ok "open $out/report.html"
}
