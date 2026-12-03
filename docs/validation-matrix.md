# Validation matrix

What has actually been executed, and where.
A cell says **yes** only when a run happened and its result directory exists; it links to that evidence once there is some.
**not run** means no attempt was made yet; it says nothing about whether it would work.

Last updated: 2026-12-04, before any cluster run.

Columns:

- **Implemented**: code, profile and parser exist.
- **Static**: unit tests, rendered-manifest schema validation (kubeconform), shellcheck and CLI tests pass (`scripts/dev/check.sh`).
- **GPU-less OCP**: exercised against a real OpenShift cluster without GPUs (onboarding, manifests accepted by the API server, refusals).
- **GPU hardware**: ran to completion on a real GPU under OpenShift.
- **A100**, **B300**: ran on that hardware.
- **Unsupported**: not offered, with the reason.
- **Blocked**: cannot be tested here, with what is missing.

## Benchmarks by mode

| Benchmark / mode | Implemented | Static | GPU-less OCP | GPU hardware | A100 | B300 | Unsupported | Blocked |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| gpu-burn, Mode C | yes | yes | not run | not run | not run | not run | | A100/B300: no hardware |
| gpu-burn, Mode B | yes | yes | n/a | not run | not run | not run | | A100/B300: no hardware |
| gpu-burn, Mode A | yes | yes | n/a | not run | not run | not run | | A100/B300: no hardware |
| nccl single node, Mode C | yes | yes | not run | not run | not run | not run | | A100/B300: no hardware |
| nccl single node, Mode B | yes | yes | n/a | not run | not run | not run | | A100/B300: no hardware |
| nccl single node, Mode A | yes | yes | n/a | not run | not run | not run | | A100/B300: no hardware |
| nccl multi-node TCP, Mode C | yes | yes | not run | not run | not run | not run | | needs two GPU nodes |
| nccl multi-node RDMA, Mode C | yes | yes | not run | not run | not run | not run | | needs InfiniBand/RoCE and the NVIDIA Network Operator |
| nccl multi-node EFA, Mode C | yes (manifests) | yes | not run | not run | n/a | n/a | no supported EFA stack on RHCOS | not executed by decision |
| hpl native FP64, Mode C | yes | yes | not run | not run | not run | not run | | A100/B300: no hardware |
| hpl native FP64, Mode B | yes | yes | n/a | not run | not run | not run | | A100/B300: no hardware |
| hpl, Mode A | no | n/a | n/a | n/a | n/a | n/a | NVIDIA ships HPL only inside the NGC image | |
| hpl FP64 emulated, Mode C | yes | yes | n/a | n/a | n/a | not run | emulation is documented for Blackwell only | B300: no hardware |
| hpl-mxp, Mode C | yes | yes | not run | not run | not run | not run | | A100/B300: no hardware |
| hpl-mxp, Mode B | yes | yes | n/a | not run | not run | not run | | A100/B300: no hardware |
| dcgm r1/r2, Mode C | yes | yes | not run | not run | not run | not run | | A100/B300: no hardware |
| dcgm r3/r4, Mode C | yes | yes | not run | not run | not run | not run | | A100/B300: no hardware |
| dcgm, Mode B | yes | yes | n/a | not run | not run | not run | | |
| dcgm, Mode A | no | n/a | n/a | n/a | n/a | n/a | would require installing DCGM on RHCOS | |
| vdbench PVC, Mode C | yes | yes | not run | n/a | n/a | n/a | | needs a Vdbench archive from Oracle |
| vdbench host-dir, Modes A/B | yes | yes | n/a | not run | n/a | n/a | | needs a Vdbench archive and a dedicated disk |

## Toolkit functions

| Function | Implemented | Static | Executed | Notes |
| --- | --- | --- | --- | --- |
| `preflight` (local) | yes | yes | yes, on macOS without cluster or `.env` | |
| `aws plan` pricing | yes | yes | yes, Price List API, us-east-1 | figures in [safety-cost.md](safety-cost.md) |
| `aws create`, `add-gpu`, `destroy`, hard TTL | yes | yes | not run | awaiting spending approval |
| `aws verify-clean`, `sweep` | yes | yes (fake AWS responder) | not run | |
| `operators install` | yes | yes | not run | |
| `inventory` | yes | yes | not run | |
| `report`, `compare` | yes | yes | yes, on synthetic fixtures only | |
| `export` | yes | yes | yes, on synthetic fixtures only | |
| `bundle create`, `verify`, `push` | yes | yes | not run | |
| Image build: gpu-burn | yes | yes | yes, linux/amd64 | |
| Image build: nccl | yes | yes | yes, linux/amd64 | Open MPI starts as UID 1001; GPU paths not yet run |
| Image build: vdbench | yes | yes | not run | needs the archive |
| NGC hpc-benchmarks image | n/a | n/a | inspected | pinned digest pulled and inspected; HPL not executed |

## Hardware coverage

| GPU | Status |
| --- | --- |
| L4 (AWS g6) | planned: 1x L4, then 4x L4 |
| A100 | not tested; no hardware available |
| H100, H200, L40S, A10G, T4, RTX PRO 6000 | not tested; profiles from documentation only |
| B200, B300 | not tested; no hardware available. B300 support is claimed for nothing until it is run on B300. |
