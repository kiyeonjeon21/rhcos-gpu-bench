# shellcheck shell=bash
# ./bench aws <plan|create|status|add-gpu|remove-gpu|destroy|verify-clean|sweep|watchdog|budget>
#
# Temporary AWS IPI lab clusters for validating the toolkit. Adapted from ocp-aws-lab with
# its known gaps fixed: live prices, a cost ledger that counts GPU hours, quota headroom that
# subtracts running instances, a runtime limit that works without a laptop, and a leftover
# check that matches load balancers and NAT gateways by tag instead of by name.

MAPI_NS=openshift-machine-api
WATCHDOG_NAMESPACE=rhcos-gpu-bench-watchdog
: "${CLUSTER_MAX_HOURS:=8}"

_aws_cluster_profile_file() {
  local f="$BENCH_ROOT/profiles/aws/$CLUSTER_PROFILE.env"
  [[ -f "$f" ]] || die "unknown CLUSTER_PROFILE '$CLUSTER_PROFILE' (see profiles/aws/)"
  printf '%s' "$f"
}

_iso_in_hours() {
  python3 -c 'import sys,time; print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time()+float(sys.argv[1])*3600)))' "$1"
}

_sha10() { python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest()[:10])'; }

# The approval token covers everything that decides what gets billed: the install-config
# without secrets, region, version and the hourly estimate. Any change after `plan` changes it.
_plan_token() {
  {
    grep -v -E '^(pullSecret|sshKey):' "$CLUSTER_DIR/install-config.yaml.bak"
    printf '%s\n' "$REGION" "$OCP_VERSION" "$CLUSTER_PROFILE"
    py json-get "$CLUSTER_DIR/plan.json" hourly_usd
  } | _sha10
}

_cluster_hourly() {
  local tmp
  tmp="$(mktemp)"
  py cost-plan --region "$REGION" --cluster-profile "$(_aws_cluster_profile_file)" --json-out "$tmp" >/dev/null
  py json-get "$tmp" hourly_usd
  rm -f "$tmp"
}

_gpu_hourly() {
  local itype="$1" count="$2" tmp
  tmp="$(mktemp)"
  py cost-plan --region "$REGION" --gpu-type "$itype" --gpu-count "$count" --gpu-volume "$GPU_VOLUME_SIZE" \
    --json-out "$tmp" >/dev/null
  py json-get "$tmp" hourly_usd
  rm -f "$tmp"
}

_lab_kubeconfig() {
  [[ -f "$CLUSTER_DIR/auth/kubeconfig" ]] || die "no lab cluster kubeconfig at $CLUSTER_DIR/auth/kubeconfig"
  OPT_KUBECONFIG="$CLUSTER_DIR/auth/kubeconfig"
  need_cluster
}

# ---------------------------------------------------------------------------
_aws_plan() {
  require_aws_env
  require_cmds aws openshift-install
  local profile_file
  profile_file="$(_aws_cluster_profile_file)"
  [[ -f "$PULL_SECRET_PATH" ]] || die "pull secret not found: $PULL_SECRET_PATH
  Download it from https://console.redhat.com/openshift/install/pull-secret (never commit it)."
  [[ -f "$SSH_KEY_PATH.pub" ]] || die "SSH public key not found: $SSH_KEY_PATH.pub
  Create one: ssh-keygen -t ed25519 -N '' -f $SSH_KEY_PATH"
  [[ ! -f "$CLUSTER_DIR/metadata.json" ]] || die "$CLUSTER_DIR/metadata.json exists: a cluster from this directory may still be running.
  Destroy it first (./bench aws destroy)."
  [[ "$(openshift-install version | awk 'NR==1{print $2}')" == "$OCP_VERSION" ]] \
    || die "openshift-install is not $OCP_VERSION. Run ./bench tools fetch"

  mkdir -p "$CLUSTER_DIR"
  chmod 700 "$CLUSTER_DIR"
  local expires out="$CLUSTER_DIR/install-config.yaml"
  expires="$(_iso_in_hours "$CLUSTER_MAX_HOURS")"

  head1 "Rendering install-config ($CLUSTER_PROFILE)"
  # Secrets go through the environment of one python process, never through argv.
  (
    set -a
    # shellcheck disable=SC1090
    source "$profile_file"
    set +a
    PULL_SECRET="$(python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1])), separators=(",",":")))' "$PULL_SECRET_PATH")"
    SSH_PUBLIC_KEY="$(<"$SSH_KEY_PATH.pub")"
    EXPIRES_AT="$expires"
    export PULL_SECRET SSH_PUBLIC_KEY EXPIRES_AT AZ
    umask 077
    py render-template "$BENCH_ROOT/infra/aws/install-config.yaml.tpl" \
      --env BASE_DOMAIN --env CLUSTER_NAME --env REGION --env AZ --env OWNER --env EXPIRES_AT \
      --env CONTROL_COUNT --env CONTROL_TYPE --env WORKER_COUNT --env WORKER_TYPE --env ROOT_GB \
      --env PULL_SECRET --env SSH_PUBLIC_KEY >"$out"
  )
  # openshift-install consumes install-config.yaml; keep a copy for retries and for the token.
  cp "$out" "$out.bak"
  chmod 600 "$out" "$out.bak"
  ok "$out"

  head1 "Cost estimate (cluster only; GPU nodes are approved separately by add-gpu)"
  py cost-plan --region "$REGION" --cluster-profile "$profile_file" --hours "$CLUSTER_MAX_HOURS" \
    --json-out "$CLUSTER_DIR/plan.json" | sed 's/^/  /'
  info ""
  info "for reference, one GPU node ($GPU_INSTANCE_TYPE) adds \$$(_gpu_hourly "$GPU_INSTANCE_TYPE" 1)/h"

  head1 "Plan"
  info "cluster   : $CLUSTER_NAME.$BASE_DOMAIN  ($CLUSTER_PROFILE: $(grep '^DESCRIPTION=' "$profile_file" | cut -d= -f2- | tr -d '"'))"
  info "OpenShift : $OCP_VERSION"
  info "region/AZ : $REGION / $AZ"
  info "profile   : AWS_PROFILE=$AWS_PROFILE"
  info "hard TTL  : $CLUSTER_MAX_HOURS h -> instances are terminated at $expires even if nobody is around"
  local token
  token="$(_plan_token)"
  printf '%s\n' "$token" >"$CLUSTER_DIR/plan.token"
  printf '\n  Approval token: %s%s%s\n' "$C_YEL" "$token" "$C_RST"
  info "Create with: ./bench aws create   (it asks for this token, or pass --confirm $token)"
}

