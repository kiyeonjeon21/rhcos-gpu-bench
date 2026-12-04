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

Mode R (`--mode rhel`) is not an OpenShift mode: it runs on a standalone RHEL server before any cluster exists; see [Mode R](#mode-r-a-rhel-server-without-openshift) below.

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

## Mode R: a RHEL server without OpenShift

For hardware acceptance when GPU servers arrive and before OpenShift is installed on them.
The hardware team installs the NVIDIA driver the usual RHEL way and runs `./bench` on the server itself, as a command-line tool; no containers or Kubernetes knowledge is needed for gpu-burn, NCCL and DCGM.
Results have the same format as Modes A-C, so a RHEL baseline can later be compared with the same benchmark under OpenShift (`./bench compare --set BASELINE=rhel`).

```sh
./bench preflight --mode rhel          # driver, NVSwitch fabric, what can run here
./bench inventory --mode rhel          # GPUs, topology, host, NVIDIA packages
./bench smoke --mode rhel              # gpu-burn 30 s, NCCL, DCGM r1 if DCGM is installed
./bench run hpl --mode rhel --profile hpl --approve-load
./bench report results/
```

| Benchmark | How it runs on the server | Needs on the server |
| --- | --- | --- |
| gpu-burn, nccl (single server) | payload binaries as a process of the invoking user | NVIDIA driver |
| hpl, hpl-mxp | NVIDIA's NGC image under podman, GPUs through CDI | podman, a CDI spec from the NVIDIA Container Toolkit (`nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml`), and with SELinux enforcing the `container_use_devices` boolean (see below) |
| dcgm | the server's own DCGM (`dcgmi`); uses the running host engine or starts a private one | NVIDIA `datacenter-gpu-manager-4` packages |
| vdbench | payload (Vdbench and a JRE) on a dedicated mount point | the Vdbench image built at the site |
| nccl across servers | not offered | |

Where the binaries come from:

1. `images/<name>.oci.tar` of the offline bundle around the toolkit (or `BENCH_IMAGES_DIR`): `benchlib/ociextract.py` unpacks `/opt/rhcos-gpu-bench/payload` from the archive with the Python standard library, verifying every blob against its digest, into `.cache/payload/<name>-<digest>/`.
   No container engine is needed.
2. Otherwise, a podman image of the same name already on the server.

Preparing a server: these administrator steps are the ones run on the lab's RHEL 9 L4 server (2026-12-05); the toolkit does none of them.

```sh
# NVIDIA driver from NVIDIA's CUDA repository (open kernel modules, built by DKMS from EPEL).
dnf config-manager --add-repo https://developer.download.nvidia.com/compute/cuda/repos/rhel9/x86_64/cuda-rhel9.repo
dnf install https://dl.fedoraproject.org/pub/epel/epel-release-latest-9.noarch.rpm
dnf install nvidia-open        # then reboot, or modprobe nvidia
# For HPL and HPL-MxP only:
dnf install podman nvidia-container-toolkit
nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml
setsebool -P container_use_devices on
# For DCGM diagnostics only:
dnf install datacenter-gpu-manager-4-cuda13
```

- DKMS builds the module for the kernel whose `kernel-devel` it finds.
  On the lab server the RHEL 9.6 AMI's kernel had no matching `kernel-devel` in the enabled repositories, so the module was built only for the 9.9 kernel that `dnf update` installed, and needed a reboot into it.
  Check `dkms status` against `uname -r` before running anything.
- With SELinux enforcing, containers cannot open the GPU device nodes (`xserver_misc_device_t`) unless `container_use_devices` is on.
  NVML in the container then fails with "Insufficient Permissions", and SELinux logs no denial for it.
  The toolkit checks this before starting a podman run and in preflight.
  Instead of the boolean, `--set PODMAN_LABEL_DISABLE=1` turns off SELinux separation for that one container and records it in `run.json`.
- AWS g6 and similar platforms attach the GPU with fewer PCIe lanes than DCGM's `pcie` test expects; see [benchmarks.md](benchmarks.md) for the per-sub-test `DCGM_PARAMS` override.

What the toolkit does and does not do on the server:

- It refuses to run on an OpenShift node (RHCOS): those are benchmarked through the cluster.
- It refuses busy GPUs, and stops when an NVSwitch fabric is not ready (fabric manager not running or failed), because CUDA cannot use those GPUs.
- It never installs packages, generates CDI specs, starts services or changes driver settings; preflight says what is missing and the administrator decides.
- Processes run as the invoking user. Root is not required, but without it the kernel log (Xid events) may be unreadable and DCGM may refuse some tests; `sudo -i` is simplest.
- Runs are in the foreground. Over SSH, start long runs inside `tmux` or `screen`.

How far a RHEL result says something about OpenShift: the GPU, NVSwitch, memory, power, cooling, firmware and driver determine these benchmarks, not whether the OS is RHEL or RHCOS (RHCOS is built from RHEL packages).
Use the RHEL minor version and NVIDIA driver version the cluster will use, and the RHEL numbers become the baseline for the same benchmarks under OpenShift.
On one L4 type, Mode R on RHEL 9.9 and Mode C on OpenShift 4.20 agreed within 3% for gpu-burn, NCCL and HPL, with different driver versions and instance sizes; see the [validation matrix](validation-matrix.md).

## Reaching the host: `--via agent` or `--via ssh`

- `agent` (default): a pod like `oc debug node/...`, alive for the run only, created only when the namespace has the `host-modes` feature.
- `ssh`: `ssh core@<InternalIP>` with `sudo`, key from `BENCH_SSH_KEY` or `SSH_KEY_PATH`.
  Red Hat discourages SSH to RHCOS nodes and the Machine Config Operator marks the node as accessed; the tool warns.
