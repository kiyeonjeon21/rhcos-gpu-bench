# Validation matrix

What has actually been executed, and where.
A cell says **yes** only when a run happened and its result directory exists; run IDs identify the evidence (result directories are not committed; sanitized copies of some outputs are in `tests/fixtures/outputs/captured-*`).
**not run** means no attempt was made yet; it says nothing about whether it would work.

Last updated: 2026-12-05 (Mode R run on a RHEL 9 L4 server).

## Lab session 2026-12-03

- OpenShift 4.20.46 (RHCOS 9.6, kernel 5.14.0-570.154.1.el9_6), AWS us-east-1, minimal profile (3x m6i.xlarge, 2x m6i.large).
- GPU node: 1x g6.xlarge, one NVIDIA L4 (23034 MiB, PCIe Gen4 x8 as attached by the platform), 4 vCPU, 15 GiB memory.
- NFD 4.20, GPU Operator 26.7.3 (channel `v26.7`), driver 595.91.07 (open kernel modules), CUDA 13.2, DCGM 4.7.0.
- Images: gpu-burn and nccl built here and pushed by digest to the cluster's internal registry; NGC `hpc-benchmarks:26.02.01` by digest.
- Only Mode C ran.
  The session ended when the GPU node's 4-hour deadline scaled it to zero; the user then chose to destroy the cluster instead of adding a new GPU node.
- Toolkit fixes found by this session are committed and unit tested, but those marked "fix not run" below were not executed on a GPU afterwards.

## Lab session 2026-12-05 (Mode R)

- One standalone server, no OpenShift: AWS g6.2xlarge, one NVIDIA L4 (PCIe Gen4 x8), 8 vCPU, 30 GiB memory, us-east-1.
  A g6.xlarge as in the OpenShift session was out of capacity in every zone.
- RHEL 9.6 AMI updated to RHEL 9.9 (kernel 5.14.0-741.29.1.el9_9), SELinux enforcing.
- NVIDIA driver 620.70.10 (`nvidia-open`, open kernel modules, DKMS), CUDA 13.5, NVIDIA Container Toolkit 1.20.2, podman 5.8.2, DCGM 4.8.0, all from NVIDIA's CUDA repository for RHEL 9.
- Payloads from `images/*.oci.tar`: gpu-burn and nccl saved here with skopeo, `hpc-benchmarks:26.02.01` saved on the server with skopeo 1.22.
- Runs as `ec2-user` (gpu-burn, NCCL, HPL rootless) and as root.
- Last, all outbound traffic was blocked at the security group (`curl https://nvcr.io` timed out), every payload cache and podman image was deleted, and preflight, smoke (gpu-burn, NCCL, DCGM r1) and HPL passed from the archives alone.
- Bugs found and fixed (with tests): preflight stopping silently when podman had no CDI spec yet; an empty image digest in `run.json`; skopeo refusing the tag-plus-digest NGC reference (also broke `bundle create`); a podman run starting although SELinux kept the container off the GPUs; the kernel-truncated process name hiding `nvidia-persistenced` and `nv-fabricmanager` from inventory (all modes); RHCOS-only lines in a server's inventory; an empty DCGM version; macOS `._*` files read as GPU profiles.

## Benchmarks by mode

Columns:

- **Implemented**: code, profile and parser exist.
- **Static**: unit tests, rendered-manifest schema validation (kubeconform), shellcheck and CLI tests pass (`scripts/dev/check.sh`).
- **L4 (AWS g6)**: what ran on the lab's 1x L4, under OpenShift (Modes A-C) or on a RHEL server (Mode R), with its outcome.
- **A100**, **B300**: ran on that hardware.
- **Unsupported**: not offered, with the reason.
- **Blocked**: cannot be tested here, with what is missing.