# ---------------------------------------------------------------------------
_aws_preflight_checks() {
  local profile_file="$1" failed=0 v t n peak=0
  head1 "Pre-create checks"
  if offered_in_az "$GPU_INSTANCE_TYPE" "$AZ"; then
    ok "$GPU_INSTANCE_TYPE offered in $AZ"
  else
    bad "$GPU_INSTANCE_TYPE is not offered in $AZ (offered in: $(azs_offering "$GPU_INSTANCE_TYPE"))"
    info "the cluster is single-AZ; GPU nodes can only be added in $AZ"
    failed=1
  fi
  # Peak standard vCPU during install includes the bootstrap node (m6i.xlarge, 4 vCPU).
  for t in CONTROL WORKER; do
    n="$(grep "^${t}_COUNT=" "$profile_file" | cut -d= -f2)"
    v="$(instance_vcpus "$(grep "^${t}_TYPE=" "$profile_file" | cut -d= -f2)")"
    peak=$((peak + n * v))
  done
  peak=$((peak + 4))
  local quota used
  if quota="$(quota_value "$QUOTA_STANDARD")"; then
    used="$(used_vcpus_for_quota "$QUOTA_STANDARD")"
    if ((quota - used >= peak)); then ok "standard vCPU quota $quota, in use $used, install peak $peak"; else
      bad "standard vCPU quota $quota, in use $used, install peak $peak"
      failed=1
    fi
  else warn "cannot read standard vCPU quota"; fi
  check_quota_headroom "$GPU_INSTANCE_TYPE" 1 || warn "GPU quota is short: the cluster can be created but add-gpu will fail"
  local zid
  zid="$(find_hosted_zone_id)"
  if [[ -n "$zid" ]]; then ok "public hosted zone $BASE_DOMAIN ($zid)"; else
    bad "no public Route 53 hosted zone for $BASE_DOMAIN"
    failed=1
  fi
  if command -v dig >/dev/null 2>&1 && dig +short "api.$CLUSTER_NAME.$BASE_DOMAIN" @1.1.1.1 | grep -q .; then
    bad "api.$CLUSTER_NAME.$BASE_DOMAIN already resolves: an older cluster with this name may still exist"
    failed=1
  fi
  return "$failed"
}

