#!/usr/bin/env bash
# Every static check the project has, in the order CI runs them. Exits non-zero on the first
# failing group and prints which one. Tools: shellcheck, shfmt, bats, kubeconform,
# markdownlint-cli2, python3 (3.9+). Missing optional tools are reported, not skipped silently.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
cd "$ROOT"
export PYTHONDONTWRITEBYTECODE=1
failed=()
missing=()

step() {
  local name="$1"
  shift
  printf '\n== %s\n' "$name"
  if "$@"; then
    printf 'ok: %s\n' "$name"
  else
    printf 'FAILED: %s\n' "$name"
    failed+=("$name")
  fi
}

need() { command -v "$1" >/dev/null || {
  missing+=("$1")
  return 1
}; }

mapfile -t SHELL_FILES < <({
  echo bench
  git ls-files -co --exclude-standard -- 'scripts/*.sh' 'tests/bats/stub/*'
} | sort -u)

# shellcheck source=scripts/dev/tool-versions.env
source "$ROOT/scripts/dev/tool-versions.env"
version_warnings=()
if command -v shellcheck >/dev/null; then
  v="$(shellcheck --version | sed -n 's/^version: //p')"
  [[ "$v" == "$SHELLCHECK_VERSION" ]] || version_warnings+=("shellcheck $v (CI uses $SHELLCHECK_VERSION)")
fi
if command -v shfmt >/dev/null; then
  v="$(shfmt --version)"
  [[ "${v#v}" == "$SHFMT_VERSION" ]] || version_warnings+=("shfmt ${v#v} (CI uses $SHFMT_VERSION)")
fi

if need shellcheck; then step shellcheck shellcheck -x "${SHELL_FILES[@]}"; fi
if need shfmt; then step shfmt shfmt -d "${SHELL_FILES[@]}"; fi
step "python unittest" python3 -m unittest discover -s tests/python -t . -q
for py in /usr/bin/python3 python3.9; do
  if command -v "$py" >/dev/null && "$py" -c 'import sys; sys.exit(sys.version_info[:2] != (3, 9))' 2>/dev/null; then
    step "python 3.9 compatibility ($py)" "$py" -m unittest discover -s tests/python -t . -q
    break
  fi
done
step "python compiles" python3 -m compileall -q benchlib infra/aws/watchdog
if need bats; then step bats bats tests/bats; fi
step "example manifests up to date" scripts/dev/render-examples.sh --check
if need kubeconform; then
  step kubeconform kubeconform -strict -summary -ignore-missing-schemas manifests/examples/
fi
if need markdownlint-cli2; then step markdownlint markdownlint-cli2 '**/*.md' '#node_modules' '#results' '#reports' '#dist' '#clusters'; fi
step "no em dashes" bash -c '! git grep -n -I $'"'"'\xe2\x80\x94'"'"' -- . ":!*.tar" ":!tests/fixtures/captured-*"'
step "no secrets in tracked files" bash -c '! git grep -n -I -E "(AKIA[A-Z0-9]{16}|sha256~[A-Za-z0-9_-]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|\"auth\": *\"[A-Za-z0-9+/=]{20,})" -- . ":!scripts/dev/check.sh" ":!benchlib/sanitize.py" ":!tests/"'

echo
if ((${#missing[@]})); then echo "tools not installed (their checks did not run): ${missing[*]}"; fi
if ((${#version_warnings[@]})); then echo "WARN: tool versions differ from CI, results may differ: ${version_warnings[*]}"; fi
if ((${#failed[@]})); then
  echo "FAILED: ${failed[*]}"
  exit 1
fi
if ((${#missing[@]})); then
  echo "all checks that ran passed"
  exit 2
fi
echo "all checks passed"
