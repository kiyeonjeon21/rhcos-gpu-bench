# shellcheck shell=bash
# OLM helpers. Custom resources come from the installed CSV's alm-examples, never from YAML
# copied out of documentation: field names change between operator versions and copied YAML
# rots within months. Only the deviations we actually need are patched on top.

# olm_subscribe <package> <namespace> [channel]
# Manual approval: an operator upgrade in the middle of a benchmark campaign would change the
# driver under the measurements. The first InstallPlan is approved here; later ones are not.
olm_subscribe() {
  local pkg="$1" ns="$2" want="${3:-}" line channel source source_ns csv default
  line="$(oc get packagemanifest "$pkg" -n openshift-marketplace -o json 2>/dev/null | py olm-channel --channel "$want")" \
    || die "package $pkg not found in any catalog (oc get catalogsource -n openshift-marketplace).
  In a disconnected cluster, mirror it first: see docs/airgap.md."
  IFS=$'\t' read -r channel source source_ns csv default <<<"$line"
  ok "$pkg: channel $channel ($csv) from $source; catalog default is $default"

  if ((DRY_RUN)); then
    info "[dry-run] would subscribe $pkg in $ns"
    return 0
  fi
  oc get ns "$ns" >/dev/null 2>&1 || oc create ns "$ns" >/dev/null
  # Two OperatorGroups in one namespace stop every operator in it, silently. Reuse any existing one.
  if [[ -z "$(oc get operatorgroup -n "$ns" -o name 2>/dev/null)" ]]; then
    oc apply -f - >/dev/null <<EOF
apiVersion: operators.coreos.com/v1
kind: OperatorGroup
metadata:
  name: $ns
  namespace: $ns
spec:
  targetNamespaces:
    - $ns
EOF
  fi
  oc apply -f - >/dev/null <<EOF
apiVersion: operators.coreos.com/v1alpha1
kind: Subscription
metadata:
  name: $pkg
  namespace: $ns
spec:
  channel: $channel
  name: $pkg
  source: $source
  sourceNamespace: $source_ns
  installPlanApproval: Manual
  startingCSV: $csv
EOF
  olm_approve_initial "$ns" "$pkg" "$csv"
}

olm_approve_initial() {
  local ns="$1" pkg="$2" csv="$3" plan waited=0
  while ((waited < 300)); do
    plan="$(oc get subscription "$pkg" -n "$ns" -o jsonpath='{.status.installPlanRef.name}' 2>/dev/null || true)"
    if [[ -n "$plan" ]]; then
      if [[ "$(oc get installplan "$plan" -n "$ns" -o jsonpath='{.spec.approved}')" != true ]]; then
        # Only approve the plan that installs exactly the CSV we chose.
        oc get installplan "$plan" -n "$ns" -o jsonpath='{.spec.clusterServiceVersionNames}' | grep -q "$csv" \
          || die "InstallPlan $plan does not install $csv; refusing to approve it"
        oc patch installplan "$plan" -n "$ns" --type merge -p '{"spec":{"approved":true}}' >/dev/null
        ok "approved InstallPlan $plan ($csv)"
      fi
      return 0
    fi
    sleep 5
    waited=$((waited + 5))
  done
  die "no InstallPlan appeared for $pkg in $ns"
}

# Prints only the CSV name on stdout; progress goes to stderr.
olm_wait_csv() {
  local ns="$1" pkg="$2" timeout="${3:-900}" waited=0 csv phase
  while ((waited < timeout)); do
    csv="$(oc get subscription "$pkg" -n "$ns" -o jsonpath='{.status.installedCSV}' 2>/dev/null || true)"
    if [[ -n "$csv" ]]; then
      phase="$(oc get csv "$csv" -n "$ns" -o jsonpath='{.status.phase}' 2>/dev/null || true)"
      if [[ "$phase" == Succeeded ]]; then
        log "$csv Succeeded"
        printf '%s' "$csv"
        return 0
      fi
    fi
    sleep 10
    waited=$((waited + 10))
  done
  die "CSV for $pkg did not reach Succeeded in ${timeout}s (oc get csv,installplan -n $ns)"
}

olm_apply_example() {
  local ns="$1" csv="$2" kind="$3" set_ns="${4:-}"
  local ex
  ex="$(oc get csv "$csv" -n "$ns" -o json | py alm-example "$kind" --namespace "$set_ns")" \
    || die "$csv has no $kind in alm-examples; create it from the operator documentation"
  run_or_print oc apply -f - <<<"$ex" >/dev/null
  ok "$kind applied from $csv alm-examples"
}