| Benchmark / mode | Implemented | Static | L4 (AWS g6) | A100 | B300 | Unsupported | Blocked |
| --- | --- | --- | --- | --- | --- | --- | --- |
| gpu-burn, Mode C | yes | yes | **passed**: smoke 30 s (11,472 Gflop/s FP32) and sustained 600 s (9,987 Gflop/s, max 83 °C, avg 70 W, software power cap in 608 of 630 samples, 0 Xid) | not run | not run | | A100/B300: no hardware |
| gpu-burn FP64 / tensor, Mode C | yes | yes | not run (stopped to save GPU time) | not run | not run | | A100/B300: no hardware |
| gpu-burn, Mode B | yes | yes | not run | not run | not run | | A100/B300: no hardware |
| gpu-burn, Mode A | yes | yes | not run | not run | not run | | A100/B300: no hardware |
| nccl single node, Mode C | yes | yes | **passed**: smoke on 1 GPU (algorithm bandwidth 206.81 GB/s; bus bandwidth is 0 by definition with one rank). Full profile not run | not run | not run | | multi-GPU bandwidth needs a multi-GPU node |
| nccl single node, Mode B | yes | yes | not run | not run | not run | | A100/B300: no hardware |
| nccl single node, Mode A | yes | yes | not run | not run | not run | | A100/B300: no hardware |
| nccl multi-node TCP, Mode C | yes | yes | not run | not run | not run | | needs two GPU nodes |
| nccl multi-node RDMA, Mode C | yes | yes | not run | not run | not run | | needs InfiniBand/RoCE and the NVIDIA Network Operator |
| nccl multi-node EFA, Mode C | yes (manifests) | yes | not run | n/a | n/a | no supported EFA stack on RHCOS | not executed by decision |
| hpl native FP64, Mode C | yes | yes | **passed**: smoke N=16384 (393.3 Gflop/s, residual check passed) after fixing the input path. Full: **failed** at N=48128 (`cudaMalloc` out of memory); fix (device memory reserve, N=39936 on L4) not run | not run | not run | | A100/B300: no hardware |
| hpl native FP64, Mode B | yes | yes | not run | not run | not run | | A100/B300: no hardware |
| hpl, Mode A | no | n/a | n/a | n/a | n/a | NVIDIA ships HPL only inside the NGC image | |
| hpl FP64 emulated, Mode C | yes | yes | n/a | n/a | not run | emulation is documented for Blackwell only | B300: no hardware |
| hpl-mxp, Mode C | yes | yes | **passed**: smoke N=16384 (4,299.8 Gflop/s, residual check passed after 3 refinement iterations). Full: **not scheduled** (requested 24Gi host memory, node had 9.6 GiB free); fix (size N by free node memory, N=28672) not run | not run | not run | | A100/B300: no hardware |
| hpl-mxp, Mode B | yes | yes | not run | not run | not run | | A100/B300: no hardware |
| dcgm r1, Mode C | yes | yes | **passed** (software 1/1) | not run | not run | | A100/B300: no hardware |
| dcgm r2/r3, Mode C | yes | yes | **failed on one test**: r2 2/3 and r3 6/7 (memory, diagnostic, targeted stress and power passed; nvbandwidth skipped); `pcie` failed because the L4 links at x8 and DCGM expects x16 (13.2 GB/s each way). The width override was later run in Mode R only | not run | not run | | A100/B300: no hardware |
| dcgm r4, Mode C | yes | yes | not run | not run | not run | | A100/B300: no hardware |
| dcgm, Mode B | yes | yes | not run | not run | not run | | |
| dcgm, Mode A | no | n/a | n/a | n/a | n/a | would require installing DCGM on RHCOS | |
| vdbench PVC, Mode C | yes | yes | not run | n/a | n/a | | needs a Vdbench archive from Oracle |
| vdbench host-dir, Modes A/B | yes | yes | not run | n/a | n/a | | needs a Vdbench archive and a dedicated disk |
| gpu-burn, Mode R (RHEL server) | yes | yes | **passed**: smoke 11,799 and 11,816 Gflop/s (Mode C: 11,472); sustained 600 s 10,012 Gflop/s (Mode C: 9,987, +0.25%), max 83 °C, avg 70.7 W, 0 Xid | not run | not run | | A100/B300: no hardware |
| nccl single server, Mode R | yes | yes | **passed**: smoke on 1 GPU, 210.44 GB/s algorithm bandwidth (Mode C: 206.81). Full profile not run | not run | not run | | multi-GPU bandwidth needs a multi-GPU server |
| hpl / hpl-mxp, Mode R (podman + CDI) | yes | yes | **passed**: hpl smoke N=16384 391.9 Gflop/s as root and 389.5 rootless (Mode C: 393.3); hpl-mxp smoke 6,304 Gflop/s (Mode C: 4,300; the smoke is sub-second, the gap is in the first panel, and the residuals match bit for bit, so this is warm-up, not a platform difference). First attempt **failed** under SELinux (container could not open the GPU); fixed by `container_use_devices` or `PODMAN_LABEL_DISABLE=1`, both run. Full profiles not run | not run | not run | | A100/B300: no hardware |
| dcgm, Mode R (host DCGM) | yes | yes | **passed** r1 1/1. r2 2/3 and r3 7/8 **failed** on `pcie` (x8 link) as in Mode C; `pcie.min_pci_width=8` was ignored by DCGM 4.8.0 (same failures); with `DCGM_PARAMS=pcie.h2d_d2h_single_pinned.min_pci_width=8;pcie.h2d_d2h_single_unpinned.min_pci_width=8` r2 3/3 and r3 8/8 **passed** | not run | not run | | A100/B300: no hardware |
| vdbench host-dir, Mode R | yes | yes | not run | n/a | n/a | | needs a Vdbench archive and a dedicated disk |

