#!/bin/sh
# rhcos-gpu-bench run wrapper. POSIX sh: runs in UBI images, the NGC image and on RHCOS hosts.
#
# Inputs (environment):
#   BENCH_CMD                 command line to run (executed with sh -c)
#   BENCH_RESULTS             result directory (default /results)
#   BENCH_TIMEOUT             seconds before the benchmark is terminated (default 3600)
#   BENCH_TELEMETRY_INTERVAL  nvidia-smi sampling interval in seconds (default 1; 0 disables)
#   BENCH_NVIDIA_SMI          nvidia-smi to use (default: nvidia-smi from PATH)
#   BENCH_WAIT_COLLECT        seconds to wait for the collector after finishing (default 0).
#                             The Kubernetes mode uses this so files can be copied out of a
#                             pod that would otherwise exit and take its emptyDir with it.
#   BENCH_WORKDIR             directory to run the command in (default: BENCH_RESULTS)
#
# Outputs in BENCH_RESULTS: stdout.log, stderr.log, exit_code, started_at, finished_at,
# telemetry.csv, nvidia-smi-{before,after}.xml, topology.txt, wrapper.log
set -u
R="${BENCH_RESULTS:-/results}"
mkdir -p "$R"
SMI="${BENCH_NVIDIA_SMI:-nvidia-smi}"
INTERVAL="${BENCH_TELEMETRY_INTERVAL:-1}"
LOG="$R/wrapper.log"
note() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" | tee -a "$LOG" >&2; }

[ -n "${BENCH_CMD:-}" ] || {
  note "BENCH_CMD is empty"
  exit 2
}
printf '%s\n' "$BENCH_CMD" >"$R/command.txt"
{
  uname -a
  id
  cat /etc/os-release 2>/dev/null
} >"$R/environment.txt" 2>&1
env | grep -E '^(NCCL_|UCX_|OMPI_|HPL_|CUDA_|NVIDIA_|OPAL_|LD_LIBRARY_PATH=|PATH=)' | sort >"$R/environment-vars.txt"

HAVE_SMI=0
if "$SMI" -L >"$R/gpus.txt" 2>&1; then
  HAVE_SMI=1
  "$SMI" -q -x >"$R/nvidia-smi-before.xml" 2>>"$LOG"
  "$SMI" topo -m >"$R/topology.txt" 2>&1
  "$SMI" nvlink -s >"$R/nvlink.txt" 2>&1 || true
else
  note "nvidia-smi not usable ($SMI); no GPU telemetry"
fi

TPID=""
if [ "$HAVE_SMI" = 1 ] && [ "$INTERVAL" != 0 ]; then
  # Field names differ between driver branches (clocks_throttle_reasons -> clocks_event_reasons).
  # Keep only fields this driver accepts instead of failing the whole query.
  fields=""
  for f in timestamp index uuid pstate utilization.gpu utilization.memory memory.used memory.total \
    temperature.gpu temperature.memory power.draw power.limit clocks.sm clocks.mem clocks.max.sm \
    clocks_event_reasons.active clocks_throttle_reasons.active \
    clocks_event_reasons.sw_power_cap clocks_event_reasons.hw_slowdown \
    clocks_event_reasons.hw_thermal_slowdown clocks_event_reasons.sw_thermal_slowdown \
    ecc.errors.corrected.volatile.total ecc.errors.uncorrected.volatile.total \
    pcie.link.gen.current pcie.link.width.current; do
    # The old throttle name is an alias of the new event name on current drivers: query one.
    case "$f,$fields," in clocks_throttle_reasons.active,*clocks_event_reasons.active,*) continue ;; esac
    if "$SMI" --query-gpu="$f" --format=csv,noheader >/dev/null 2>&1; then
      fields="${fields:+$fields,}$f"
    fi
  done
  printf '%s\n' "$fields" >"$R/telemetry.fields"
  "$SMI" --query-gpu="$fields" --format=csv,nounits -l "$INTERVAL" >"$R/telemetry.csv" 2>>"$LOG" &
  TPID=$!
fi

TIMEOUT="${BENCH_TIMEOUT:-3600}"
cd "${BENCH_WORKDIR:-$R}" || exit 2
date -u +%Y-%m-%dT%H:%M:%SZ >"$R/started_at"
note "start (timeout ${TIMEOUT}s): $BENCH_CMD"
if command -v timeout >/dev/null 2>&1; then
  set -- timeout --signal=TERM --kill-after=60 "$TIMEOUT" sh -c "$BENCH_CMD"
else
  set -- sh -c "$BENCH_CMD"
fi
# stdout goes to the file and to the container log at the same time; the exit status is kept
# through a file because POSIX sh has no pipefail.
{
  "$@" 2>"$R/stderr.log"
  echo $? >"$R/exit_code"
} | tee "$R/stdout.log"
RC="$(cat "$R/exit_code" 2>/dev/null || echo 255)"
date -u +%Y-%m-%dT%H:%M:%SZ >"$R/finished_at"
[ "$RC" = 124 ] && note "benchmark hit the ${TIMEOUT}s timeout"
note "finished with exit code $RC"

[ -n "$TPID" ] && kill "$TPID" 2>/dev/null
[ "$HAVE_SMI" = 1 ] && "$SMI" -q -x >"$R/nvidia-smi-after.xml" 2>>"$LOG"
touch "$R/.done"

WAIT="${BENCH_WAIT_COLLECT:-0}"
if [ "$WAIT" -gt 0 ]; then
  note "waiting up to ${WAIT}s for result collection"
  i=0
  while [ "$i" -lt "$WAIT" ] && [ ! -f "$R/.collected" ]; do
    sleep 2
    i=$((i + 2))
  done
fi
exit "$RC"
