#!/bin/sh
# Open MPI remote launch agent (OMPI_MCA_plm_rsh_agent) for multi-node runs on Kubernetes.
# mpirun calls: kubexec.sh <host> <orted command...>. The host is a worker pod name; the
# launcher pod's service account may only exec into pods of its own namespace (see bench setup).
# Using exec instead of sshd keeps worker pods under restricted-v2.
set -eu
host="$1"
shift
: "${BENCH_OC:=/opt/rhcos-gpu-bench/tools/oc}"
exec "$BENCH_OC" exec -i "$host" -c bench -- /bin/sh -c "$*"