Every Mode C pod above was admitted under `restricted-v2` with no extra service account privileges.

Run IDs (all on node `ip-10-0-20-170`, Mode C):

| Run ID | Profile | Status |
| --- | --- | --- |
| 20261203T175219Z-gpu-burn-job | gpu-burn-smoke | passed |
| 20261203T175414Z-nccl-job | nccl-smoke | passed |
| 20261203T175513Z-dcgm-job | dcgm-r1 | passed |
| 20261203T175951Z-gpu-burn-job | gpu-burn | passed |
| 20261203T184041Z-hpl-job | hpl-smoke | failed (input path bug, fixed) |
| 20261203T191233Z-hpl-mxp-job | hpl-mxp-smoke | passed |
| 20261203T191332Z-dcgm-job | dcgm-r2 | failed (pcie x8) |
| 20261203T191639Z-hpl-job | hpl | failed (input path bug, fixed) |
| 20261203T191928Z-hpl-mxp-job | hpl-mxp | error (unschedulable: host memory) |
| 20261203T193737Z-dcgm-job | dcgm-r3 | failed (pcie x8) |
| 20261203T201702Z-hpl-job | hpl-smoke | passed |
| 20261203T202059Z-hpl-job | hpl | failed (GPU out of memory) |

Run IDs (all on server `ip-172-30-2-61`, Mode R):

| Run ID | Profile | User | Status |
| --- | --- | --- | --- |
| 20261204T153704Z-gpu-burn-rhel | gpu-burn-smoke | ec2-user | passed |
| 20261204T153814Z-nccl-rhel | nccl-smoke | ec2-user | passed |
| 20261204T154024Z-gpu-burn-rhel | gpu-burn-smoke | root | passed |
| 20261204T154140Z-gpu-burn-rhel | gpu-burn | root | passed |
| 20261204T155526Z-dcgm-rhel | dcgm-r1 | root | passed |
| 20261204T155548Z-dcgm-rhel | dcgm-r2 | root | failed (pcie x8) |
| 20261204T155608Z-dcgm-rhel | dcgm-r3 | root | failed (pcie x8) |
| 20261204T160223Z-dcgm-rhel | dcgm-r2, `pcie.min_pci_width=8` | root | failed (override ignored) |
| 20261204T160243Z-dcgm-rhel | dcgm-r3, `pcie.min_pci_width=8` | root | failed (override ignored) |
| 20261204T160944Z-dcgm-rhel | dcgm-r2, per-sub-test width 8 | root | passed |
| 20261204T161004Z-dcgm-rhel | dcgm-r3, per-sub-test width 8 | root | passed |
| 20261204T161611Z-hpl-rhel | hpl-smoke | ec2-user | failed (SELinux kept the container off the GPU; now refused before start) |
| 20261204T162018Z-hpl-rhel | hpl-smoke, `PODMAN_LABEL_DISABLE=1` | ec2-user | passed |
| 20261204T162349Z-hpl-rhel | hpl-smoke, `container_use_devices` on | root | passed |
| 20261204T162849Z-hpl-mxp-rhel | hpl-mxp-smoke | root | passed |
| 20261204T163218Z-gpu-burn-rhel | gpu-burn-smoke, no outbound network | root | passed |
| 20261204T163327Z-nccl-rhel | nccl-smoke, no outbound network | root | passed |
| 20261204T163338Z-dcgm-rhel | dcgm-r1, no outbound network | root | passed |
| 20261204T163354Z-hpl-rhel | hpl-smoke, no outbound network | root | passed (391.7 Gflop/s) |

