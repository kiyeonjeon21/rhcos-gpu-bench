#!/usr/bin/env bats
# CLI behaviour without a cluster: dispatch, flag handling, and the safety refusals.
# A stub oc (tests/bats/stub/oc) stands in for the cluster and fails on any write.

setup() {
  ROOT="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
  export BENCH_BIN_DIR="$ROOT/tests/bats/stub"
  export BENCH_ENV_FILE=/dev/null
  export KUBECONFIG="$BATS_TEST_TMPDIR/kubeconfig"
  touch "$KUBECONFIG"
  export STUB_LOG="$BATS_TEST_TMPDIR/oc.log"
  export NO_COLOR=1
  export IMAGE_GPU_BURN="registry.example/rgb/gpu-burn@sha256:$(printf '%064d' 0)"
  OUT="$BATS_TEST_TMPDIR/results"
}

bench() { "$ROOT/bench" "$@"; }

@test "help lists every command" {
  run bench help
  [ "$status" -eq 0 ]
  for c in preflight inventory report compare setup operators images smoke run cleanup aws bundle export tools; do
    [[ "$output" == *"$c"* ]] || { echo "missing $c"; return 1; }
  done
}

@test "unknown command fails" {
  run bench frobnicate
  [ "$status" -ne 0 ]
  [[ "$output" == *"unknown command: frobnicate"* ]]
}

@test "command names cannot escape scripts/cmd" {
  run bench ../lib/common
  [ "$status" -ne 0 ]
}

@test "unknown flag fails" {
  run bench run gpu-burn --nodee n1
  [ "$status" -ne 0 ]
  [[ "$output" == *"unknown flag: --nodee"* ]]
}

@test "no implicit cluster: ~/.kube/config is never used" {
  unset KUBECONFIG
  run bench run gpu-burn --node n1 --dry-run
  [ "$status" -ne 0 ]
  [[ "$output" == *"no cluster selected"* ]]
}

@test "run refuses without --node" {
  run bench run gpu-burn --dry-run
  [ "$status" -ne 0 ]
  [[ "$output" == *"--node is required"* ]]
}

@test "run refuses a cluster that was not onboarded" {
  STUB_ONBOARDED=0 run bench run gpu-burn --node n1 --dry-run
  [ "$status" -ne 0 ]
  [[ "$output" == *"not onboarded"* ]]
}