_aws_create() {
  require_aws_env
  require_cmds aws openshift-install
  local profile_file
  profile_file="$(_aws_cluster_profile_file)"
  [[ -f "$CLUSTER_DIR/plan.json" && -f "$CLUSTER_DIR/install-config.yaml.bak" ]] || die "no plan. Run ./bench aws plan first."
  [[ ! -f "$CLUSTER_DIR/metadata.json" ]] || die "a cluster was already created from $CLUSTER_DIR (infraID $(cluster_infra_id))"
  local token
  token="$(_plan_token)"
  [[ "$token" == "$(cat "$CLUSTER_DIR/plan.token" 2>/dev/null)" ]] || die "the plan changed since it was shown. Run ./bench aws plan again."

  _aws_preflight_checks "$profile_file" || die "pre-create checks failed; nothing was created"

  local hourly
  hourly="$(py json-get "$CLUSTER_DIR/plan.json" hourly_usd)"
  head1 "Approval"
  info "This creates an OpenShift cluster in $REGION billed at about \$$hourly/h until destroyed."
  info "Hard TTL: instances are terminated after $CLUSTER_MAX_HOURS h by an EventBridge Scheduler + Lambda watchdog."
  if ((DRY_RUN)); then
    info "[dry-run] approval word would be $token; would run: openshift-install create cluster --dir=$CLUSTER_DIR"
    return 0
  fi
  confirm_typed "$token" "Approve the plan shown by './bench aws plan'." || die "not approved; nothing was created"

  head1 "Baseline sweep (what was already billing before this cluster)"
  py aws-sweep --region "$REGION" >"$CLUSTER_DIR/sweep-before.txt" 2>&1 || true
  info "saved to $CLUSTER_DIR/sweep-before.txt"

  [[ -f "$CLUSTER_DIR/install-config.yaml" ]] || cp "$CLUSTER_DIR/install-config.yaml.bak" "$CLUSTER_DIR/install-config.yaml"
  # metadata.json is the only handle destroy has. Back it up however the install ends.
  local backup
  backup="$BENCH_ROOT/clusters/_backups/$CLUSTER_NAME-$(timestamp)"
  # shellcheck disable=SC2064
  trap "[[ -f '$CLUSTER_DIR/metadata.json' ]] && mkdir -p '$backup' && cp '$CLUSTER_DIR/metadata.json' '$backup/'" EXIT

  ledger_add cluster-create "$hourly" "$CLUSTER_PROFILE in $REGION"
  local start rc=0
  start=$(date +%s)
  head1 "openshift-install create cluster (35-45 min)"
  # The installer prints the kubeadmin password at the end; it is in auth/kubeadmin-password.
  set +e
  openshift-install create cluster --dir="$CLUSTER_DIR" --log-level=info 2>&1 | py mask-stream
  rc=${PIPESTATUS[0]}
  set -e
  info "elapsed $((($(date +%s) - start) / 60)) min"

  if [[ -f "$CLUSTER_DIR/metadata.json" ]]; then
    _watchdog_arm || warn "hard TTL watchdog could not be armed. Destroy the cluster manually before $(_iso_in_hours "$CLUSTER_MAX_HOURS")."
  fi
  if ((rc != 0)); then
    bad "install failed (exit $rc). Resources may exist and are billing."
    info "logs: openshift-install gather bootstrap --dir=$CLUSTER_DIR"
    info "clean up: ./bench aws destroy"
    return "$rc"
  fi
  ok "cluster ready: export KUBECONFIG=$CLUSTER_DIR/auth/kubeconfig"
  info "console password: $CLUSTER_DIR/auth/kubeadmin-password (not printed)"
  info "next: ./bench setup, ./bench aws add-gpu, ./bench operators install"
}

# ---------------------------------------------------------------------------
_aws_status() {
  require_aws_env
  head1 "Lab cluster $CLUSTER_NAME"
  if [[ ! -f "$CLUSTER_DIR/metadata.json" ]]; then
    info "no metadata.json: no cluster created from $CLUSTER_DIR"
  else
    info "infraID : $(cluster_infra_id)"
  fi
  if [[ -f "$CLUSTER_DIR/cost-ledger.jsonl" ]]; then
    head1 "Cost ledger (estimated from list prices)"
    py ledger-summary --file "$CLUSTER_DIR/cost-ledger.jsonl"
  fi
  if [[ -f "$CLUSTER_DIR/auth/kubeconfig" ]] && KUBECONFIG="$CLUSTER_DIR/auth/kubeconfig" oc whoami >/dev/null 2>&1; then
    export KUBECONFIG="$CLUSTER_DIR/auth/kubeconfig"
    head1 "Nodes"
    oc get nodes -o custom-columns='NAME:.metadata.name,ROLES:.metadata.labels.node-role\.kubernetes\.io/gpu,TYPE:.metadata.labels.node\.kubernetes\.io/instance-type,GPU:.status.allocatable.nvidia\.com/gpu,READY:.status.conditions[?(@.type=="Ready")].status' | sed 's/^/  /'
    head1 "GPU MachineSets"
    oc get machinesets -n "$MAPI_NS" -l rhcos-gpu-bench.io/gpu=true \
      -o custom-columns='NAME:.metadata.name,DESIRED:.spec.replicas,READY:.status.readyReplicas,TYPE:.spec.template.spec.providerSpec.value.instanceType,EXPIRES:.metadata.annotations.rhcos-gpu-bench\.io/expires-at' 2>/dev/null | sed 's/^/  /'
  else
    info "cluster API not reachable with $CLUSTER_DIR/auth/kubeconfig"
  fi
  head1 "Hard TTL watchdog"
  _watchdog_status
}

