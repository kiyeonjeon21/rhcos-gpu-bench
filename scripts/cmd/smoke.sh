# shellcheck shell=bash
# ./bench smoke --node NODE [--mode job|podman|host]
# ./bench smoke --mode rhel                 on a standalone RHEL server itself (Mode R)
#
# Short functional checks on one node: a 30 s gpu-burn, a small single-node NCCL sweep, and DCGM
# level 1 (software/deployment checks). Each is a separate run with its own result directory.
# Nothing here is sustained load, so no --approve-load is needed; the GPU-idle gate still applies.

# bench_run lives with the run command; the dispatcher only sources the invoked command's file.
# shellcheck source=scripts/cmd/run.sh
source "$BENCH_ROOT/scripts/cmd/run.sh"

cmd_smoke() {
  parse_flags "$@"
  reject_flags --profile --duration --approve-load
  load_env
  local mode="${OPT_MODE:-job}" item bench profile rc target
  local -a items=(gpu-burn:gpu-burn-smoke nccl:nccl-smoke dcgm:dcgm-r1)
  if [[ "$mode" == rhel ]]; then
    rhel_target
    target="$RHEL_HOST"
    # A RHEL server runs DCGM from its own packages; without them the check is skipped, not failed.
    if ! command -v dcgmi >/dev/null; then
      warn "DCGM is not installed on this server (dcgmi): smoke runs gpu-burn and NCCL only"
      items=(gpu-burn:gpu-burn-smoke nccl:nccl-smoke)
    fi
  else
    [[ -n "$OPT_NODE" && "$OPT_NODE" != *,* ]] || die "smoke needs exactly one --node"
    target="$OPT_NODE"
  fi
  # The DCGM image is the operator's own; Mode A has no host binary for it.
  [[ "$mode" == host ]] && items=(gpu-burn:gpu-burn-smoke nccl:nccl-smoke)
  local results=()
  for item in "${items[@]}"; do
    bench="${item%%:*}"
    profile="${item#*:}"
    # Each run in a subshell: a failing check must not stop the others, and traps stay per run.
    if (
      OPT_PROFILE="$profile"
      bench_run "$bench"
    ); then rc=0; else rc=$?; fi
    results+=("$bench ($profile): $([[ $rc == 0 ]] && echo passed || echo "FAILED (exit $rc)")")
  done
  head1 "Smoke summary for $target (mode $mode)"
  local r failed=0
  for r in "${results[@]}"; do
    if [[ "$r" == *FAILED* ]]; then
      bad "$r"
      failed=1
    else
      ok "$r"
    fi
  done
  return "$failed"
}
