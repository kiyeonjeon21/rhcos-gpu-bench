# Research: running GPU benchmarks on RHCOS / OpenShift

Status as of 2026-12-04.
This file records what the design rests on, where each fact comes from, and how sure we are.
Re-check the version-sensitive items before relying on them; dates and versions move quickly.

Labels:

- **[confirmed]**: read on the primary source (vendor documentation, upstream source code, or the artifact itself).
- **[verified here]**: checked by running something in this repository (image inspection, API call, build).
- **[secondary]**: search-result text or a third-party site, because the primary page could not be read (several docs.redhat.com and Oracle pages return HTTP 403 to automated fetches).
- **[inferred]**: our own reasoning, not stated by any source.

## Summary

Mode C (benchmarks as OpenShift Jobs) is the only clearly supported way to run GPU benchmarks on RHCOS.
Modes A (host binaries) and B (Podman on the node) work by depending on how the GPU Operator lays out files on the host, which neither NVIDIA nor Red Hat documents as an interface.
They are implemented as experimental modes for comparison, never as the recommended path.
NVIDIA's support matrix lists no Blackwell GPU for OpenShift on AWS, so B200/B300 results from AWS would be outside support; real B300 validation belongs on on-prem hardware.
Multi-node NCCL over AWS EFA has no supported stack on RHCOS.

## 1. GPU Operator on OpenShift