# ---------------------------------------------------------------------------
_gpu_machinesets() {
  oc get machinesets -n "$MAPI_NS" -l rhcos-gpu-bench.io/gpu=true \
    -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.spec.template.spec.providerSpec.value.instanceType}{" "}{.spec.replicas}{"\n"}{end}'
}

_aws_add_gpu() {
  require_aws_env
  _lab_kubeconfig
  local count="${POSITIONAL[1]:-1}" itype="$GPU_INSTANCE_TYPE"
  [[ "$count" =~ ^[1-9][0-9]*$ ]] || die "usage: ./bench aws add-gpu [COUNT]  (instance type from GPU_INSTANCE_TYPE)"

  head1 "GPU node request: ${count}x $itype in $AZ"
  local existing name type replicas
  existing="$(_gpu_machinesets)"
  while read -r name type replicas; do
    [[ -n "$name" ]] || continue
    # Never change the instance type of an existing GPU MachineSet: that would silently
    # swap the hardware under a running benchmark campaign, and possibly the price.
    [[ "$type" == "$itype" ]] || die "GPU MachineSet $name uses $type, not $itype.
  Remove it first (./bench aws remove-gpu) if you really want a different GPU type."
  done <<<"$existing"

  offered_in_az "$itype" "$AZ" || die "$itype is not offered in $AZ (offered in: $(azs_offering "$itype")). Nothing was changed."
  ok "$itype offered in $AZ"
  check_quota_headroom "$itype" "$count" || die "insufficient quota. Nothing was changed."
  local gpu_hourly cluster_hourly token expires
  gpu_hourly="$(_gpu_hourly "$itype" "$count")"
  cluster_hourly="$(_cluster_hourly)"
  expires="$(_iso_in_hours "$GPU_MAX_HOURS")"
  py cost-plan --region "$REGION" --gpu-type "$itype" --gpu-count "$count" --gpu-volume "$GPU_VOLUME_SIZE" \
    --hours "$GPU_MAX_HOURS" | sed 's/^/  /'
  info "GPU runtime limit: scaled to 0 at $expires (GPU_MAX_HOURS=$GPU_MAX_HOURS) by the in-cluster watchdog"
  token="$(printf '%s %s %s %s' "$CLUSTER_ID" "$itype" "$count" "$gpu_hourly" | _sha10)"
  if ((DRY_RUN)); then
    info "[dry-run] approval word would be $token; stopping before changing the cluster"
    return 0
  fi
  confirm_typed "$token" "Approve ${count}x $itype at about \$$gpu_hourly/h." || die "not approved; nothing was changed"

  local infra ms_name
  infra="$(oc get infrastructure cluster -o jsonpath='{.status.infrastructureName}')"
  ms_name="$infra-gpu-$AZ"
  if [[ -n "$existing" ]]; then
    oc annotate machineset "$ms_name" -n "$MAPI_NS" --overwrite "rhcos-gpu-bench.io/expires-at=$expires" >/dev/null
    oc scale machineset "$ms_name" -n "$MAPI_NS" --replicas="$count"
  else
    oc get machinesets -n "$MAPI_NS" -o json \
      | py gpu-machineset --name "$ms_name" --instance-type "$itype" --volume-gb "$GPU_VOLUME_SIZE" \
        --replicas "$count" --expires-at "$expires" \
      | oc apply -f -
  fi
  ledger_add gpu-add "$(python3 -c "print(round($cluster_hourly + $gpu_hourly, 4))")" "${count}x $itype"
  _install_gpu_watchdog
  _wait_gpu_machines "$ms_name" "$count"
}

_install_gpu_watchdog() {
  local cli_image
  cli_image="$(oc get istag cli:latest -n openshift -o jsonpath='{.image.dockerImageReference}' 2>/dev/null)" \
    || die "cannot resolve the release 'cli' image (oc get istag cli:latest -n openshift)"
  WATCHDOG_NAMESPACE="$WATCHDOG_NAMESPACE" CLI_IMAGE="$cli_image" \
    py render-template "$BENCH_ROOT/manifests/watchdog/gpu-watchdog.yaml.tpl" --env WATCHDOG_NAMESPACE --env CLI_IMAGE \
    | oc apply -f - >/dev/null
  ok "in-cluster GPU watchdog CronJob in $WATCHDOG_NAMESPACE"
}

