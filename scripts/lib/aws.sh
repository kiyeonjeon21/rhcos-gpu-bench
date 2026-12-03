# shellcheck shell=bash
# AWS helpers for the lab lifecycle. Every call goes through aws_r so the region is never implicit,
# and AWS_PROFILE comes from .env (require_aws_env). There is no default-profile fallback.

QUOTA_STANDARD='L-1216C47A' # Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances
QUOTA_G_VT='L-DB2E81BA'     # Running On-Demand G and VT instances
QUOTA_P='L-417A185B'        # Running On-Demand P instances
QUOTA_EIP='L-0263D0A3'      # EC2-VPC Elastic IPs

aws_r() { aws --region "$REGION" "$@"; }

# Account ID for building ARNs. Never through sts get-caller-identity: that call only answers
# "who am I", and the account owner reads the key's last-used service to tell whether a key is
# still in real use. Order: AWS_ACCOUNT_ID, the profile's sso_account_id (no API call), then the
# ARN of the IAM user or of any IAM role in the account.
aws_account_id() {
  if [[ -z "${_AWS_ACCOUNT_ID:-}" ]]; then
    local id="${AWS_ACCOUNT_ID:-}"
    [[ -n "$id" ]] || id="$(aws configure get sso_account_id 2>/dev/null || true)"
    # IAM user keys: the user's own ARN. Otherwise any role's ARN. With --max-items the CLI prints
    # the pagination token as a second line ("None"), so only the first line is an ARN.
    if [[ ! "$id" =~ ^[0-9]{12}$ ]]; then
      id="$(aws iam get-user --query User.Arn --output text 2>/dev/null | head -n1 | cut -d: -f5)"
    fi
    if [[ ! "$id" =~ ^[0-9]{12}$ ]]; then
      id="$(aws iam list-roles --max-items 1 --query 'Roles[0].Arn' --output text 2>/dev/null | head -n1 | cut -d: -f5)"
    fi
    [[ "$id" =~ ^[0-9]{12}$ ]] || die "cannot determine the AWS account ID; set AWS_ACCOUNT_ID in .env"
    _AWS_ACCOUNT_ID="$id"
  fi
  printf '%s' "$_AWS_ACCOUNT_ID"
}

# Which vCPU quota an instance type counts against. Empty for families we do not handle.
quota_code_for_type() {
  local family="${1%%.*}"
  case "$family" in
    p*) echo "$QUOTA_P" ;;
    g* | vt*) echo "$QUOTA_G_VT" ;;
    [acdhimrtz]*) echo "$QUOTA_STANDARD" ;;
    *) echo '' ;;
  esac
}

quota_value() {
  local v
  v="$(aws_r service-quotas get-service-quota --service-code ec2 --quota-code "$1" \
    --query 'Quota.Value' --output text 2>/dev/null)" || return 1
  [[ "$v" =~ ^[0-9.]+$ ]] || return 1
  printf '%s' "${v%.*}"
}

instance_vcpus() {
  aws_r ec2 describe-instance-types --instance-types "$1" \
    --query 'InstanceTypes[0].VCpuInfo.DefaultVCpus' --output text 2>/dev/null
}

# vCPUs already held by running/pending instances that count against the same quota.
# The reference lab compared quota >= need and forgot this, which passes preflight and then
# fails at launch when another GPU instance is already up.
used_vcpus_for_quota() {
  local code="$1" types t n cnt v used=0
  types="$(aws_r ec2 describe-instances --filters Name=instance-state-name,Values=running,pending \
    --query 'Reservations[].Instances[].InstanceType' --output text 2>/dev/null | tr '\t' '\n' | sort | uniq -c)"
  while read -r cnt t; do
    [[ -n "$t" ]] || continue
    [[ "$(quota_code_for_type "$t")" == "$code" ]] || continue
    v="$(instance_vcpus "$t")"
    [[ "$v" =~ ^[0-9]+$ ]] && used=$((used + v * cnt))
  done <<<"$types"
  printf '%s' "$used"
}

# check_quota_headroom <instance-type> <count>  -> prints a line, returns 1 when short
check_quota_headroom() {
  local itype="$1" count="$2" code quota used need v
  code="$(quota_code_for_type "$itype")"
  [[ -n "$code" ]] || {
    warn "no known vCPU quota class for $itype; not checked"
    return 0
  }
  v="$(instance_vcpus "$itype")"
  [[ "$v" =~ ^[0-9]+$ ]] || {
    bad "cannot describe instance type $itype in $REGION"
    return 1
  }
  need=$((v * count))
  quota="$(quota_value "$code")" || {
    warn "cannot read quota $code"
    return 0
  }
  used="$(used_vcpus_for_quota "$code")"
  if ((quota - used >= need)); then
    ok "quota $code: $quota vCPU, in use $used, need $need for ${count}x $itype"
  else
    bad "quota $code: $quota vCPU, in use $used, need $need for ${count}x $itype"
    info "request an increase in Service Quotas ($code); approval can take a day or more"
    return 1
  fi
}

offered_in_az() {
  local itype="$1" az="$2"
  [[ "$(aws_r ec2 describe-instance-type-offerings --location-type availability-zone \
    --filters "Name=instance-type,Values=$itype" "Name=location,Values=$az" \
    --query 'InstanceTypeOfferings[0].InstanceType' --output text 2>/dev/null)" == "$itype" ]]
}

azs_offering() {
  aws_r ec2 describe-instance-type-offerings --location-type availability-zone \
    --filters "Name=instance-type,Values=$1" --query 'InstanceTypeOfferings[].Location' \
    --output text 2>/dev/null | tr '\t' ' '
}

find_hosted_zone_id() {
  aws route53 list-hosted-zones-by-name --dns-name "${BASE_DOMAIN}." \
    --query "HostedZones[?Name=='${BASE_DOMAIN}.' && Config.PrivateZone==\`false\`].Id | [0]" \
    --output text 2>/dev/null | sed 's|/hostedzone/||;s|^None$||'
}

cluster_infra_id() {
  [[ -f "$CLUSTER_DIR/metadata.json" ]] || return 1
  py json-get "$CLUSTER_DIR/metadata.json" infraID
}

# Cost ledger: every change to what is billed is appended with its hourly rate, so `aws status`
# can integrate actual spend over time instead of multiplying today's rate by elapsed hours.
ledger_add() {
  local event="$1" hourly="$2" note="${3:-}"
  mkdir -p "$CLUSTER_DIR"
  py ledger-add --file "$CLUSTER_DIR/cost-ledger.jsonl" --event "$event" --hourly "$hourly" --note "$note"
}
