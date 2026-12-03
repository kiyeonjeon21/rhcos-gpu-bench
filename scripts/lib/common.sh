# shellcheck shell=bash
# Shared helpers for every bench command.
# This file is sourced, never executed. It does not set shell options; the caller does.

# BENCH_ROOT is set by ./bench before sourcing. Fall back to this file's location so
# tests and ad-hoc sourcing work too.
if [[ -z "${BENCH_ROOT:-}" ]]; then
  BENCH_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
fi
export BENCH_ROOT

# Pinned client binaries from `bench tools fetch` win over whatever is on PATH.
# Mixing oc and openshift-install versions produces failures that are very hard to read.
# BENCH_BIN_DIR exists for tests, which put stub clients there.
export PATH="${BENCH_BIN_DIR:-$BENCH_ROOT/bin}:$PATH"

# Python helpers live in benchlib/. Only the standard library is used, so any
# python3 >= 3.9 on a RHEL 9 bastion works without pip.
export PYTHONPATH="$BENCH_ROOT${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONDONTWRITEBYTECODE=1

if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  C_RED=$'\033[31m' C_GRN=$'\033[32m' C_YEL=$'\033[33m'
  C_BLU=$'\033[34m' C_DIM=$'\033[2m' C_RST=$'\033[0m'
else
  C_RED='' C_GRN='' C_YEL='' C_BLU='' C_DIM='' C_RST=''
fi

ok() { printf '  %sOK%s    %s\n' "$C_GRN" "$C_RST" "$*"; }
warn() { printf '  %sWARN%s  %s\n' "$C_YEL" "$C_RST" "$*"; }
bad() { printf '  %sFAIL%s  %s\n' "$C_RED" "$C_RST" "$*"; }
info() { printf '  %s%s%s\n' "$C_DIM" "$*" "$C_RST"; }
head1() { printf '\n%s== %s%s\n' "$C_BLU" "$*" "$C_RST"; }
die() {
  printf '\n%serror:%s %s\n' "$C_RED" "$C_RST" "$*" >&2
  exit 1
}
# Progress messages for functions whose stdout is a return value.
log() { printf '  %s%s%s\n' "$C_DIM" "$*" "$C_RST" >&2; }

py() { python3 -m benchlib "$@"; }

require_cmds() {
  local missing=() c
  for c in "$@"; do
    command -v "$c" >/dev/null 2>&1 || missing+=("$c")
  done
  ((${#missing[@]} == 0)) || die "missing required command(s): ${missing[*]}
  Run './bench preflight' to see what is needed and where to get it."
}

# Bash 4.4+ is needed for mapfile, case conversion and empty arrays under `set -u`.
# RHEL 9 ships 5.1; macOS ships 3.2.
# Long commands (cluster install, benchmark runs) are driven from this machine. A laptop that
# idle-sleeps freezes them mid-run: on the first lab run a sleeping Mac stalled oc calls for 15 to
# 86 minutes while the GPU node's deadline ran out. On macOS, hold an idle-sleep assertion until
# this process exits. Closing the lid still sleeps the machine; use a bastion for unattended runs.
keep_awake() {
  [[ -z "${_BENCH_AWAKE:-}" ]] || return 0
  _BENCH_AWAKE=1
  [[ "$(uname -s)" == Darwin ]] && command -v caffeinate >/dev/null 2>&1 || return 0
  caffeinate -i -w "$$" >/dev/null 2>&1 &
  disown 2>/dev/null || true
}

require_bash4() {
  ((BASH_VERSINFO[0] > 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 4))) || die "bash >= 4.4 is required (this is $BASH_VERSION).
  On macOS: brew install bash, then run ./bench again (it uses '/usr/bin/env bash')."
}

# ---------------------------------------------------------------------------
# Flags shared by all commands
# ---------------------------------------------------------------------------
# Every command accepts the same flag vocabulary so a bastion operator learns it once.
# Commands read the variables they care about and reject the rest via reject_flags.
DRY_RUN=0
ASSUME_YES=0
APPROVE_LOAD=0
OPT_CORDON=0
OPT_CONFIRM=''
OPT_NODE=''
OPT_MODE=''
OPT_GPUS=''
OPT_DURATION=''
OPT_PROFILE=''
OPT_OUT=''
OPT_KUBECONFIG=''
OPT_VIA=''
OPT_EXTRA=()
POSITIONAL=()
declare -A FLAGS_SEEN=()

parse_flags() {
  POSITIONAL=()
  while (($#)); do
    [[ "$1" == --* && "$1" != *=* ]] && FLAGS_SEEN["$1"]=1
    case "$1" in
      --dry-run) DRY_RUN=1 ;;
      --yes | -y) ASSUME_YES=1 ;;
      --approve-load) APPROVE_LOAD=1 ;;
      --cordon) OPT_CORDON=1 ;;
      --confirm)
        OPT_CONFIRM="${2:?--confirm needs a value}"
        shift
        ;;
      --node)
        OPT_NODE="${2:?--node needs a value}"
        shift
        ;;
      --mode)
        OPT_MODE="${2:?--mode needs a value}"
        shift
        ;;
      --gpus)
        OPT_GPUS="${2:?--gpus needs a value}"
        shift
        ;;
      --duration)
        OPT_DURATION="${2:?--duration needs a value}"
        shift
        ;;
      --profile)
        OPT_PROFILE="${2:?--profile needs a value}"
        shift
        ;;
      --out)
        OPT_OUT="${2:?--out needs a value}"
        shift
        ;;
      --kubeconfig)
        OPT_KUBECONFIG="${2:?--kubeconfig needs a value}"
        shift
        ;;
      --via)
        OPT_VIA="${2:?--via needs a value}"
        shift
        ;;
      --set)
        OPT_EXTRA+=("${2:?--set needs KEY=VALUE}")
        shift
        ;;
      --*=*)
        set -- "${1%%=*}" "${1#*=}" "${@:2}"
        continue
        ;;
      --)
        shift
        POSITIONAL+=("$@")
        break
        ;;
      -*) die "unknown flag: $1 (see ./bench help)" ;;
      *) POSITIONAL+=("$1") ;;
    esac
    shift
  done
}