_wait_gpu_machines() {
  local ms="$1" want="$2" waited=0 phases failed msg
  head1 "Waiting for GPU machines (typically 5-10 min)"
  while ((waited < 1500)); do
    phases="$(oc get machines -n "$MAPI_NS" -l "machine.openshift.io/cluster-api-machineset=$ms" \
      -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.phase}{"\n"}{end}')"
    failed="$(awk '$2=="Failed"{print $1}' <<<"$phases")"
    if [[ -n "$failed" ]]; then
      msg="$(oc get machine -n "$MAPI_NS" "$(head -n1 <<<"$failed")" -o jsonpath='{.status.errorMessage}')"
      bad "machine failed: $msg"
      if grep -qi -E 'InsufficientInstanceCapacity|capacity' <<<"$msg"; then
        info "AWS has no capacity for this type in $AZ right now. Scaling back to 0; no other type is tried."
      fi
      oc scale machineset "$ms" -n "$MAPI_NS" --replicas=0 >/dev/null
      ledger_add gpu-remove "$(_cluster_hourly)" "machine failed"
      die "GPU node was not provisioned"
    fi
    if (($(awk '$2=="Running"' <<<"$phases" | wc -l) >= want)); then
      ok "machines running"
      break
    fi
    sleep 20
    waited=$((waited + 20))
  done
  oc wait --for=condition=Ready node -l rhcos-gpu-bench.io/gpu=true --timeout=15m >/dev/null && ok "GPU node(s) Ready"
  oc get nodes -l rhcos-gpu-bench.io/gpu=true -o wide | sed 's/^/  /'
  if oc get clusterpolicy -o name 2>/dev/null | grep -q .; then
    info "next: wait for the driver (./bench operators status), then ./bench inventory"
  else
    info "next: ./bench operators install  (NFD + GPU Operator), then ./bench inventory"
  fi
}

_aws_remove_gpu() {
  require_aws_env
  _lab_kubeconfig
  local name type replicas any=0
  while read -r name type replicas; do
    [[ -n "$name" ]] || continue
    any=1
    run_or_print oc scale machineset "$name" -n "$MAPI_NS" --replicas=0
    ((DRY_RUN)) && continue
    info "waiting for $name machines to be deleted"
    oc wait --for=delete machine -n "$MAPI_NS" -l "machine.openshift.io/cluster-api-machineset=$name" --timeout=20m >/dev/null 2>&1 || true
    oc delete machineset "$name" -n "$MAPI_NS"
    ok "removed $name ($type)"
  done <<<"$(_gpu_machinesets)"
  ((any)) || {
    info "no GPU MachineSets"
    return 0
  }
  ((DRY_RUN)) || ledger_add gpu-remove "$(_cluster_hourly)" "all GPU MachineSets removed"
}

# ---------------------------------------------------------------------------
_aws_destroy() {
  require_aws_env
  require_cmds openshift-install
  [[ -f "$CLUSTER_DIR/metadata.json" ]] || die "$CLUSTER_DIR/metadata.json not found.
  Look in clusters/_backups/ and copy it back, or use ./bench aws verify-clean <infraID> to find leftovers."
  local infra
  infra="$(cluster_infra_id)"
  head1 "Destroy $CLUSTER_NAME (infraID $infra) in $REGION"
  if [[ -f "$CLUSTER_DIR/auth/kubeconfig" ]] && KUBECONFIG="$CLUSTER_DIR/auth/kubeconfig" oc whoami >/dev/null 2>&1; then
    local lbs
    lbs="$(KUBECONFIG="$CLUSTER_DIR/auth/kubeconfig" oc get svc -A -o jsonpath='{range .items[?(@.spec.type=="LoadBalancer")]}{.metadata.namespace}/{.metadata.name}{"\n"}{end}' | grep -v '^openshift-ingress/' || true)"
    [[ -z "$lbs" ]] || warn "LoadBalancer services outside openshift-ingress (their ELBs can outlive destroy): $lbs"
    info "benchmark PVCs are deleted with the cluster; their EBS volumes are checked by verify-clean"
  fi
  if ((DRY_RUN)); then
    info "[dry-run] would run openshift-install destroy cluster (approval word: $CLUSTER_NAME)"
    return 0
  fi
  confirm_typed "$CLUSTER_NAME" "This deletes the cluster and everything in it." || die "not confirmed"
  local rc=0
  set +e
  openshift-install destroy cluster --dir="$CLUSTER_DIR" --log-level=info 2>&1 | py mask-stream
  rc=${PIPESTATUS[0]}
  set -e
  ((rc == 0)) || die "destroy failed (exit $rc). Keep metadata.json and run ./bench aws destroy again."
  ledger_add destroyed 0 "openshift-install destroy cluster"
  # Keep going on failure: verify-clean below lists whatever the watchdog left behind.
  _watchdog_disarm || warn "hard TTL watchdog not fully removed; see the leftover check"
  head1 "Leftover check"
  py aws-verify-clean --region "$REGION" --infra-id "$infra" --cluster-name "$CLUSTER_NAME" --base-domain "$BASE_DOMAIN" || rc=$?
  head1 "Region sweep"
  py aws-sweep --region "$REGION" --baseline "$CLUSTER_DIR/sweep-before.txt" || true
  py ledger-summary --file "$CLUSTER_DIR/cost-ledger.jsonl"
  # Keep the cluster directory (ledger, plan, logs) but move it aside so a new plan can start.
  mv "$CLUSTER_DIR" "$BENCH_ROOT/clusters/_destroyed-$CLUSTER_NAME-$(timestamp)"
  return "$rc"
}

