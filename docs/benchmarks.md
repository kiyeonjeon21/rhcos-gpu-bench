# Benchmarks

Every benchmark is started with `./bench run <benchmark> --node <node> [--profile <name>] [--set KEY=VALUE ...]`.
Profiles live in `profiles/benchmarks/`; `--set` overrides one value for one run, and the final values are recorded in `run-spec.json`.
Profiles marked `sustained` need `--approve-load`.

| Benchmark | Source | Profiles | Modes | Pass criterion | Headline |
| --- | --- | --- | --- | --- | --- |
| gpu-burn | wilicc/gpu-burn, built here | `gpu-burn-smoke` (30 s, smoke), `gpu-burn`, `gpu-burn-fp64`, `gpu-burn-tensor` (600 s) | job, podman, host | every GPU reports `OK`, zero compute errors | steady-state Gflop/s, sum of GPUs |
| nccl | NVIDIA/nccl-tests + NCCL + Open MPI, built here | `nccl-smoke`, `nccl` (single node), `nccl-multinode-tcp`, `nccl-multinode-rdma`, `nccl-multinode-efa` | job, podman, host (single node); job (multi-node) | no `#wrong` values, out-of-bounds check OK | peak bus bandwidth |
| hpl | NGC hpc-benchmarks, pinned digest | `hpl-smoke`, `hpl`, `hpl-fp64-emulated` | job, podman | every result line `PASSED` | Gflop/s |
| hpl-mxp | NGC hpc-benchmarks, pinned digest | `hpl-mxp-smoke`, `hpl-mxp` | job, podman | residual check passed | Gflop/s (mixed precision, with refinement) |
| dcgm | DCGM image from the GPU Operator | `dcgm-r1`, `dcgm-r2` (smoke), `dcgm-r3`, `dcgm-r4` (sustained) | job, podman | no failed test | tests passed |
| vdbench | Oracle Vdbench, archive supplied by you | `vdbench-smoke`, `vdbench` | job, podman, host | Vdbench exits 0 and writes totals | max MB/s |

`./bench smoke --node <node>` runs `gpu-burn-smoke`, `nccl-smoke` and `dcgm-r1` in sequence and needs no approval.

## gpu-burn

- `GPU_BURN_PRECISION`: `fp32` (default), `fp64` (`-d`) or `tensor` (`-tc`).
- `GPU_BURN_MEMORY`: share of GPU memory, as `N%` or MB (`-m`).
- `DURATION` or `--duration`: seconds.
- Telemetry (temperature, power, clocks, throttle reasons) is sampled every second alongside the run and summarized in `metrics.json`.
- gpu-burn resets its error counters at every progress summary; the parser sums errors across the whole run, so an error early in the run is never lost.

## NCCL tests

- `NCCL_OPS`: comma-separated subset of `all_reduce`, `all_gather`, `reduce_scatter`, `broadcast`, `alltoall`, `reduce`, `sendrecv`.
- `NCCL_MIN_BYTES`, `NCCL_MAX_BYTES`, `NCCL_STEP_FACTOR`, `NCCL_WARMUP`, `NCCL_ITERS`, `NCCL_CHECK`.
  The maximum is capped at one eighth of the smallest GPU's memory.
- `NCCL_TRANSPORT`:
  - `local`: one node, one process per GPU through `mpirun`.
  - `tcp`: several nodes over the pod network (`--node a,b`). A functional check of the multi-node path only; pod-network bandwidth says nothing about a GPU interconnect.
  - `rdma`: on-premises InfiniBand or RoCE through the NVIDIA Network Operator; needs `./bench setup rdma`, `RDMA_RESOURCE` and usually `RDMA_NETWORKS`.
  - `efa`: AWS EFA, unsupported on RHCOS (see [research.md](research.md) section 8). Implemented so the manifests can be reviewed; not executed.
- NCCL's own debug output (`NCCL_DEBUG=INFO`) goes to `stderr.log`; it shows which transport NCCL actually picked.
  Read it before trusting a multi-node number.

## HPL and HPL-MxP

- Run through NVIDIA's `hpl.sh` and `hpl-mxp.sh` from the pinned NGC image, one MPI rank per GPU.
- Problem size: the FP64 matrix takes `HPL_MEM_FRACTION` of total GPU memory (0.10 smoke, 0.80 full), rounded down to a multiple of NB.
  `HPL_N` sets N explicitly.
- HPL needs device memory of its own besides the matrix.
  On an L4 it reported 4.6 to 5.4 GiB of "System" memory and 3.5 to 4.2 GiB of buffers beyond the matrix, and N=48128 (80 % of 22.5 GiB) failed in `cudaMalloc`.
  The matrix is therefore also capped at GPU memory minus `HPL_DEVICE_RESERVE_GIB` (default 10) per GPU; when the cap lowers N, the run says so in its notes.
  On 80 GB and larger GPUs the fraction is the tighter limit.