# Fail loudly when a flag is given to a command that would silently ignore it.
# A silently ignored --node on a stress test is exactly the kind of surprise this tool must not have.
reject_flags() {
  local f
  for f in "$@"; do
    [[ -z "${FLAGS_SEEN[$f]:-}" ]] || die "$f is not valid for this command"
  done
}

# ---------------------------------------------------------------------------
# Confirmation
# ---------------------------------------------------------------------------
# confirm "question"           y/N; --yes answers yes.
# confirm_typed "word" "why"   the user must type the exact word (or pass --confirm word);
#                              --yes does NOT skip it.
#                              Used for billable or destructive actions, where a stray
#                              --yes in shell history must not be enough.
confirm() {
  ((ASSUME_YES)) && return 0
  [[ -t 0 ]] || die "confirmation needed but stdin is not a terminal; pass --yes"
  local ans
  printf '%s [y/N] ' "$1"
  read -r ans
  [[ "$ans" == y || "$ans" == Y ]]
}

# --confirm WORD answers the typed prompt non-interactively (for runbooks on a bastion).
# It has to carry the exact word, which for billable actions is a hash of the reviewed plan,
# so it cannot be reused by accident for a different plan.
confirm_typed() {
  local word="$1" why="$2" ans
  printf '%s\n' "$why"
  if [[ -n "$OPT_CONFIRM" ]]; then
    [[ "$OPT_CONFIRM" == "$word" ]] && return 0
    printf '  --confirm %s does not match the required word %s\n' "$OPT_CONFIRM" "$word" >&2
    return 1
  fi
  [[ -t 0 ]] || die "interactive confirmation is required and stdin is not a terminal; pass --confirm $word"
  printf 'Type %s%s%s to continue: ' "$C_YEL" "$word" "$C_RST"
  read -r ans
  [[ "$ans" == "$word" ]]
}

# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------
# .env is optional: it only matters for the AWS lab lifecycle.
# Existing clusters are reached with --kubeconfig or KUBECONFIG and nothing else.
ENV_LOADED=0
load_env() {
  ((ENV_LOADED)) && return 0
  local envfile="${BENCH_ENV_FILE:-$BENCH_ROOT/.env}"
  if [[ -f "$envfile" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "$envfile"
    set +a
  fi
  : "${BENCH_NAMESPACE:=rhcos-gpu-bench}"
  : "${OCP_VERSION:=4.20.46}"
  : "${CLUSTER_PROFILE:=minimal}"
  : "${GPU_INSTANCE_TYPE:=g6.xlarge}"
  : "${GPU_VOLUME_SIZE:=150}"
  : "${GPU_MAX_HOURS:=4}"
  : "${SSH_KEY_PATH:=$HOME/.ssh/id_rhcos_gpu_bench}"
  : "${PULL_SECRET_PATH:=secrets/pull-secret.json}"
  SSH_KEY_PATH="${SSH_KEY_PATH/#\~/$HOME}"
  [[ "$PULL_SECRET_PATH" == /* ]] || PULL_SECRET_PATH="$BENCH_ROOT/$PULL_SECRET_PATH"
  if [[ -n "${REGION:-}" && -z "${AZ:-}" ]]; then AZ="${REGION}a"; fi
  if [[ -n "${CLUSTER_NAME:-}" ]]; then
    CLUSTER_DIR="$BENCH_ROOT/clusters/$CLUSTER_NAME"
  else
    CLUSTER_DIR=''
  fi
  export BENCH_NAMESPACE OCP_VERSION CLUSTER_PROFILE GPU_INSTANCE_TYPE GPU_VOLUME_SIZE
  export GPU_MAX_HOURS SSH_KEY_PATH PULL_SECRET_PATH CLUSTER_DIR AZ
  # Never let the AWS CLI open a pager inside a script.
  export AWS_PAGER=''
  ENV_LOADED=1
}

# The AWS lab needs these; existing-cluster commands do not.
require_aws_env() {
  load_env
  local v missing=()
  for v in AWS_PROFILE REGION BASE_DOMAIN CLUSTER_NAME OWNER; do
    [[ -n "${!v:-}" ]] || missing+=("$v")
  done
  ((${#missing[@]} == 0)) || die ".env is missing: ${missing[*]}
  cp .env.example .env and fill it in. The AWS lab never falls back to a default AWS profile."
  export AWS_PROFILE REGION BASE_DOMAIN CLUSTER_NAME OWNER
}

timestamp() { date -u +%Y%m%dT%H%M%SZ; }
iso_now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

# Human-readable command line for run records and dry-run output.
quote_cmd() {
  local out='' a
  for a in "$@"; do
    printf -v a '%q' "$a"
    out+="$a "
  done
  printf '%s' "${out% }"
}

# Run a command, or only print it under --dry-run.
run_or_print() {
  if ((DRY_RUN)); then
    printf '  %s[dry-run]%s %s\n' "$C_YEL" "$C_RST" "$(quote_cmd "$@")"
    return 0
  fi
  "$@"
}

py_toolkit_version() {
  python3 -c 'import os, benchlib.runrecord as r; print(r.toolkit_version(os.environ["BENCH_ROOT"]))'
}