_aws_verify_clean() {
  require_aws_env
  local infra="${POSITIONAL[1]:-}"
  [[ -n "$infra" ]] || infra="$(cluster_infra_id 2>/dev/null)" || true
  [[ -n "$infra" ]] || die "usage: ./bench aws verify-clean <infraID>"
  py aws-verify-clean --region "$REGION" --infra-id "$infra" --cluster-name "$CLUSTER_NAME" --base-domain "$BASE_DOMAIN"
}

_aws_sweep() {
  require_aws_env
  local args=(--region "$REGION")
  [[ "${POSITIONAL[1]:-}" == all ]] && args+=(--all)
  [[ -n "${POSITIONAL[1]:-}" && "${POSITIONAL[1]}" != all ]] && args=(--region "${POSITIONAL[1]}")
  py aws-sweep "${args[@]}"
}

# ---------------------------------------------------------------------------
# Hard TTL watchdog: EventBridge Scheduler (one-shot) -> Lambda -> terminate tagged instances.
_watchdog_names() {
  WD_PREFIX="rhcos-gpu-bench-$CLUSTER_NAME"
  WD_FUNCTION="$WD_PREFIX-ttl"
  WD_LAMBDA_ROLE="$WD_PREFIX-ttl-lambda"
  WD_SCHED_ROLE="$WD_PREFIX-ttl-scheduler"
  WD_SCHEDULE="$WD_PREFIX-ttl"
  WD_PATH="/apps/rhcos-gpu-bench/"
}

_iam_tags() {
  printf '%s' "Key=project,Value=rhcos-gpu-bench Key=env,Value=lab Key=role,Value=ttl-watchdog Key=consumer,Value=$CLUSTER_NAME Key=repo,Value=rhcos-gpu-bench Key=secret-ref,Value=none"
}

# Creates or updates a role and its customer-managed policy so they match the documents passed in.
# Updating matters: an earlier, failed arm may have left a role or policy with wrong content.
_ensure_role() {
  local role="$1" trust="$2" policy_doc="$3" account="$4" arn v
  if aws iam get-role --role-name "$role" >/dev/null 2>&1; then
    aws iam update-assume-role-policy --role-name "$role" --policy-document "file://$trust" || return 1
  else
    # shellcheck disable=SC2046
    aws iam create-role --role-name "$role" --path "$WD_PATH" --assume-role-policy-document "file://$trust" \
      --tags $(_iam_tags) >/dev/null || return 1
  fi
  arn="arn:aws:iam::$account:policy${WD_PATH}$role"
  if aws iam get-policy --policy-arn "$arn" >/dev/null 2>&1; then
    # A policy keeps at most 5 versions: drop the non-default ones, then make the new one default.
    # shellcheck disable=SC2016 # backticks are a JMESPath literal, not a shell expansion
    for v in $(aws iam list-policy-versions --policy-arn "$arn" --query 'Versions[?!IsDefaultVersion].VersionId' --output text); do
      aws iam delete-policy-version --policy-arn "$arn" --version-id "$v" || return 1
    done
    aws iam create-policy-version --policy-arn "$arn" --policy-document "file://$policy_doc" --set-as-default >/dev/null || return 1
  else
    # shellcheck disable=SC2046
    aws iam create-policy --policy-name "$role" --path "$WD_PATH" --policy-document "file://$policy_doc" \
      --tags $(_iam_tags) >/dev/null || return 1
  fi
  aws iam attach-role-policy --role-name "$role" --policy-arn "$arn" || return 1
}