- HPL-MxP keeps the FP64 matrix in host memory (with NVIDIA's default `--Anq-device 0`; at N=16384 it reported 2.0 GB of host memory).
  The pod requests the node's share of the matrix plus 3 GiB, the run lowers N to what a pod can still request on the node (allocatable minus the requests of running pods), and an explicit `HPL_N` that does not fit is refused.
- NB: `HPL_NB=auto` picks 1024 for native FP64, 4096 for FP64 emulation and 2048 for HPL-MxP, the values in NVIDIA's sample inputs.
- P x Q: the most square grid with P <= Q (P >= Q for Ozaki-II emulation, as NVIDIA documents).
- Native FP64 and emulated FP64 are separate result classes (`hpl-fp64-native`, `hpl-fp64-emulated-ozaki1|2`).
  Reports show the result class, and `compare` never uses one as the baseline for the other, even when emulation was switched on with `--set` in the plain `hpl` profile.
  Emulation is only meaningful on Blackwell.
- HPL-MxP is a different benchmark from HPL and its Gflop/s are never compared with HPL's.
- Not available in Mode A (NVIDIA ships no host build).
- Needs compute capability 8.0 or newer: T4 cannot run it.

## DCGM diagnostics

- Uses the DCGM image the installed GPU Operator uses (from the ClusterPolicy), so nothing extra is mirrored; `IMAGE_DCGM` overrides it.
- All GPUs on the node are allocated to the pod: `dcgmi diag` needs the GPUs to itself, and the scheduler keeps other GPU pods off them.
- Starts its own host engine in the pod and runs `dcgmi diag -r <level> -j`.
- Levels 3 and 4 are intrusive (full power and thermal load for tens of minutes) and need `--approve-load`.
- `--set DCGM_PARAMS=test.parameter=value[;...]` passes test parameters (`dcgmi diag -p`) and is recorded as a note.
  Example: AWS g6 attaches each L4 with a PCIe Gen4 x8 link while DCGM's `pcie` test expects x16 (measured 13.2 GB/s each way, consistent with x8), so `pcie` fails there by default.
  `--set 'DCGM_PARAMS=pcie.h2d_d2h_single_pinned.min_pci_width=8;pcie.h2d_d2h_single_unpinned.min_pci_width=8'` accepts the platform's width.
  The width is a parameter of each PCIe sub-test: DCGM 4.8.0 silently ignores the shorter `pcie.min_pci_width=8` that its own warning suggests (both forms run on a RHEL 9 L4 server, 2026-12-05).
  Relaxing a threshold is a decision about the platform, not a fix: keep the default on hardware that should link at x16.
- Runs unprivileged by default.
  If DCGM needs more on your platform, `./bench setup privileged-diag` and `--set DCGM_PRIVILEGED=1` run it privileged, and the run record says so.

## Vdbench

You download Vdbench from Oracle yourself, accept its license, and build the image:

```sh
cp ~/Downloads/vdbench50407.zip containers/vdbench/dist/
./bench images build vdbench
```

Targets (`VDB_TARGET`):

- `pvc` (default): the tool creates a dedicated PVC (`VDB_STORAGE_CLASS`, `VDB_PVC_SIZE`), labelled as a test volume, and deletes it after the run.
- `existing-pvc`: `VDB_PVC` names a PVC you created; it must carry the label `rhcos-gpu-bench.io/test-volume=true`, so a production volume cannot be named by mistake.
- `host-dir`: Modes A/B only. `VDB_HOST_DIR` must be a separate mount point on the node; `/`, `/var`, `/sysroot`, `/boot` and other system paths are refused, and so is a directory on the root filesystem.

The workload is file based (`fsd`/`fwd`), confined to an anchor directory the tool creates.
Raw block devices are never used.
`VDB_DIRECT=1` (default) opens files with `O_DIRECT` so results reflect the storage path, not the page cache.

## Telemetry and health

For every GPU run:

- `nvidia-smi --query-gpu` every second: utilization, memory, temperature, power, SM and memory clocks, P-state, throttle reasons, ECC counters.
  The field list is negotiated with the installed driver so a renamed field cannot break a run.
- `nvidia-smi -q -x` before and after: the difference in ECC counts, retired pages and row remaps is reported.
- The kernel log (`NVRM` and `Xid` lines) from the start of the run to the end goes to `events.log`.
  Every report shows the Xid count of each run next to the benchmark's own verdict; a run can pass its benchmark and still have Xid events worth investigating.
