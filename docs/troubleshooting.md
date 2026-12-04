# Troubleshooting

Start with `./bench status` (benchmark pods, cordons, leftovers) and the result directory: `run.json` (`notes`), `raw/wrapper.log`, `raw/stderr.log`, `pod-describe.txt` when the pod never started.

## Cluster and onboarding

| Symptom | Cause and fix |
| --- | --- |
| `no cluster selected` | Nothing implicit is used. Pass `--kubeconfig`, export `KUBECONFIG`, or create the lab cluster. |
| `cluster ... is not onboarded for benchmarking` | Run `./bench setup` against this cluster. If you already did, your kubeconfig points somewhere you did not expect: the namespace records the ID of the cluster it was onboarded on, and a different cluster with the same namespace does not match. |
| `Modes A/B need host access, which is off by default` | Modes A/B need `./bench setup host-modes`. It grants a privileged SCC to one service account; read [execution-modes.md](execution-modes.md) first. |

## GPU Operator

| Symptom | Cause and fix |
| --- | --- |
| Node has no `nvidia.com/gpu` allocatable | `./bench operators status`. Usually the driver pod is still building (5 to 10 minutes on first install) or NFD has not labelled the node yet (`feature.node.kubernetes.io/pci-10de.present`). |
| Driver pod in `CrashLoopBackOff` on Blackwell | Blackwell needs the open kernel modules; check `kernelModuleType` (default `auto` selects them for R570 and newer). |
| Driver pod fails on OpenShift 5.0 | Fresh 5.0 installs run RHCOS 10; the default RHEL 9 driver image does not work there (see research.md section 1). |
| Install waits on a CSV forever | The InstallPlan is manual by design. `./bench operators install` approves exactly the CSV it chose; a pending plan for another CSV is left for you to inspect. |

## Runs

| Symptom | Cause and fix |
| --- | --- |
| `refusing to run: the target GPUs are in use` or `something outside Kubernetes is using the GPUs` | Another pod holds GPUs, or `nvidia-smi` shows compute processes. Wait, or pick another node. The tool never evicts anything. |
| Pod stays `Pending` for 3 minutes, then the run fails | Usually not enough free GPUs (`--gpus` lower), a taint without toleration, or memory for HPL-MxP (it requests host memory sized to the problem). See `pod-describe.txt`. |
| `ErrImagePull` / `ImagePullBackOff` | The cluster cannot pull the image. Push built images to a registry the cluster can reach (`./bench images push`), or mirror them (`./bench bundle push`). `localhost/` names are refused up front. |
| NGC image pull fails in a disconnected site | `nvcr.io` must be mirrored and covered by an `ImageDigestMirrorSet`; the bundle's `images/hpc-benchmarks.oci.tar` is the source. |
| A run sits for many minutes between steps, then continues | The machine running `./bench` slept. Every step is driven from it, so its `oc` calls freeze while the cluster carries on (deadlines included). On macOS, `./bench run`, `smoke` and `aws create/add-gpu/destroy` hold an idle-sleep assertion (`caffeinate -i`), but closing the lid still sleeps the machine. Run long sessions from a bastion or an always-on host. |
| HPL fails with `cudaMalloc ... out of memory` | N is too large for the GPU once HPL's own device memory is counted. Leave `HPL_N` unset, or raise `HPL_DEVICE_RESERVE_GIB`. |
| DCGM `pcie` fails with `running at PCI link width 8X` | The platform links the GPU with fewer lanes than DCGM expects (AWS g6). Confirm the width is by design, then pass `--set 'DCGM_PARAMS=pcie.h2d_d2h_single_pinned.min_pci_width=8;pcie.h2d_d2h_single_unpinned.min_pci_width=8'` (per sub-test; `pcie.min_pci_width=8` alone is ignored). |
| Run ends `unparsed` | The benchmark exited 0 but the output had an unexpected shape. Read `raw/stdout.log`; if the format changed upstream, the parser in `benchlib/parse.py` needs a fixture from that output. |
| Run ends `timeout` | The wrapper's timeout fired. Raise it with `--set TIMEOUT=<seconds>` only after checking the run was progressing (`raw/telemetry.csv`). |
| NCCL multi-node is slow | Read `raw/stderr.log` for `NET/Socket` vs `NET/IB`: NCCL may have fallen back to TCP. For RDMA, check `RDMA_RESOURCE`, `RDMA_NETWORKS` and `NCCL_IB_HCA`. |
| `mpirun` cannot start daemons (multi-node) | The launcher uses `oc exec` into the worker pods. Check the launcher service account's Role (`pods/exec`) and that the workers are `Running`. |

## Modes A and B

| Symptom | Cause and fix |
| --- | --- |
| `<node> is schedulable` | Cordon it yourself or pass `--cordon` (the tool then uncordons it afterwards). |
| `no usable NVIDIA CDI device` (Mode B) | CDI specs come from the GPU Operator (enabled by default since 25.10). Check `/var/run/cdi` on the node through `oc debug node/<node>`. The tool does not generate specs. |
| Container cannot open `/dev/nvidia*` (Mode B) | SELinux denies device access. `--set PODMAN_LABEL_DISABLE=1` disables label separation for that run and records it as a security deviation. |
| `no libcuda.so.1 on the host or under /run/nvidia/driver` (Mode A) | The driver pod is not running, or the operator layout changed. Mode A depends on an undocumented layout; Mode C is the supported path. |
| Host run leaves files behind after an interruption | `./bench cleanup --node <node>` removes `rgb-*` containers and units and `/var/tmp/rhcos-gpu-bench`. |

## AWS lab

| Symptom | Cause and fix |
| --- | --- |
| `the plan changed since it was shown` | Something that affects billing changed after `aws plan` (config, region, version, price). Run `aws plan` again and approve the new token. |
| Quota check fails for G/VT or P | Request an increase for `L-DB2E81BA` (G and VT) or `L-417A185B` (P) in Service Quotas. g6.12xlarge needs 48 vCPU of headroom. |
| Instance type not offered in the AZ | The lab is single-AZ; choose an AZ that offers the GPU type before `aws plan`. The tool never substitutes another type. |
| GPU nodes disappeared | The GPU deadline (`GPU_MAX_HOURS`) scaled the MachineSet to zero. `./bench aws add-gpu` again (new approval). |
| All instances terminated | The hard TTL fired (`CLUSTER_MAX_HOURS`). The cluster cannot recover; run `./bench aws destroy`. |
| `verify-clean` lists leftovers after destroy | Run `./bench aws destroy` again (it is idempotent while `metadata.json` exists), or delete the listed resources. Check `sweep` against `sweep-before.txt`. |
