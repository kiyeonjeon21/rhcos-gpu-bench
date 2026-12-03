# shellcheck shell=bash
# How Modes A and B reach a node's host OS.
#
#   --via agent (default)  a privileged pod with the host root at /host, the same mechanism as
#                          `oc debug node/...`, bound to the node-agent service account that only
#                          `./bench setup host-modes` creates. Works wherever the API works.
#   --via ssh              ssh core@<node InternalIP> with sudo. Red Hat discourages SSH to RHCOS
#                          nodes; the MCO marks the node as accessed. Useful when the API path is
#                          not allowed. Key: BENCH_SSH_KEY or SSH_KEY_PATH.

NODE_VIA=''
NODE_TARGET=''
NODE_AGENT_POD=''
NODE_SSH_HOST=''
NODE_SSH_KEY=''

_tools_image() {
  oc get istag tools:latest -n openshift -o jsonpath='{.image.dockerImageReference}' 2>/dev/null \
    || die "cannot resolve the release 'tools' image (oc get istag tools:latest -n openshift)"
}

node_connect() {
  local node="$1" lifetime="${2:-14400}"
  NODE_VIA="${OPT_VIA:-agent}"
  NODE_TARGET="$node"
  case "$NODE_VIA" in
    agent)
      [[ "$(oc get ns "$BENCH_NAMESPACE" -o jsonpath='{.metadata.annotations.rhcos-gpu-bench\.io/features}')" == *host-modes* ]] \
        || die "Modes A/B need host access, which is off by default.
  Enable it explicitly with: ./bench setup host-modes"
      NODE_AGENT_POD="rgb-agent-$(printf '%s' "$node" | python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest()[:8])')-$RANDOM"
      py manifest-node-agent --namespace "$BENCH_NAMESPACE" --node "$node" --image "$(_tools_image)" \
        --lifetime "$lifetime" --name "$NODE_AGENT_POD" | oc apply -f - >/dev/null
      oc wait --for=condition=Ready "pod/$NODE_AGENT_POD" -n "$BENCH_NAMESPACE" --timeout=300s >/dev/null \
        || die "node agent pod did not start on $node (oc describe pod $NODE_AGENT_POD -n $BENCH_NAMESPACE)"
      ok "node agent $NODE_AGENT_POD on $node"
      ;;
    ssh)
      require_cmds ssh
      NODE_SSH_HOST="$(oc get node "$node" -o jsonpath='{.status.addresses[?(@.type=="InternalIP")].address}')"
      NODE_SSH_KEY="${BENCH_SSH_KEY:-$SSH_KEY_PATH}"
      [[ -f "$NODE_SSH_KEY" ]] || die "SSH key not found: $NODE_SSH_KEY (set BENCH_SSH_KEY)"
      node_sh 'true' || die "ssh core@$NODE_SSH_HOST failed"
      warn "connected over SSH; the Machine Config Operator will mark $node as accessed"
      ;;
    *) die "--via must be agent or ssh" ;;
  esac
}

# Run a bash script (stdin of this function's argument) as root on the host.
node_sh() {
  case "$NODE_VIA" in
    agent) oc exec -i -n "$BENCH_NAMESPACE" "$NODE_AGENT_POD" -- chroot /host /bin/bash -s <<<"$1" ;;
    ssh) ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -i "$NODE_SSH_KEY" "core@$NODE_SSH_HOST" sudo /bin/bash -s <<<"$1" ;;
  esac
}

# Copy a local file to a host path (mode 0644 unless given).
node_put() {
  local src="$1" dest="$2" mode="${3:-0644}" q
  printf -v q '%q' "$dest"
  case "$NODE_VIA" in
    agent) oc exec -i -n "$BENCH_NAMESPACE" "$NODE_AGENT_POD" -- chroot /host /bin/sh -c "cat > $q && chmod $mode $q" <"$src" ;;
    ssh) ssh -o BatchMode=yes -i "$NODE_SSH_KEY" "core@$NODE_SSH_HOST" "sudo sh -c 'cat > $q && chmod $mode $q'" <"$src" ;;
  esac
}

# Stream a host directory back as a tarball. base64 keeps binary data intact through exec/ssh.
node_fetch_dir() {
  local dir="$1" dest="$2" q
  printf -v q '%q' "$dir"
  mkdir -p "$dest"
  node_sh "tar -C $q -czf - . | base64 -w0" | python3 -c 'import base64,sys; sys.stdout.buffer.write(base64.b64decode(sys.stdin.read()))' \
    | tar -xzf - -C "$dest"
}

node_disconnect() {
  if [[ "$NODE_VIA" == agent && -n "$NODE_AGENT_POD" ]]; then
    oc delete pod "$NODE_AGENT_POD" -n "$BENCH_NAMESPACE" --wait=false >/dev/null 2>&1 || true
    NODE_AGENT_POD=''
  fi
}
