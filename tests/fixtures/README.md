# Test fixtures

Files under `outputs/` with a `synthetic-` prefix are hand-made.
They follow the exact output format of the pinned upstream sources (gpu-burn commit 0d19c94, nccl-tests commit 826b3e6, and the HPL / HPL-MxP output of NVIDIA hpc-benchmarks 26.02.01 as read from its binaries and sample outputs).
They test parser logic only and say nothing about real performance.

Files with a `captured-` prefix come from real runs recorded by `./bench run` and are sanitized with `./bench export`.
Their run IDs are listed in `docs/validation-matrix.md`.

`gpu-facts/` holds `nvidia-smi --query-gpu=index,name,memory.total,compute_cap,uuid --format=csv,noheader,nounits` lines.
