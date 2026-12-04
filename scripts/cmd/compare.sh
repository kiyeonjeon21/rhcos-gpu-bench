# shellcheck shell=bash
# ./bench compare RUN_DIR RUN_DIR... [--set BASELINE=job|podman|host|rhel] [--set FORMAT=md|json]
# Read-only. Groups equivalent runs (benchmark, profile, GPU count) and reports deltas.

cmd_compare() {
  parse_flags "$@"
  reject_flags --node --mode --gpus --duration --profile --via --cordon --approve-load --kubeconfig
  ((${#POSITIONAL[@]})) || POSITIONAL=("$BENCH_ROOT/results")
  local base=job fmt=md s
  for s in "${OPT_EXTRA[@]}"; do
    case "$s" in
      BASELINE=*) base="${s#BASELINE=}" ;;
      FORMAT=*) fmt="${s#FORMAT=}" ;;
      *) die "unknown --set for compare: $s" ;;
    esac
  done
  py compare "${POSITIONAL[@]}" --baseline-mode "$base" --format "$fmt"
}
