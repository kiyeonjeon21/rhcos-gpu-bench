# GPU profiles

A GPU profile holds only what cannot be detected at run time.
Model, count, memory, driver, CUDA version, MIG mode, NVLink and NUMA topology are always read from the node.

Fields:

- `MATCH`: case-insensitive regular expression matched against the `nvidia-smi` product name.
- `ARCH`, `COMPUTE_CAP`: architecture family and compute capability.
- `OPEN_KERNEL_MODULES_REQUIRED`: Blackwell and later only work with NVIDIA's open kernel modules.
- `MIN_GPU_OPERATOR`, `MIN_DRIVER`: first GPU Operator / driver release that supports the GPU, from NVIDIA release notes (see docs/research.md).
- `HPC_BENCHMARKS`: whether the NGC hpc-benchmarks image (sm80 and newer) can run HPL on it.
- `FP64_EMULATION`: whether NVIDIA documents HPL FP64 emulation (Ozaki schemes) for it.
- `VALIDATED`: `yes` only after this toolkit ran on that hardware. It is never set from documentation.