## Toolkit functions

| Function | Implemented | Static | Executed | Notes |
| --- | --- | --- | --- | --- |
| `preflight` (local) | yes | yes | yes, on macOS | |
| `aws plan` pricing | yes | yes | yes, Price List API, us-east-1 | figures in [safety-cost.md](safety-cost.md) |
| `aws create` | yes | yes | yes, 4.20.46 minimal | |
| AWS hard TTL (EventBridge Scheduler + Lambda) | yes | yes | armed; termination permission verified with an EC2 dry run | did not fire (the cluster was destroyed first) |
| `aws add-gpu` and the GPU deadline | yes | yes | yes | the in-cluster deadline scaled the GPU MachineSet to 0 on time while the driving laptop was asleep |
| `aws destroy`, `verify-clean`, `sweep` | yes | yes | yes | see "Teardown" below |
| `setup` (onboarding) | yes | yes | yes, no features | `host-modes`, `privileged-diag`, `rdma` not run |
| `operators install` | yes | yes | yes, NFD and GPU Operator 26.7.3 | |
| `inventory` | yes | yes | yes | three parsing bugs found and fixed |
| `smoke` | yes | yes | yes | first real use found a missing function; fixed |
| GPU-idle gate | yes | yes | yes | refused a run while the previous benchmark pod was still terminating |
| Interrupt cleanup | yes | yes | yes | Ctrl-C during a run deleted its Job and ConfigMap |
| `report` | yes | yes | yes, 12 real runs | |
| `compare` | yes | yes | yes, Mode C runs of 2026-12-03 against Mode R runs of 2026-12-05 | |
| `export` | yes | yes | yes, 3 real runs | found and fixed one leak (the short host name in run IDs) and one false redaction |
| `bundle create`, `verify`, `push` | yes | yes | not run | the NGC image save it performs (`skopeo copy` of the digest-only reference, `--override-arch amd64`) ran on the Mode R server |
| Payload from an OCI archive (`oci-extract`, Mode R) | yes | yes | yes, on the gpu-burn and nccl images saved by skopeo 1.24, here and on the RHEL server | the unpacked payload matched `docker cp` of the same images file for file (content, modes, symlinks), and its binaries ran on the server |
| NGC image from an OCI archive (Mode R, `podman pull oci-archive:`) | yes | yes | yes, `hpc-benchmarks:26.02.01`, with no outbound network | |
| `inventory --mode rhel`, `preflight --mode rhel` | yes | yes | yes, RHEL 9.9 L4 server | three summary defects fixed (see the session above) |
| NVSwitch fabric check (Mode R preflight and runs) | yes | yes | no NVSwitch system available | states and statuses from NVIDIA documentation; XML element names not yet seen on real hardware |
| `images build`, `push` (internal registry) | yes | yes | yes, gpu-burn and nccl | push with a certificate kubeconfig needed a fix |
| Image build: vdbench | yes | yes | not run | needs the archive |

## Teardown

`./bench aws destroy` of the lab cluster on 2026-12-04, about 8 hours after create; estimated spend $13.55 at list prices (cost ledger).

- `openshift-install destroy cluster` succeeded; the schedule, Lambda function and both IAM roles of the hard TTL were deleted.
- `verify-clean` then found two leftover IAM policies of the watchdog: IAM refuses to delete a policy with non-default versions, and re-arming had added versions.
  Disarm now deletes those versions first and reports failures; run on the real leftovers, it deleted both, and `verify-clean` reported nothing left.
- The region sweep matched the baseline taken before create (resources that predate the lab only).
  Destroy now does that comparison itself (`aws-sweep --baseline`) instead of asking for it.

## Hardware coverage

| GPU | Status |
| --- | --- |
| L4 (AWS g6) | 1x L4, Mode C (OpenShift) and Mode R (RHEL server), see above; 4x L4 not run |
| A100 | not tested; no hardware available |
| H100, H200, L40S, A10G, T4, RTX PRO 6000 | not tested; profiles from documentation only |
| B200, B300 | not tested; no hardware available. B300 support is claimed for nothing until it is run on B300. |