# Every step returns on failure explicitly: callers use `_watchdog_arm || warn`, and bash ignores
# `set -e` inside a function called from a `||` list.
_watchdog_arm() {
  _watchdog_names
  local infra account deadline tmp i rc=1
  infra="$(cluster_infra_id)" && [[ -n "$infra" ]] || return 1
  account="$(aws_account_id)" && [[ "$account" =~ ^[0-9]{12}$ ]] || return 1
  deadline="$(_iso_in_hours "$CLUSTER_MAX_HOURS")" || return 1
  tmp="$(mktemp -d)"
  head1 "Arming hard TTL: terminate $infra instances at $deadline"
  export REGION ACCOUNT_ID="$account" INFRA_ID="$infra" FUNCTION_NAME="$WD_FUNCTION"
  {
    py render-template "$BENCH_ROOT/infra/aws/watchdog/lambda-policy.json.tpl" --env REGION --env ACCOUNT_ID --env INFRA_ID --env FUNCTION_NAME >"$tmp/lambda-policy.json" \
      && py render-template "$BENCH_ROOT/infra/aws/watchdog/scheduler-trust.json.tpl" --env ACCOUNT_ID >"$tmp/scheduler-trust.json" \
      && py render-template "$BENCH_ROOT/infra/aws/watchdog/scheduler-policy.json.tpl" --env REGION --env ACCOUNT_ID --env FUNCTION_NAME >"$tmp/scheduler-policy.json" \
      && _ensure_role "$WD_LAMBDA_ROLE" "$BENCH_ROOT/infra/aws/watchdog/lambda-trust.json" "$tmp/lambda-policy.json" "$account" \
      && _ensure_role "$WD_SCHED_ROLE" "$tmp/scheduler-trust.json" "$tmp/scheduler-policy.json" "$account" \
      && (cd "$BENCH_ROOT/infra/aws/watchdog" && python3 -c 'import zipfile,sys; z=zipfile.ZipFile(sys.argv[1],"w"); z.write("lambda_function.py"); z.close()' "$tmp/fn.zip")
  } || {
    rm -rf "$tmp"
    return 1
  }
  if aws_r lambda get-function --function-name "$WD_FUNCTION" >/dev/null 2>&1; then
    aws_r lambda update-function-code --function-name "$WD_FUNCTION" --zip-file "fileb://$tmp/fn.zip" >/dev/null || {
      rm -rf "$tmp"
      return 1
    }
  else
    # A freshly created role takes a few seconds to become assumable by Lambda.
    for i in 1 2 3 4 5 6 7 8 9 10; do
      if aws_r lambda create-function --function-name "$WD_FUNCTION" --runtime python3.12 \
        --handler lambda_function.handler --zip-file "fileb://$tmp/fn.zip" --timeout 120 \
        --role "arn:aws:iam::$account:role${WD_PATH}$WD_LAMBDA_ROLE" \
        --tags "project=rhcos-gpu-bench,consumer=$CLUSTER_NAME" >/dev/null 2>"$tmp/err"; then
        rc=0
        break
      fi
      sleep 6
    done
    ((rc == 0)) || {
      cat "$tmp/err" >&2
      rm -rf "$tmp"
      return 1
    }
  fi
  local fn_arn="arn:aws:lambda:$REGION:$account:function:$WD_FUNCTION" target
  target="$(python3 -c 'import json,sys; print(json.dumps({"Arn":sys.argv[1],"RoleArn":sys.argv[2],"Input":json.dumps({"infra_id":sys.argv[3],"region":sys.argv[4]})}))' \
    "$fn_arn" "arn:aws:iam::$account:role${WD_PATH}$WD_SCHED_ROLE" "$infra" "$REGION")"
  aws_r scheduler delete-schedule --name "$WD_SCHEDULE" >/dev/null 2>&1 || true
  # Updated trust policies also take a few seconds to propagate to EventBridge Scheduler.
  rc=1
  for i in 1 2 3 4 5 6 7 8 9 10; do
    if aws_r scheduler create-schedule --name "$WD_SCHEDULE" --schedule-expression "at(${deadline%Z})" \
      --schedule-expression-timezone UTC --flexible-time-window Mode=OFF --target "$target" \
      --action-after-completion NONE >/dev/null 2>"$tmp/err"; then
      rc=0
      break
    fi
    sleep 6
  done
  ((rc == 0)) || cat "$tmp/err" >&2
  rm -rf "$tmp"
  ((rc == 0)) || return 1
  ok "schedule $WD_SCHEDULE -> $WD_FUNCTION at $deadline UTC"
}

_watchdog_status() {
  _watchdog_names
  aws_r scheduler get-schedule --name "$WD_SCHEDULE" --query '[Name,ScheduleExpression,State]' --output text 2>/dev/null | sed 's/^/  /' \
    || info "no hard TTL schedule"
}