@test "dry run renders manifests and writes nothing to the cluster" {
  run bench run gpu-burn --node n1 --dry-run --out "$OUT"
  echo "$output"
  [ "$status" -eq 0 ]
  ls "$OUT"/*/manifests.yaml
  ! grep -Eq '^(apply|create|delete|adm|annotate|patch|scale)' "$STUB_LOG"
}

@test "sustained load needs --approve-load" {
  run bench run gpu-burn --node n1 --profile gpu-burn --out "$OUT" --yes
  [ "$status" -ne 0 ]
  [[ "$output" == *"--approve-load"* ]]
  ! grep -Eq '^(apply|create)' "$STUB_LOG"
}

@test "busy GPU is refused" {
  STUB_GPU_PODS='[{"metadata":{"namespace":"ml","name":"trainer"},"status":{"phase":"Running"},"spec":{"containers":[{"resources":{"limits":{"nvidia.com/gpu":1}}}]}}]' \
    run bench run gpu-burn --node n1 --out "$OUT" --yes
  [ "$status" -ne 0 ]
  [[ "$output" == *"ml/trainer"* ]]
  [[ "$output" == *"refusing to run"* ]]
}

@test "GPU compute processes outside Kubernetes are refused" {
  STUB_SMI_APPS='4242, /usr/bin/python3, 1024 MiB' run bench run gpu-burn --node n1 --out "$OUT" --yes
  [ "$status" -ne 0 ]
  [[ "$output" == *"outside Kubernetes"* ]]
}

@test "local image names are refused for cluster runs" {
  IMAGE_GPU_BURN=localhost/rhcos-gpu-bench/gpu-burn:0.1.0 run bench run gpu-burn --node n1 --dry-run --out "$OUT"
  [ "$status" -ne 0 ]
  [[ "$output" == *"cannot pull"* ]]
}

@test "an existing PVC is only used when labelled as a test volume" {
  export IMAGE_VDBENCH="registry.example/rgb/vdbench@sha256:$(printf '%064d' 0)"
  local args=(run vdbench --node n1 --dry-run --out "$OUT" --set VDB_TARGET=existing-pvc)
  run bench "${args[@]}" --set VDB_PVC=missing
  [ "$status" -ne 0 ]
  [[ "$output" == *"not found"* ]]
  run bench "${args[@]}" --set VDB_PVC=db-data
  [ "$status" -ne 0 ]
  [[ "$output" == *"not labelled as a test volume"* ]]
  STUB_PVC_LABEL=true run bench "${args[@]}" --set VDB_PVC=scratch
  echo "$output"
  [ "$status" -eq 0 ]
}

@test "smoke runs its three checks (dry run)" {
  export IMAGE_NCCL="registry.example/rgb/nccl@sha256:$(printf '%064d' 0)"
  export IMAGE_DCGM="registry.example/rgb/dcgm@sha256:$(printf '%064d' 0)"
  run bench smoke --node n1 --dry-run --out "$OUT"
  echo "$output"
  [ "$status" -eq 0 ]
  [[ "$output" != *"command not found"* ]]
  [ "$(ls -d "$OUT"/*-gpu-burn-* "$OUT"/*-nccl-* "$OUT"/*-dcgm-* | wc -l)" -eq 3 ]
}

@test "HPL is refused in host mode" {
  run bench run hpl --node n1 --mode host --dry-run --out "$OUT"
  [ "$status" -ne 0 ]
  [[ "$output" == *"supports modes job, podman"* ]]
}

@test "unknown node is refused" {
  run bench run gpu-burn --node n9 --dry-run
  [ "$status" -ne 0 ]
  [[ "$output" == *"node not found: n9"* ]]
}

@test "typed approval cannot be skipped with --yes when stdin is not a terminal" {
  run bash -c "source '$ROOT/scripts/lib/common.sh'; ASSUME_YES=1; OPT_CONFIRM=''; confirm_typed abc 'why' </dev/null"
  [ "$status" -ne 0 ]
  [[ "$output" == *"--confirm abc"* ]]
}

@test "wrong --confirm word is rejected" {
  run bash -c "source '$ROOT/scripts/lib/common.sh'; OPT_CONFIRM=nope; confirm_typed abc 'why'"
  [ "$status" -ne 0 ]
}

@test "report and compare work offline on fixture runs" {
  mkdir -p "$OUT"
  for m in job podman; do
    d="$OUT/r-$m"
    mkdir -p "$d/raw"
    printf '{"run_id":"r-%s","benchmark":"gpu-burn","profile":"gpu-burn","mode":"%s","status":"passed","nodes":["n1"],"gpu_count":1,"gpus":[{"name":"NVIDIA L4"}],"headline":{"name":"x","value":%s,"unit":"Gflop/s"},"cluster":{}}' \
      "$m" "$m" "$([[ $m == job ]] && echo 100 || echo 95)" >"$d/run.json"
    echo '{}' >"$d/metrics.json"
  done
  run bench report "$OUT" --out "$BATS_TEST_TMPDIR/rep"
  [ "$status" -eq 0 ]
  [ -s "$BATS_TEST_TMPDIR/rep/report.html" ]
  run bench compare "$OUT"
  [ "$status" -eq 0 ]
  [[ "$output" == *"-5.00%"* ]]
}

# Mode R: a standalone RHEL server. The stub nvidia-smi stands in for the driver; no cluster exists.
rhel_os() {
  export BENCH_OS_RELEASE="$BATS_TEST_TMPDIR/os-release"
  printf '%s\n' 'NAME="Red Hat Enterprise Linux"' 'ID="rhel"' 'VERSION_ID="9.6"' \
    'PRETTY_NAME="Red Hat Enterprise Linux 9.6 (Plow)"' >"$BENCH_OS_RELEASE"
  unset KUBECONFIG
}

@test "Mode R refuses to run on an OpenShift node" {
  rhel_os
  printf '%s\n' 'ID="rhcos"' 'OPENSHIFT_VERSION="4.20"' >"$BENCH_OS_RELEASE"
  run bench run gpu-burn --mode rhel --dry-run --out "$OUT"
  [ "$status" -ne 0 ]
  [[ "$output" == *"this is an OpenShift node"* ]]
}

@test "Mode R dry run needs no cluster and touches none" {
  rhel_os
  run bench run gpu-burn --mode rhel --dry-run --out "$OUT"
  echo "$output"
  [ "$status" -eq 0 ]
  grep -q '"mode": "rhel"' "$OUT"/*/run-spec.json
  grep -q '"runner": "native"' "$OUT"/*/run-spec.json
  grep -q '^BENCH_CMD=cd .*/bin && ./gpu_burn' "$OUT"/*/host-command.txt
  # Only the read-only stubs were called: no oc invocation at all.
  [ -z "$(grep -Ev '^(nvidia-smi|podman --version|podman image exists)( |$)' "$STUB_LOG" 2>/dev/null)" ]
}