- `gpu-operator-certified` 26.7.3 was published 2026-11-19 for OCP 4.18 through 4.22 and 5.0, in channels `v26.7` and `stable` [confirmed: [Red Hat catalog API](https://catalog.redhat.com/api/containers/v1/operators/bundles?filter=package==gpu-operator-certified)].
- 26.7.x is supported, 26.3.x deprecated, 25.10.x and older end of support [confirmed: [platform support](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/platform-support.html)].
- The OpenShift console's default channel is still `v26.3` while the latest is `v26.7` [confirmed: [install guide](https://docs.nvidia.com/datacenter/cloud-native/openshift/latest/install-gpu-ocp.html)].
  The toolkit therefore picks the newest `vNN.N` channel instead of the package default (`benchlib/kube.py: pick_channel`).
  On the OCP 4.20.46 lab on 2026-12-03 the catalog's `defaultChannel` was already `v26.7` (26.7.3), so both choices agree there [verified here: `oc get packagemanifest gpu-operator-certified`].
- Driver branches: R580 LTSB (EOL June 2028), R595 Production (March 2027), R620 LTSB (September 2029), all CUDA 13 [confirmed: [supported drivers](https://docs.nvidia.com/datacenter/tesla/drivers/supported-drivers-and-cuda-toolkit-versions.html)].
- 26.7.3 ships NVIDIA Container Toolkit 1.20.2 and DCGM 4.7.0 [confirmed: [release notes](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/release-notes.html)].
- B200 needs GPU Operator 25.3.0 or later and driver 570.133.20 or later [confirmed: release notes].
- B300 needs GPU Operator 25.10.0 or later (default driver 580.95.05) [confirmed: release notes, [580.95.05 notes](https://docs.nvidia.com/datacenter/tesla/tesla-release-notes-580-95-05/index.html)].
  With 25.10.x out of support, the practical minimum is 26.7.x.
- Blackwell requires the open kernel modules: "Blackwell and later are only supported by the open kernel modules" [confirmed: [kernel_open README](https://download.nvidia.com/XFree86/Linux-x86_64/595.84/README/kernel_open.html)].
  Since operator 25.3.0, `kernelModuleType: auto` selects open modules for R570 and newer.
- OpenShift 5.0 fresh installs run RHCOS 10, where the default RHEL 9 driver image fails; a `-rhel10` driver image is the workaround [confirmed: [known issues](https://docs.nvidia.com/datacenter/cloud-native/openshift/latest/known-issues.html)].

Confidence: high.
Open: the exact default/recommended driver per 26.7.x patch release (the published table is ambiguous).

## 2. OpenShift 4.18

- GA 2025-02-25; maintenance ended 2026-08-25; now in EUS Term 1 until 2027-02-25 [confirmed: [RHBA-2026:29706](https://access.redhat.com/errata/RHBA-2026:29706), [RHBA-2026:102649](https://access.redhat.com/errata/RHBA-2026:102649)].
- RHCOS 4.18 is based on RHEL 9.4, kernel 5.14.0-427.x.el9_4 [confirmed: [RHCOS versions](https://access.redhat.com/articles/6907891)].
- The `stable-4.18` channel on mirror.openshift.com pointed to 4.18.56 when the toolkit pinned its default [verified here: `./bench tools fetch` downloaded and checksum-verified 4.18.56].
  A third-party site listed 4.18.60 as the newest z-stream; set `OCP_VERSION` explicitly when a newer one is published.
- The installer's tested AWS instance list for 4.18 contains no GPU families [confirmed: [tested_instance_types_x86_64.md](https://raw.githubusercontent.com/openshift/installer/release-4.18/docs/user/aws/tested_instance_types_x86_64.md)].
  GPU nodes are added after install through a MachineSet, which is how NVIDIA documents it.

### 4.20 for the AWS lab

- The AWS lab uses 4.20 instead of 4.18: 4.18's maintenance phase ended on 2026-08-25 and its EUS Term 1 ends on 2027-02-25, while 4.20 is a newer even-numbered (EUS) release on the same RHEL 9 based RHCOS, certified for GPU Operator 26.7.x.
- `stable-4.20` on mirror.openshift.com pointed to 4.20.46 (created 2026-11-05) on 2026-12-04 [verified here].
- 4.20 maintenance support runs to 2027-04-21 [secondary: endoflife.date]; its EUS end date was not checked.
- With driver 595.91.07 (CUDA 13.2), `nvidia-smi` inside the DCGM 4.7.0 image reported CUDA 13.3 while the other images reported 13.2 [verified here]; the report's CUDA column is therefore what each container saw, not a property of the node. Cause not investigated (a CUDA forward-compatibility library in that image would explain it) [inferred].
- RHCOS for 4.20.46 is `9.6.20261104-0`, based on RHEL 9.6 with kernel 5.14.0-570.154.1.el9_6, CRI-O 1.33.13 [verified here: `./bench inventory`].
  Its `/etc/os-release` has no `RHEL_VERSION`; the toolkit reads `REDHAT_SUPPORT_PRODUCT_VERSION` instead.
- Nothing in the toolkit depends on 4.18 specifically; on-prem 4.18 clusters are supported targets.

## 3. How the driver reaches the host (Mode A)

- The driver DaemonSet is privileged and mounts `/run/nvidia` with bidirectional propagation [confirmed: [operator asset](https://raw.githubusercontent.com/NVIDIA/gpu-operator/main/assets/state-driver/0500_daemonset.yaml)].
- The driver container runs `mount --rbind / ${RUN_DIR}/driver`, so its root filesystem (nvidia-smi, libcuda, libnvidia-ml) appears on the host at `/run/nvidia/driver` [confirmed: [driver container script](https://raw.githubusercontent.com/NVIDIA/gpu-driver-container/main/rhel9/nvidia-driver)].
- The toolkit and validator use `driverInstallDir=/run/nvidia/driver` and `chroot` into it [confirmed: [toolkit asset](https://raw.githubusercontent.com/NVIDIA/gpu-operator/main/assets/state-container-toolkit/0500_daemonset.yaml), [issue 569](https://github.com/NVIDIA/gpu-operator/issues/569)].
- NVIDIA's guidance is to run `nvidia-smi` inside the driver container (`oc exec ... -c nvidia-driver-ctr -- nvidia-smi`) [confirmed: [troubleshooting](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/troubleshooting.html)].
  The toolkit does exactly that for inventory, the GPU-idle check and GPU facts.
- No NVIDIA or Red Hat statement supports using the driver from the host.
- SSH to RHCOS nodes is discouraged and marks the node `machineconfiguration.openshift.io/ssh=accessed`; `oc debug node` is the preferred route [secondary: [bug 1679782](https://bugzilla.redhat.com/show_bug.cgi?id=1679782)].
  The toolkit's default host transport is therefore a debug-style pod, and SSH is opt-in (`--via ssh`).

Consequences for the design [inferred]:

- Mode A loads `libcuda.so.1` from the driver root mount, so it only works while the driver pod runs; the toolkit probes for it and refuses otherwise.
- Binaries must be self-contained (RHCOS has no toolchain, and installing packages is a host modification), so each image ships a payload with its own CUDA runtime, NCCL and MPI.
- The glibc of the UBI 9 build images matches RHEL 9.4; this breaks on RHCOS 10 / OCP 5.0.

Observed on the lab (OCP 4.20.46, GPU Operator 26.7.3, driver 595.91.07): `/run/nvidia/driver/usr/lib64/libcuda.so.1` and `/run/nvidia/driver/usr/bin/nvidia-smi` [verified here: `./bench inventory`].
The kernel modules were the open ones (`kernelModuleType: auto`) on an L4.

## 4. CDI and Podman on the node (Mode B)

- CDI is on by default since GPU Operator 25.10.0, for new installs and upgrades, with CRI-O [confirmed: [CDI](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/cdi.html)].
- Spec directory `/var/run/cdi`; device kinds `k8s.device-plugin.nvidia.com/gpu=<UUID>` (file `k8s.device-plugin.nvidia.com-gpu.json`) and `management.nvidia.com/gpu=all`.
  The operator does not write the `nvidia.com/gpu` kind that most Podman examples use [confirmed: CDI page and toolkit DaemonSet].
- Podman 4.1 and later accept CDI device names; NVIDIA's example adds `--security-opt=label=disable` [confirmed: [toolkit CDI support](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/cdi-support.html)].
- Red Hat's Podman guide for AI Inference Server sets the SELinux boolean `container_use_devices` and also uses `label=disable` [confirmed: [RHAIIS guide](https://docs.redhat.com/en/documentation/red_hat_ai_inference_server/3.2/html/getting_started/inference-rhaiis-with-podman-nvidia-cuda_getting-started)].
- A container-selinux bug that blocked GPU mmap was fixed in 2.218.0 [confirmed: [bug 2214569](https://bugzilla.redhat.com/show_bug.cgi?id=2214569)].
- No official guidance exists for Podman GPU containers on an OpenShift node.

Design consequences:

- Mode B reads the CDI specs on the node and uses the device plugin's per-UUID names, falling back to `management.nvidia.com/gpu=all` only when the run uses every GPU (`benchlib/kube.py: pick_cdi_devices`).
- It never generates CDI specs, changes SELinux booleans or disables labels by default.
  `PODMAN_LABEL_DISABLE=1` exists as an explicit, recorded deviation for when SELinux denies device access.
- Kubernetes does not see Podman's GPU use, so the node must be cordoned and idle first.

Observed on the lab (RHCOS 9.6 for OCP 4.20.46): Podman 5.4.0, SELinux Enforcing, `container_use_devices` off, and both CDI kinds above present in `/var/run/cdi` [verified here: `./bench inventory`].
Open: whether `label=disable` is avoidable (answered only by a Mode B run).

## 5. Security context constraints

- `restricted-v2` drops all capabilities and allows only `NET_BIND_SERVICE` to be added [secondary: [managing SCCs](https://docs.redhat.com/ko/documentation/openshift_container_platform/4.18/html/authentication_and_authorization/managing-pod-security-policies)].
- NVIDIA's OpenShift sample GPU pod needs no special security context [confirmed: install guide], so single-node benchmarks run under `restricted-v2` [verified here: gpu-burn, NCCL and DCGM r1 pods on the OCP 4.20.46 lab were admitted under `restricted-v2`, recorded as `admitted_scc` in `run.json`].
- GPUDirect RDMA test pods add `IPC_LOCK` and request `rdma/rdma_shared_device_*` [secondary: [Network Operator quick start](https://docs.nvidia.com/networking/display/kubernetes2641/quick-start/ipoib-rdma-shared.html)].
  The toolkit's `rhcos-gpu-bench-rdma` SCC is `restricted-v2` plus `IPC_LOCK`, granted only to one service account.
- AWS EFA pods also need `hugepages-2Mi` [confirmed: [EKS EFA](https://docs.aws.amazon.com/eks/latest/userguide/device-management-efa.html)].
- The operator's own DCGM containers run privileged [confirmed: operator assets `state-dcgm`, `state-dcgm-exporter`].
  DCGM diagnostics run unprivileged by default here; `DCGM_PRIVILEGED=1` with `./bench setup privileged-diag` is the explicit escalation.

## 6. DCGM diagnostics and telemetry

Run levels with Hopper durations [confirmed: [DCGM diagnostics](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/dcgm-diagnostics.html)]:

| Level | Adds | 4-GPU | 8-GPU |
| --- | --- | --- | --- |
| r1 | Software | under 2.5 s | - |
| r2 | PCIe/NVLink, memory, memory bandwidth | under 2.5 min | under 10.5 min |
| r3 | diagnostic, targeted stress/power, NVBandwidth, NCCL | under 10 min | under 35 min |
| r4 | Memtest, Pulse | under 45 min | under 2.25 h |

- The Software test fails when other processes use the GPUs or page retirements / row remaps are pending.
- Since DCGM 4.6.0, `-p generic_mode=True` lets r3/r4 run on SKUs without calibration data.
- The toolkit treats r3 and r4 as sustained load that needs `--approve-load`.
- dcgm-exporter metric names were renamed in recent versions (for example `DCGM_FI_DEV_GPU_TEMP_CELSIUS`) [confirmed: [default-counters.csv](https://raw.githubusercontent.com/NVIDIA/dcgm-exporter/main/etc/default-counters.csv)].
  The toolkit samples telemetry with `nvidia-smi --query-gpu` inside each run instead, negotiating the field names the installed driver accepts, so results do not depend on the exporter's version or configuration.

## 7. NVIDIA HPC Benchmarks (HPL, HPL-MxP)

- Latest tag 26.02.01; contains HPL, HPL-MxP, HPCG, STREAM; supports sm80, sm90, sm100/sm103; B300 support in 26.02 and Ozaki-II emulation for B300 in 26.02.01 [confirmed: [NGC](https://catalog.ngc.nvidia.com/orgs/nvidia/containers/hpc-benchmarks), [release notes](https://docs.nvidia.com/nvidia-hpc-benchmarks/release_notes.html)].
- Pinned as `nvcr.io/nvidia/hpc-benchmarks:26.02.01@sha256:848d0dede0058d7fd5aff6a25d4282412090a72a7d6b524ac3aba781331524e7`; anonymous pull works [verified here].
- Image facts [verified here, by inspecting the pinned image]:
  - `/workspace/hpl.sh` accepts `--dat`, `--gpu-affinity`, `--cpu-affinity`, `--mem-affinity`, `--ucx-affinity`, `--ucx-tls`, `--cuda-compat`, `--no-multinode`, `--exec-name`.
    `--no-multinode` sets `NVSHMEM_REMOTE_TRANSPORT=none`; the toolkit adds it to single-node runs.
  - `/workspace/hpl-mxp.sh` requires `--gpu-affinity`, `--n`, `--nb`, `--nprow`, `--npcol`, `--nporder`.
  - `xhpl` reads `HPL_EMULATE_DOUBLE_PRECISION`, `HPL_DOUBLE_PRECISION_EMULATION_MANTISSA_BIT_COUNT` and `HPL_DOUBLE_PRECISION_EMULATION_NUM_MODULI`.
  - Sample HPL.dat files use NB 1024 for native FP64 (all generations) and NB 4096 for FP64 emulation; the HPL-MxP Slurm samples use `--nb 2048` (FP16) and 4096 (FP8). These are the toolkit's defaults.
  - Output header: `T/V  N  NB  P  Q  Time  Gflops (   per GPU)`; HPL-MxP prints `GFLOPS = ..., per GPU = ...` and `LU GFLOPS = ...` with ANSI colour codes.
  - Open MPI 4.1.9 at `/usr/local/mpi/bin/mpirun`; the scripts run as an arbitrary non-root UID (they only need a writable `HOME`).
  - Default user is root; the image has no entrypoint.
- FP64 emulation: `HPL_EMULATE_DOUBLE_PRECISION=1` (Ozaki-I) or `2` (Ozaki-II, wants P >= Q), Blackwell only [confirmed: [HPL benchmark docs](https://docs.nvidia.com/nvidia-hpc-benchmarks/HPL_benchmark.html)].
  Emulated results are always reported under their own result class and never mixed with native FP64.
- License: the NVIDIA Software License Agreement and Product-Specific Terms for AI Products govern the image (`/workspace/license.txt`) [verified here].
  Mirroring to a private internal registry matches NVIDIA's own air-gap guidance [inferred]; the image is never rebuilt or republished.
- T4 (sm75) cannot run it; L4 (sm89) and A10G (sm86) can run the sm80 binaries [inferred; L4 to be confirmed on AWS].

## 8. NCCL tests and multi-node networking

- nccl-tests is BSD-3-Clause, builds with `MPI=1`, and publishes no release tags [confirmed: [repository](https://github.com/NVIDIA/nccl-tests)].
  The toolkit pins commit `826b3e67e00e479cba37196806a5e310bf1adb20`.
- Result rows are `size count type redop root` followed by out-of-place and in-place `time algbw busbw #wrong`, with optional timestamp and tuning columns after them; `#wrong` reads `N/A` when checking is off [verified here: `src/util.cu` at the pinned commit].
- The Kubeflow MPI Operator (v0.8.2) is current, but nothing official covers either it or plain `mpirun` pods on OpenShift [confirmed: [releases](https://github.com/kubeflow/mpi-operator/releases)].
  The toolkit launches MPI daemons through `oc exec` from a launcher pod (`OMPI_MCA_plm_rsh_agent`), which needs no sshd, no operator and no extra privileges.
- AWS EFA on OpenShift: machine sets support `networkInterfaceType: EFA` [secondary], but there is no Red Hat or AWS supported EFA device plugin or software stack for RHCOS.
  The only option found is the early-stage community [ocp-efa-operator](https://github.com/foundation-model-stack/ocp-efa-operator).
  The EFA profile is implemented and statically validated only, and marked unsupported.
- On-prem RDMA: NVIDIA Network Operator 26.10.0 supports OCP 4.17 to 4.22, ConnectX-6/7/8/9 and BlueField-3, with the DOCA-OFED driver container [confirmed: [platform support](https://docs.nvidia.com/networking/display/kubernetes26100/platform-support.html)].
  GPUDirect RDMA needs GPU Operator 25.3 or later and DMA-BUF.

## 9. gpu-burn

- BSD-2-Clause; options `-m X|N%`, `-d`, `-tc`, `-l`, `-i N`, `-c FILE`, `-stts T`, then the duration [confirmed: [source](https://github.com/wilicc/gpu-burn)].
- Pinned commit `0d19c94dcb2e9b6858b7586a4c327674cd67113b`, tarball sha256 `58a6f4673af294cf98ada99bc0860632182afde862718b05b0e0b7ba3b2bdad7` [verified here].
- Progress lines are separated by carriage returns, error counters reset at every "Summary at" (each 10 % of the run), and the final verdict is `GPU n: OK|FAULTY` [verified here: `gpu_burn-drv.cpp` at the pinned commit].
- Built with CUDA 12.9 for compute capabilities 7.5, 8.0, 8.6, 8.9, 9.0, 10.0, 10.3, 12.0 plus PTX [verified here: image build].
- One forum report links gpu_burn to Xid 120/154 on an RTX PRO 6000 Blackwell, most likely hardware or driver [secondary: [forum](https://forums.developer.nvidia.com/t/rtx-pro-6000-backwell-card-crash/366447)].

## 10. Oracle Vdbench

- Oracle's download page lists 5.04.07 [secondary; the page returns 403 to automated fetches].
- The license could not be confirmed; the current download is behind an Oracle account click-through.
- The toolkit assumes redistribution is not allowed: the image is built only from an archive the user downloads, and the offline bundle excludes it unless the user asks (`INCLUDE_VDBENCH=1`).
- Java: the image builds a jlink'd Java 17 runtime; community guides use Java 8 [secondary: [Lustre wiki](https://wiki.lustre.org/VDBench)]. To be confirmed with a real archive.

Confidence: low; open the Oracle page manually before distributing anything.

## 11. AWS

Prices below come from the AWS Price List API through `./bench aws plan` [verified here, us-east-1, 2026-12-03]:

| Item | On-demand |
| --- | --- |
| Minimal cluster (3x m6i.xlarge, 2x m6i.large, 1 NAT, 2 NLB, 1 CLB, IPv4, gp3) | $0.9638/h |
| g6.xlarge (1x L4) | $0.8048/h |
| g6.12xlarge (4x L4) | $4.6016/h |

Other facts:

- Quotas: `L-DB2E81BA` running on-demand G and VT (vCPU), `L-417A185B` P, `L-1216C47A` standard [secondary: AWS docs].
  g6.12xlarge needs 48 G/VT vCPU of headroom.
- P6-B300 is Capacity Block / Savings Plan only at launch [confirmed: [announcement](https://aws.amazon.com/about-aws/whats-new/2025/11/amazon-ec2-p6-b300-instances-nvidia-blackwell-ultra-gpus-available)]; Capacity Blocks do not support placement groups [confirmed: [Capacity Blocks](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-capacity-blocks.html)].
- NVIDIA supports OpenShift on AWS for T4, V100, L4, L40S, A10, A100, H100, H200; no Blackwell [confirmed: platform support].
- The NLB price lookup must exclude the trust-store SKU (`TS-LoadBalancerUsage`, $0.005/h), which an unfiltered query returns first [verified here].

## 12. Standalone RHCOS

RHCOS is supported only as part of OpenShift [secondary: [RHCOS architecture](https://docs.redhat.com/en/documentation/openshift_container_platform/4.1/html/architecture/architecture-rhcos)].
There is no supported standalone path, and the toolkit does not implement one.
Within a cluster, RHCOS image layering and Red Hat's precompiled driver images are the supported ways to change what runs on the host [confirmed: [layering blog](https://www.redhat.com/en/blog/loading-kernel-modules-to-openshift-nodes-using-coreos-layering), [precompiled drivers](https://docs.nvidia.com/datacenter/cloud-native/openshift/latest/gpu-operator-with-precompiled-drivers.html)].

## 13. Build-time facts

- UBI 9 repositories provide gcc-c++, make, git, java-17/21, libibverbs and rdma-core-devel, but not openmpi, hwloc or the `rdma-core` runtime package; `libibverbs` carries the providers [verified here: image builds].
- NCCL 2.32 is licensed mostly under Apache-2.0, with some parts keeping their original BSD license; nccl-tests is BSD-3-Clause [verified here: `/usr/share/doc/libnccl/LICENSE.txt` in the build image].
  The CUDA runtime EULA ships as `/usr/share/licenses/cuda-cudart-12-9/LICENSE` in the `cuda:12.9.1-devel-ubi9` image, not as `/usr/local/cuda/EULA.txt` [verified here].
  Both are copied into each payload's `licenses/` directory.
- Open MPI 5.0.11 source sha256 `e668a3c4acd50c41dc204c8a6dd98a611e0f26af89cf677577fa9be8a2698003` matches the value published by open-mpi.org [verified here].
- CUDA 12.9 binaries run on the CUDA 13 drivers that GPU Operator 26.7.x installs (driver backward compatibility) [inferred from CUDA's compatibility policy; to be confirmed on AWS].

## Feasibility verdicts

| Path | Verdict |
| --- | --- |
| Mode C: OpenShift Jobs | Supported. Single-node benchmarks under restricted-v2; RDMA needs IPC_LOCK; privileged DCGM diagnostics are optional. |
| Mode B: Podman on the node | Works by relying on undocumented operator layout. Experimental. Needs host access, cordon, idle GPUs. |
| Mode A: host binaries | Works by relying on undocumented operator layout and RHEL 9 glibc. Experimental. Breaks on RHCOS 10. |
| Multi-node NCCL over TCP | Functional check only (no RDMA); Mode C. |
| Multi-node NCCL over on-prem RDMA | Implemented; needs NVIDIA Network Operator; not tested here. |
| Multi-node NCCL over AWS EFA | Unsupported on RHCOS; profile and manifests only. |
| B300 on AWS | Technically possible, outside NVIDIA's OpenShift-on-AWS support, Capacity Block only. Validate on-prem. |
| Standalone RHCOS | No supported path; not implemented. |