_watchdog_disarm() {
  _watchdog_names
  local account
  account="$(aws_account_id)"
  aws_r scheduler delete-schedule --name "$WD_SCHEDULE" >/dev/null 2>&1 && ok "deleted schedule $WD_SCHEDULE" || true
  aws_r lambda delete-function --function-name "$WD_FUNCTION" >/dev/null 2>&1 && ok "deleted function $WD_FUNCTION" || true
  aws_r logs delete-log-group --log-group-name "/aws/lambda/$WD_FUNCTION" >/dev/null 2>&1 || true
  local role arn v rc=0
  for role in "$WD_LAMBDA_ROLE" "$WD_SCHED_ROLE"; do
    arn="arn:aws:iam::$account:policy${WD_PATH}$role"
    aws iam detach-role-policy --role-name "$role" --policy-arn "$arn" >/dev/null 2>&1 || true
    aws iam delete-role --role-name "$role" >/dev/null 2>&1 && ok "deleted role $role"
    aws iam get-policy --policy-arn "$arn" >/dev/null 2>&1 || continue
    # IAM refuses to delete a policy that still has non-default versions (arming again after a
    # change adds versions), so remove those first.
    # shellcheck disable=SC2016 # backticks are a JMESPath literal, not a shell expansion
    for v in $(aws iam list-policy-versions --policy-arn "$arn" \
      --query 'Versions[?IsDefaultVersion==`false`].VersionId' --output text 2>/dev/null); do
      [[ "$v" == v* ]] || continue
      aws iam delete-policy-version --policy-arn "$arn" --version-id "$v" >/dev/null || rc=1
    done
    if aws iam delete-policy --policy-arn "$arn" >/dev/null; then
      ok "deleted policy $role"
    else
      bad "could not delete policy $arn"
      rc=1
    fi
  done
  return "$rc"
}

_aws_watchdog() {
  require_aws_env
  case "${POSITIONAL[1]:-status}" in
    status) _watchdog_status ;;
    arm | extend)
      [[ -f "$CLUSTER_DIR/metadata.json" ]] || die "no cluster"
      _watchdog_arm
      ;;
    disarm)
      confirm "Remove the hard TTL? The cluster will then run until destroyed." || die "cancelled"
      _watchdog_disarm
      ;;
    test)
      _watchdog_names
      aws_r lambda invoke --function-name "$WD_FUNCTION" --cli-binary-format raw-in-base64-out \
        --payload "{\"infra_id\":\"$(cluster_infra_id)\",\"region\":\"$REGION\",\"dry_run\":true}" /dev/stdout
      ;;
    *) die "usage: ./bench aws watchdog status|arm|extend|disarm|test" ;;
  esac
}

_aws_budget() {
  require_aws_env
  : "${BUDGET_LIMIT:?set BUDGET_LIMIT in .env}" "${BUDGET_EMAIL:?set BUDGET_EMAIL in .env}"
  local account
  account="$(aws_account_id)"
  warn "AWS Budgets lag 8-24 h behind real usage. This is a backstop, not a spending limit."
  confirm "Create or replace monthly budget 'rhcos-gpu-bench' of \$$BUDGET_LIMIT?" || die "cancelled"
  aws budgets delete-budget --account-id "$account" --budget-name rhcos-gpu-bench >/dev/null 2>&1 || true
  aws budgets create-budget --account-id "$account" \
    --budget "{\"BudgetName\":\"rhcos-gpu-bench\",\"BudgetLimit\":{\"Amount\":\"$BUDGET_LIMIT\",\"Unit\":\"USD\"},\"TimeUnit\":\"MONTHLY\",\"BudgetType\":\"COST\"}" \
    --notifications-with-subscribers "[{\"Notification\":{\"NotificationType\":\"ACTUAL\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":50},\"Subscribers\":[{\"SubscriptionType\":\"EMAIL\",\"Address\":\"$BUDGET_EMAIL\"}]},{\"Notification\":{\"NotificationType\":\"FORECASTED\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":100},\"Subscribers\":[{\"SubscriptionType\":\"EMAIL\",\"Address\":\"$BUDGET_EMAIL\"}]}]"
  ok "budget created"
}

cmd_aws() {
  parse_flags "$@"
  case "${POSITIONAL[0]:-}" in
    plan) _aws_plan ;;
    create) keep_awake && _aws_create ;;
    status) _aws_status ;;
    add-gpu) keep_awake && _aws_add_gpu ;;
    remove-gpu) _aws_remove_gpu ;;
    destroy) keep_awake && _aws_destroy ;;
    verify-clean) _aws_verify_clean ;;
    sweep) _aws_sweep ;;
    watchdog) _aws_watchdog ;;
    budget) _aws_budget ;;
    *) die "usage: ./bench aws plan|create|status|add-gpu [N]|remove-gpu|destroy|verify-clean [infraID]|sweep [region|all]|watchdog|budget" ;;
  esac
}