@test "Mode R sustained load needs --approve-load" {
  rhel_os
  run bench run gpu-burn --mode rhel --profile gpu-burn --out "$OUT" --yes
  [ "$status" -ne 0 ]
  [[ "$output" == *"--approve-load"* ]]
}

@test "Mode R refuses busy GPUs" {
  rhel_os
  STUB_SMI_APPS="4242, python3, 1024 MiB" run bench run gpu-burn --mode rhel --out "$OUT" --yes
  [ "$status" -ne 0 ]
  [[ "$output" == *"the GPUs are in use"* ]]
}

@test "Mode R refuses an NVSwitch fabric that is not ready" {
  rhel_os
  STUB_SMI_FABRIC="In Progress" run bench run gpu-burn --mode rhel --dry-run --out "$OUT"
  [ "$status" -ne 0 ]
  [[ "$output" == *"NVSwitch fabric not ready"* ]]
}

@test "Mode R only targets the server it runs on" {
  rhel_os
  run bench run gpu-burn --mode rhel --node some-other-server --dry-run --out "$OUT"
  [ "$status" -ne 0 ]
  [[ "$output" == *"runs on this server"* ]]
}

@test "Mode R smoke needs no --node (dry run)" {
  rhel_os
  run bench smoke --mode rhel --dry-run --out "$OUT"
  echo "$output"
  [ "$status" -eq 0 ]
  ls "$OUT" | grep -q -- '-gpu-burn-rhel-'
  ls "$OUT" | grep -q -- '-nccl-rhel-'
}

@test "Mode R preflight reports every section on a server without CDI specs or DCGM" {
  rhel_os
  run bench preflight --mode rhel
  echo "$output"
  [[ "$output" == *"NVIDIA driver"* ]]
  [[ "$output" == *"hpl, hpl-mxp"* ]]
  [[ "$output" == *"dcgm:"* ]]
}

@test "Mode R podman runs stop first when SELinux keeps containers off the GPUs" {
  rhel_os
  STUB_SELINUX=Enforcing run bench run hpl --mode rhel --out "$OUT" --yes
  echo "$output"
  [ "$status" -ne 0 ]
  [[ "$output" == *"setsebool -P container_use_devices on"* ]]
  [[ "$output" == *"PODMAN_LABEL_DISABLE=1"* ]]
  # Either remedy gets past the check (to the missing CDI spec on this machine).
  STUB_SELINUX=Enforcing STUB_CONTAINER_USE_DEVICES=on bench run hpl --mode rhel --out "$OUT" --yes >"$BATS_TEST_TMPDIR/o" 2>&1 || true
  ! grep -q container_use_devices "$BATS_TEST_TMPDIR/o"
  grep -q "CDI device" "$BATS_TEST_TMPDIR/o"
  STUB_SELINUX=Permissive bench run hpl --mode rhel --out "$OUT" --yes >"$BATS_TEST_TMPDIR/o" 2>&1 || true
  ! grep -q container_use_devices "$BATS_TEST_TMPDIR/o"
  grep -q "CDI device" "$BATS_TEST_TMPDIR/o"
  STUB_SELINUX=Enforcing bench run hpl --mode rhel --set PODMAN_LABEL_DISABLE=1 --out "$OUT" --yes >"$BATS_TEST_TMPDIR/o" 2>&1 || true
  ! grep -q container_use_devices "$BATS_TEST_TMPDIR/o"
  grep -q "CDI device" "$BATS_TEST_TMPDIR/o"
}

@test "Mode R reads the DCGM version past dcgmi's leading blank line" {
  rhel_os
  mkdir -p "$BATS_TEST_TMPDIR/bin"
  # As DCGM 4.8.0 prints it on RHEL 9 (captured 2026-12-05): a blank line first.
  printf '#!/bin/sh\nprintf "\\ndcgmi  version: 4.8.0\\n\\n"\n' >"$BATS_TEST_TMPDIR/bin/dcgmi"
  chmod +x "$BATS_TEST_TMPDIR/bin/dcgmi"
  PATH="$BATS_TEST_TMPDIR/bin:$PATH" run bench preflight --mode rhel
  echo "$output"
  [[ "$output" == *"dcgm: 4.8.0"* ]]
  source "$ROOT/scripts/lib/rhel.sh"
  [ "$(PATH="$BATS_TEST_TMPDIR/bin:$PATH" rhel_dcgm_version)" = 4.8.0 ]
  [ "$(PATH=/usr/bin:/bin rhel_dcgm_version)" = none ]
}
