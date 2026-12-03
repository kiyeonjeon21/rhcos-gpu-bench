# Execution modes

| | Mode C: OpenShift Job | Mode B: Podman on the node | Mode A: host native |
| --- | --- | --- | --- |
| `--mode` | `job` (default) | `podman` | `host` |
| Support status | Supported path | Experimental | Experimental |
| GPU access | device plugin (`nvidia.com/gpu`) | CDI device names from `/var/run/cdi` | `/dev/nvidia*` and `libcuda` from `/run/nvidia/driver` |
| Scheduler aware | yes | no (node must be cordoned) | no (node must be cordoned) |
| Security | `restricted-v2` | rootful podman, container runs as UID 1001 with all capabilities dropped | root on the host through a transient systemd unit |
| Needs | onboarded cluster | `./bench setup host-modes` | `./bench setup host-modes` |
| Benchmarks | all | gpu-burn, nccl (single node), hpl, hpl-mxp, dcgm, vdbench | gpu-burn, nccl (single node), vdbench |
| Multi-node | yes (launcher + worker pods) | no | no |

Mode C is what you should use to validate a cluster.
Modes A and B exist to answer "does running outside Kubernetes change the result?" and "does this benchmark work at all on RHCOS without the platform in the way?".
They rely on how the GPU Operator lays out files on the host, which is not a documented interface; see [research.md](research.md) sections 3 and 4.

## Mode C: OpenShift Job

- Single node: one ConfigMap (entry.sh, run spec, generated input files) and one Job.
- The pod is pinned to the node with node affinity on `metadata.name`, so it still goes through the scheduler and the device plugin (unlike `nodeName`).
- It tolerates the `nvidia.com/gpu` taint the AWS lab puts on GPU nodes.
- Security context: non-root, no privilege escalation, all capabilities dropped, RuntimeDefault seccomp, no service account token.
  `restricted-v2` admits it as is.
- Results live in an `emptyDir`; when the benchmark ends, `entry.sh` writes `.done` and waits up to 15 minutes for the collector to copy the directory and write `.collected`.
- `activeDeadlineSeconds` (timeout + 45 minutes) and `ttlSecondsAfterFinished` (1 day) bound the Job even if the bastion goes away.

Multi-node (NCCL and HPL across nodes):

- One worker pod per node holds the GPUs and sleeps; a launcher pod runs `mpirun`.
- `mpirun` starts its daemons in the workers through `oc exec` (`kubexec.sh` as `OMPI_MCA_plm_rsh_agent`), so no pod runs sshd.
  The launcher's service account may only `get`/`list` pods and create `pods/exec` in the benchmark namespace.
- `oc` comes from the cluster's own release `cli` image (an init container copies it), so nothing extra has to be mirrored.
- TCP: restricted-v2, NCCL with `NCCL_IB_DISABLE=1`.
- RDMA: the `rhcos-gpu-bench-rdma` SCC (restricted-v2 plus `IPC_LOCK`), an RDMA resource (default `rdma/rdma_shared_device_a`) and optionally a secondary network (`RDMA_NETWORKS`).
- EFA: implemented as manifests only (`vpc.amazonaws.com/efa`, hugepages); unsupported on RHCOS.

## Mode B: Podman on the node

What happens:

1. The node must be cordoned. With `--cordon` the tool cordons it, annotates it with the run ID and uncordons it afterwards; it never uncordons a node it did not cordon.
2. GPU-idle gate.
3. A pod pulls the image through CRI-O. Podman and CRI-O share `/var/lib/containers/storage`, so this uses the cluster's pull secret and mirror configuration (IDMS/ITMS) and works disconnected.
4. A node agent pod starts (privileged, host filesystem at `/host`, service account `rhcos-gpu-bench-node-agent`).
5. The CDI specs under `/var/run/cdi` and `/etc/cdi` are read; the device plugin's per-UUID names are used (`k8s.device-plugin.nvidia.com/gpu=<UUID>`), or `management.nvidia.com/gpu=all` when the run uses every GPU.
6. `podman run --user 1001:0 --cap-drop=all --security-opt=no-new-privileges --network=none --device <CDI name> ... entry.sh`.
7. Results are streamed back, and the container, temp directory and agent are removed.

Not done, on purpose:

- Generating CDI specs, changing SELinux booleans (`container_use_devices`) or creating device nodes. These modify the host.
- Disabling SELinux label separation by default. `--set PODMAN_LABEL_DISABLE=1` does it for one run and records it as a security deviation.

## Mode A: host native

1. Same cordon, idle, pre-pull and agent steps as Mode B.
2. The image's payload (`/opt/rhcos-gpu-bench/payload`: binaries, CUDA runtime, NCCL, Open MPI, licenses) is copied out with `podman create` + `podman cp` into `/var/tmp/rhcos-gpu-bench/<run>/`.
   Nothing is installed; `/var/tmp` is the writable, persistent location on RHCOS.
3. The tool probes for `libcuda.so.1` under `/run/nvidia/driver/usr/lib64` (and two other locations) and for `/dev/nvidiactl`, `/dev/nvidia-uvm`, `/dev/nvidia0`.
   If either is missing it stops; it does not create device nodes.
4. `systemd-run --unit=rgb-<id> --collect --property=RuntimeMaxSec=<timeout>` starts `entry.sh` with `LD_LIBRARY_PATH` pointing at the payload and the driver root.
5. Results are streamed back; the unit and temp directory are removed.

HPL and HPL-MxP are not offered in Mode A: NVIDIA ships them only inside the NGC image, linked against HPC-X, and there is no host build to run.
DCGM is not offered either: installing DCGM on RHCOS would be a host modification.

## Reaching the host: `--via agent` or `--via ssh`

- `agent` (default): a pod like `oc debug node/...`, alive for the run only, created only when the namespace has the `host-modes` feature.
- `ssh`: `ssh core@<InternalIP>` with `sudo`, key from `BENCH_SSH_KEY` or `SSH_KEY_PATH`.
  Red Hat discourages SSH to RHCOS nodes and the Machine Config Operator marks the node as accessed; the tool warns.
