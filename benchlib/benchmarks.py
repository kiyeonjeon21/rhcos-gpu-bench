"""Benchmark definitions: profile + mode + GPU facts -> a run spec every mode executes the same way.

A run spec is a plain dict (written to run-spec.json in the result directory):

    benchmark, profile_name, profile, mode, node, gpus, image, command, files, timeout,
    load, needs_gpu, shm, security, storage, supported_modes, result_class, notes

`command` is a POSIX shell command line run by scripts/payload/entry.sh in the benchmark's
working directory. `files` are generated inputs (HPL.dat, Vdbench parameter files) placed next
to entry.sh in /opt/rhcos-gpu-bench/run/files, in every mode.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys

from . import profiles
from .errors import UserError

PAYLOAD = "/opt/rhcos-gpu-bench/payload"
# Mode C mounts the run ConfigMap at /opt/rhcos-gpu-bench/run (files/ inside it), Mode B mounts the
# node's run directory there, and Modes A and R rewrite this prefix to the run directory.
FILES = "/opt/rhcos-gpu-bench/run/files"
# job, podman, host: an OpenShift node (Modes C, B, A). rhel: a standalone RHEL server without
# OpenShift (Mode R), driven on the server itself, for hardware acceptance before a cluster exists.
MODES = ("job", "podman", "host", "rhel")
SMOKE_MAX_SECONDS = 120
BENCHMARKS = ("gpu-burn", "nccl", "hpl", "hpl-mxp", "vdbench", "dcgm")


def parse_size(text: str) -> int:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGT]?)i?B?\s*", str(text), re.I)
    if not m:
        raise UserError(f"not a size: {text!r}")
    mult = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}[m.group(2).upper()]
    return int(float(m.group(1)) * mult)


def _int(values: dict, key: str, default=None) -> int:
    raw = values.get(key, default)
    if raw in (None, ""):
        raise UserError(f"{key} is required")
    try:
        return int(raw)
    except ValueError as exc:
        raise UserError(f"{key} must be an integer, got {raw!r}") from exc


def _float(values: dict, key: str, default=None) -> float:
    raw = values.get(key, default)
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise UserError(f"{key} must be a number, got {raw!r}") from exc


# ---------------------------------------------------------------------------
# GPU facts and profiles
# ---------------------------------------------------------------------------


def gpu_facts_from_csv(text: str) -> list:
    """Parse `nvidia-smi --query-gpu=index,name,memory.total,compute_cap,uuid --format=csv,noheader,nounits`."""
    gpus = []
    for line in text.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        gpus.append({
            "index": int(parts[0]),
            "name": parts[1],
            "memory_mib": int(float(parts[2])) if parts[2].replace(".", "").isdigit() else 0,
            "compute_cap": parts[3],
            "uuid": parts[4],
        })
    return gpus


def match_gpu_profile(name: str, root: str) -> dict:
    gpu_dir = os.path.join(root, "profiles", "gpu")
    for fname in sorted(os.listdir(gpu_dir)):
        # Hidden files are not profiles: macOS tar adds "._<name>" metadata files to an archive.
        if not fname.endswith(".env") or fname.startswith("."):
            continue
        prof = profiles.load(os.path.join(gpu_dir, fname))
        if re.search(prof.get("MATCH", "^$"), name, re.I):
            prof["PROFILE"] = fname[:-4]
            return prof
    return {"PROFILE": "unknown", "ARCH": "unknown", "VALIDATED": "no",
            "NOTES": f"no GPU profile matches '{name}'; detected values are used as-is"}


# ---------------------------------------------------------------------------
# HPL sizing
# ---------------------------------------------------------------------------

# Starting-point block sizes, taken from the samples shipped in hpc-benchmarks 26.02.01:
#   hpl-linux-x86_64/sample-dat/HPL-*GPUs.dat          NB 1024 (native FP64, all GPU families)
#   hpl-linux-x86_64/sample-dat/HPL-*-FP64EMU-*.dat    NB 4096 (FP64 emulation)
#   hpl-mxp-linux-x86_64/sample-slurm/*.sub            --nb 2048 (FP16, the default sloppy type)
# Override with HPL_NB=<n> in a profile or --set.
HPL_NB_NATIVE = 1024
HPL_NB_EMULATED = 4096
HPL_MXP_NB = 2048


def process_grid(n: int, p_ge_q: bool = False) -> tuple:
    """P x Q = n, as square as possible. HPL prefers P <= Q; Ozaki-II emulation wants P >= Q."""
    best = (1, n)
    for p in range(1, int(math.isqrt(n)) + 1):
        if n % p == 0:
            best = (p, n // p)
    p, q = best
    return (q, p) if p_ge_q else (p, q)


# Device memory NVIDIA HPL needs per GPU beyond the matrix (measured on L4: 8.2-9.6 GiB).
HPL_DEVICE_RESERVE_GIB = 10.0
# Host memory HPL-MxP needs beyond its FP64 matrix: CUDA, MPI and UCX buffers.
HPL_MXP_HOST_HEADROOM = 3 << 30


def _gib(b: float) -> str:
    return f"{b / (1 << 30):.1f}"


def hpl_problem_size(total_mem_bytes: int, fraction: float, nb: int) -> int:
    """Largest N (multiple of NB) whose N x N FP64 matrix fits in fraction of the GPU memory."""
    if not 0 < fraction <= 0.95:
        raise UserError("HPL_MEM_FRACTION must be in (0, 0.95]")
    n = int(math.sqrt(total_mem_bytes * fraction / 8))
    n -= n % nb
    if n < nb * 4:
        raise UserError("HPL problem would be too small; raise HPL_MEM_FRACTION")
    return n


def hpl_dat(n: int, nb: int, p: int, q: int) -> str:
    """HPL.dat in the layout NVIDIA's samples use. Only N, NB, P and Q vary."""
    return f"""HPLinpack benchmark input file (generated by rhcos-gpu-bench)
Innovative Computing Laboratory, University of Tennessee
HPL.out      output file name (if any)
6            device out (6=stdout,7=stderr,file)
1            # of problems sizes (N)
{n}         Ns
1            # of NBs
{nb}          NBs
0            PMAP process mapping (0=Row-,1=Column-major)
1            # of process grids (P x Q)
{p}            Ps
{q}            Qs
16.0         threshold
1            # of panel fact
0            PFACTs (0=left, 1=Crout, 2=Right)
1            # of recursive stopping criterium
2            NBMINs (>= 1)
1            # of panels in recursion
2            NDIVs
1            # of recursive panel fact.
0            RFACTs (0=left, 1=Crout, 2=Right)
1            # of broadcast
3            BCASTs (0=1rg,1=1rM,2=2rg,3=2rM,4=Lng,5=LnM)
1            # of lookahead depth
1            DEPTHs (>=0)
1            SWAP (0=bin-exch,1=long,2=mix)
64           swapping threshold
1            L1 in (0=transposed,1=no-transposed) form
0            U  in (0=transposed,1=no-transposed) form
1            Equilibration (0=no,1=yes)
8            memory alignment in double (> 0)
"""


# ---------------------------------------------------------------------------
# Per-benchmark builders
# ---------------------------------------------------------------------------


def _gpu_burn(values, ctx):
    duration = _int(values, "DURATION", 60)
    precision = values.get("GPU_BURN_PRECISION", "fp32")
    flags = {"fp32": "", "fp64": "-d ", "tensor": "-tc "}
    if precision not in flags:
        raise UserError("GPU_BURN_PRECISION must be fp32, fp64 or tensor")
    mem = values.get("GPU_BURN_MEMORY", "90%")
    if not re.fullmatch(r"\d+%?", mem):
        raise UserError("GPU_BURN_MEMORY must be a MB count or a percentage like 90%")
    cmd = f"cd {PAYLOAD}/bin && ./gpu_burn {flags[precision]}-m {mem} {duration}"
    return {
        "image_key": "IMAGE_GPU_BURN",
        "command": cmd,
        "timeout": duration + 300,
        "supported_modes": list(MODES),
        "result_class": f"gpu-burn-{precision}",
        "duration": duration,
    }


def _nccl(values, ctx):
    ops = [o.strip() for o in values.get("NCCL_OPS", "all_reduce").split(",") if o.strip()]
    allowed = {"all_reduce", "all_gather", "reduce_scatter", "broadcast", "reduce", "alltoall", "sendrecv"}
    bad = [o for o in ops if o not in allowed]
    if bad:
        raise UserError(f"unknown NCCL op(s): {', '.join(bad)}")
    min_b = parse_size(values.get("NCCL_MIN_BYTES", "8"))
    max_b = parse_size(values.get("NCCL_MAX_BYTES", "128M"))
    mem = min((g["memory_mib"] for g in ctx["gpus"]), default=0) * (1 << 20)
    notes = []
    if mem and max_b > mem // 8:
        cap = 1 << int(math.log2(mem // 8))
        notes.append(f"NCCL_MAX_BYTES capped from {max_b} to {cap} (GPU memory / 8)")
        max_b = cap
    if max_b < min_b:
        raise UserError("NCCL_MAX_BYTES is smaller than NCCL_MIN_BYTES")
    transport = values.get("NCCL_TRANSPORT", "local")
    nodes = ctx["nodes"]
    if transport == "local" and len(nodes) > 1:
        raise UserError("NCCL_TRANSPORT=local is single-node; use a multinode profile for several nodes")
    if transport != "local" and len(nodes) < 2:
        raise UserError(f"NCCL_TRANSPORT={transport} needs at least two nodes (--node a,b)")
    common = (f"-b {min_b} -e {max_b} -f {_int(values, 'NCCL_STEP_FACTOR', 2)} "
              f"-w {_int(values, 'NCCL_WARMUP', 5)} -n {_int(values, 'NCCL_ITERS', 20)} "
              f"-c {_int(values, 'NCCL_CHECK', 1)}")
    parts = []
    for op in ops:
        if transport == "local":
            run = f"{op}_perf {common} -g {ctx['gpu_count']}"
        else:
            # One rank per GPU across nodes; hosts are worker pods listed in /tmp/hostfile.
            ranks = ctx["gpu_count"] * len(nodes)
            run = (f"mpirun --hostfile /tmp/hostfile -np {ranks} --map-by ppr:{ctx['gpu_count']}:node "
                   f"--bind-to none -x NCCL_DEBUG -x NCCL_SOCKET_IFNAME -x NCCL_IB_HCA -x LD_LIBRARY_PATH "
                   f"-x PATH {op}_perf {common} -g 1")
        parts.append(f"echo '### rhcos-gpu-bench op={op}'; {run}")
    cmd = " && ".join(parts)
    env = {"NCCL_DEBUG": "INFO"}
    if transport == "tcp":
        env.update({"NCCL_IB_DISABLE": "1", "NCCL_SOCKET_IFNAME": values.get("NCCL_SOCKET_IFNAME", "eth0")})
    elif transport == "rdma":
        for k in ("NCCL_IB_HCA", "NCCL_SOCKET_IFNAME"):
            if values.get(k):
                env[k] = values[k]
    elif transport == "efa":
        env.update({"FI_PROVIDER": values.get("FI_PROVIDER", "efa"), "FI_EFA_USE_DEVICE_RDMA": "1"})
    return {
        "image_key": "IMAGE_NCCL",
        "command": cmd,
        "env": env,
        "timeout": 3600,
        "supported_modes": list(MODES) if transport == "local" else ["job"],
        "result_class": f"nccl-{transport}",
        "transport": transport,
        "notes": notes,
    }


def _hpl_common(values, ctx, mxp: bool):
    gpus = ctx["gpus"]
    if not gpus:
        raise UserError("HPL needs GPU facts from the node")
    gp = ctx["gpu_profile"]
    if gp.get("HPC_BENCHMARKS") == "no":
        raise UserError(f"{gpus[0]['name']}: the NGC hpc-benchmarks image needs sm80 or newer ({gp.get('NOTES', '')})")
    arch = gp.get("ARCH", "unknown")
    n_gpu = ctx["gpu_count"] * max(1, len(ctx["nodes"]))
    emulate = int(values.get("HPL_EMULATE_DOUBLE_PRECISION", "0") or 0)
    nb_raw = values.get("HPL_NB", "auto")
    if nb_raw != "auto":
        nb = int(nb_raw)
    else:
        nb = HPL_MXP_NB if mxp else (HPL_NB_EMULATED if emulate else HPL_NB_NATIVE)
    if emulate and gp.get("FP64_EMULATION") != "yes" and values.get("HPL_FORCE_EMULATION") != "1":
        raise UserError(f"FP64 emulation is documented for Blackwell only; {gpus[0]['name']} is {arch}. "
                        "Set HPL_FORCE_EMULATION=1 to try anyway.")
    p, q = process_grid(n_gpu, p_ge_q=(emulate == 2))
    total = sum(g["memory_mib"] for g in gpus[: ctx["gpu_count"]]) * (1 << 20) * max(1, len(ctx["nodes"]))
    if values.get("HPL_N"):
        # Explicit N, e.g. to repeat a published configuration. Still has to fit in GPU memory.
        n = _int(values, "HPL_N", 0)
        if n < nb or n * n * 8 > total * 0.95:
            raise UserError(f"HPL_N={n} must be at least NB ({nb}) and its matrix must fit in 95% of GPU memory")
    else:
        n = hpl_problem_size(total, _float(values, "HPL_MEM_FRACTION", 0.8), nb)
    notes = []
    if not mxp:
        # Besides the matrix, NVIDIA HPL takes device memory for itself: on an L4 (22.5 GiB) it
        # reported System 4.6-5.4 GiB plus 3.5-4.2 GiB of HPL buffers beyond the matrix, and
        # N=48128 (17.3 GiB matrix) failed in cudaMalloc. Cap the matrix at memory minus a reserve.
        reserve = _float(values, "HPL_DEVICE_RESERVE_GIB", HPL_DEVICE_RESERVE_GIB) * (1 << 30)
        gpu_mem = [g["memory_mib"] * (1 << 20) for g in gpus[: ctx["gpu_count"]]] * max(1, len(ctx["nodes"]))
        cap_bytes = sum(max(0.0, m - reserve) for m in gpu_mem)
        cap = int(math.sqrt(cap_bytes / 8))
        cap -= cap % nb
        if n > cap:
            if values.get("HPL_N"):
                raise UserError(f"HPL_N={n}: its matrix plus HPL's own device memory "
                                f"({_gib(reserve)} GiB per GPU) does not fit; largest N that fits: {cap}")
            if cap < nb * 4:
                raise UserError("GPU memory too small for HPL after its own device memory reserve")
            notes.append(f"N lowered from {n} to {cap}: HPL needs about {_gib(reserve)} GiB of device memory "
                         "per GPU besides the matrix")
            n = cap
    affinity = ":".join(str(i) for i in range(ctx["gpu_count"]))
    # Inside the NGC image, hpl.sh / hpl-mxp.sh pick each local rank's GPU from --gpu-affinity.
    launch = f"mpirun --bind-to none -np {n_gpu}"
    env = {}
    files = {}
    memory = ""
    if mxp:
        # With the default --Anq-device 0, HPL-MxP keeps the FP64 matrix in host memory: on 1x L4,
        # N=16384 (2 GiB matrix) reported "host memory consumption MAX = 2.001 GB". The pod requests
        # the node's share of the matrix plus headroom, and the request is also its limit.
        n_nodes = max(1, len(ctx["nodes"]))
        free = ctx.get("node_free_memory")
        if free:
            fit = int(math.sqrt(max(0, free - HPL_MXP_HOST_HEADROOM) * n_nodes / 8))
            fit -= fit % nb
            if values.get("HPL_N"):
                if n > fit:
                    raise UserError(f"HPL_N={n} needs {_gib(n * n * 8 / n_nodes)} GiB of host memory per node; "
                                    f"the node has {_gib(free)} GiB free for a pod (largest N that fits: {fit})")
            elif n > fit:
                if fit < nb * 4:
                    raise UserError(f"HPL-MxP: only {_gib(free)} GiB of host memory is free for a pod on the node; "
                                    "too little for a meaningful problem")
                notes.append(f"N lowered from {n} to {fit}: HPL-MxP keeps the FP64 matrix in host memory, "
                             f"and the node has {_gib(free)} GiB free for a pod")
                n = fit
        cmd = (f"{launch} /workspace/hpl-mxp.sh --gpu-affinity {affinity} --n {n} --nb {nb} "
               f"--nprow {p} --npcol {q} --nporder row")
        result_class = "hpl-mxp"
        # MiB, not GiB: rounding up to whole GiB can push a request that fits past what is free.
        memory = f"{math.ceil((n * n * 8 / n_nodes + HPL_MXP_HOST_HEADROOM) / (1 << 20))}Mi"
    else:
        files["HPL.dat"] = hpl_dat(n, nb, p, q)
        # --no-multinode turns off NVSHMEM's remote transport, which needs an RDMA network.
        single = " --no-multinode" if len(ctx["nodes"]) <= 1 else ""
        cmd = f"{launch} /workspace/hpl.sh --gpu-affinity {affinity} --dat {FILES}/HPL.dat{single}"
        if emulate:
            env["HPL_EMULATE_DOUBLE_PRECISION"] = str(emulate)
            result_class = f"hpl-fp64-emulated-ozaki{emulate}"
        else:
            result_class = "hpl-fp64-native"
    return {
        "image_key": "IMAGE_HPC_BENCHMARKS",
        "command": cmd,
        "env": env,
        "files": files,
        "timeout": 7200,
        # NGC ships HPL only as a container with HPC-X/UCX inside; there is no host-native build.
        # On a RHEL server it runs under podman with the CDI devices nvidia-ctk generated there.
        "supported_modes": ["job", "podman", "rhel"],
        "rhel_runner": "podman",
        "result_class": result_class,
        "hpl": {"N": n, "NB": nb, "P": p, "Q": q, "gpus": n_gpu, "mem_fraction": values.get("HPL_MEM_FRACTION")},
        "shm": "16Gi",
        "memory": memory,
        "notes": notes,
    }


def _hpl(values, ctx):
    return _hpl_common(values, ctx, mxp=False)


def _hpl_mxp(values, ctx):
    return _hpl_common(values, ctx, mxp=True)


VDB_OPS = {
    "seq-read": ("read", "sequential"),
    "seq-write": ("write", "sequential"),
    "rand-read": ("read", "random"),
    "rand-write": ("write", "random"),
}


def vdbench_params(values: dict, anchor: str) -> str:
    workloads = [w.strip() for w in values.get("VDB_WORKLOADS", "").split(",") if w.strip()]
    bad = [w for w in workloads if w not in VDB_OPS]
    if bad or not workloads:
        raise UserError(f"VDB_WORKLOADS must be a list of {', '.join(VDB_OPS)}")
    xfers = values.get("VDB_XFERSIZES", "4k").replace(" ", "")
    threads = values.get("VDB_THREADS", "8").replace(" ", "")
    if not re.fullmatch(r"[0-9kKmM,]+", xfers) or not re.fullmatch(r"[0-9,]+", threads):
        raise UserError("VDB_XFERSIZES / VDB_THREADS must be comma-separated lists")
    direct = ",openflags=o_direct" if values.get("VDB_DIRECT", "1") == "1" else ""
    lines = [
        "* generated by rhcos-gpu-bench. Files only, inside a dedicated anchor directory.",
        f"fsd=fsd1,anchor={anchor},depth=1,width=1,files={_int(values, 'VDB_FILES', 8)},"
        f"size={values.get('VDB_FILE_SIZE', '512m')}{direct}",
    ]
    for w in workloads:
        op, fileio = VDB_OPS[w]
        lines.append(f"fwd=fwd-{w},fsd=fsd1,operation={op},fileio={fileio},fileselect=random,"
                     f"xfersize=4k,threads=1")
    elapsed, interval = _int(values, "VDB_ELAPSED", 30), _int(values, "VDB_INTERVAL", 5)
    # The first run definition creates the files; later ones reuse them.
    lines.append(f"rd=format,fwd=fwd-{workloads[0]},fwdrate=max,format=only,elapsed=600,interval={interval}")
    for w in workloads:
        lines.append(f"rd=rd-{w},fwd=fwd-{w},fwdrate=max,format=no,elapsed={elapsed},interval={interval},"
                     f"forxfersize=({xfers}),forthreads=({threads})")
    return "\n".join(lines) + "\n"


def _vdbench(values, ctx):
    target = values.get("VDB_TARGET", "pvc")
    mode = ctx["mode"]
    storage = {"target": target}
    if target in ("pvc", "existing-pvc"):
        if mode != "job":
            raise UserError("PVC targets are Mode C (job) only; host storage uses VDB_TARGET=host-dir")
        anchor = "/data/vdbench"
        storage.update({
            "storage_class": values.get("VDB_STORAGE_CLASS", ""),
            "size": values.get("VDB_PVC_SIZE", "20Gi"),
            "pvc": values.get("VDB_PVC", ""),
        })
        if target == "existing-pvc" and not storage["pvc"]:
            raise UserError("VDB_TARGET=existing-pvc needs VDB_PVC")
    elif target == "host-dir":
        if mode == "job":
            raise UserError("VDB_TARGET=host-dir measures host storage and runs in Modes A, B or R only")
        host_dir = values.get("VDB_HOST_DIR", "")
        if not host_dir.startswith("/") or host_dir.rstrip("/") in ("", "/var", "/var/tmp", "/tmp", "/sysroot", "/etc", "/usr", "/var/lib"):
            raise UserError("VDB_HOST_DIR must be an explicit dedicated mount point (it is verified on the node)")
        storage["host_dir"] = host_dir
        anchor = "/data/vdbench" if mode == "podman" else f"{host_dir.rstrip('/')}/rhcos-gpu-bench-vdbench"
    else:
        raise UserError("VDB_TARGET must be pvc, existing-pvc or host-dir")
    return {
        "image_key": "IMAGE_VDBENCH",
        "command": f"vdbench -f {FILES}/vdbench.params -o ${{BENCH_RESULTS}}/vdbench-output",
        "files": {"vdbench.params": vdbench_params(values, anchor)},
        "needs_gpu": False,
        "timeout": 4 * 3600,
        "supported_modes": list(MODES),
        "result_class": f"vdbench-{target}",
        "storage": storage,
    }


def _dcgm(values, ctx):
    level = _int(values, "DCGM_LEVEL", 1)
    if level not in (1, 2, 3, 4):
        raise UserError("DCGM_LEVEL must be 1-4")
    # Test parameters (dcgmi diag -p), e.g. pcie.h2d_d2h_single_pinned.min_pci_width=8 where a platform
    # wires the GPU with fewer lanes than DCGM expects. The width is a per-subtest parameter: DCGM 4.8
    # ignores "pcie.min_pci_width". Changing a pass threshold is a deliberate, recorded decision.
    params = values.get("DCGM_PARAMS", "")
    notes = []
    if params:
        if not re.fullmatch(r"[A-Za-z0-9_.]+=[A-Za-z0-9_.]+(;[A-Za-z0-9_.]+=[A-Za-z0-9_.]+)*", params):
            raise UserError("DCGM_PARAMS must look like test.parameter=value[;test.parameter=value]")
        notes.append(f"DCGM pass thresholds changed: -p {params}")
    pflag = f" -p '{params}'" if params else ""
    diag = (f"dcgmi diag -r {level}{pflag} -j > \"$BENCH_RESULTS/dcgm-diag.json\"; rc=$?; "
            "cat \"$BENCH_RESULTS/dcgm-diag.json\"; ")
    if ctx["mode"] == "rhel":
        # A RHEL server uses its installed DCGM (datacenter-gpu-manager), whose host engine usually
        # runs as the nvidia-dcgm service already. Start a private one only when none answers.
        cmd = ("he=''; if dcgmi discovery -l >/dev/null 2>&1; then echo 'using the running DCGM host engine'; "
               "else nv-hostengine -n --log-filename \"$BENCH_RESULTS/nv-hostengine.log\" & he=$!; sleep 5; fi; "
               "dcgmi discovery -l; " + diag + "if [ -n \"$he\" ]; then kill \"$he\" 2>/dev/null; fi; exit $rc")
    else:
        cmd = ("nv-hostengine -n --log-filename /tmp/nv-hostengine.log & "
               "sleep 5; dcgmi discovery -l; " + diag + "kill %1 2>/dev/null; exit $rc")
    return {
        "notes": notes,
        "image_key": "IMAGE_DCGM",
        "command": cmd,
        "timeout": {1: 600, 2: 1800, 3: 3600, 4: 4 * 3600}[level],
        # DCGM ships as a container (or RPMs); installing it on RHCOS is a host modification. A RHEL
        # server uses the DCGM packages its administrators installed.
        "supported_modes": ["job", "podman", "rhel"],
        "result_class": f"dcgm-diag-r{level}",
        "security": "privileged-diag" if values.get("DCGM_PRIVILEGED") == "1" else "restricted",
        "load_override": "sustained" if level >= 3 else None,
    }


BUILDERS = {
    "gpu-burn": _gpu_burn,
    "nccl": _nccl,
    "hpl": _hpl,
    "hpl-mxp": _hpl_mxp,
    "vdbench": _vdbench,
    "dcgm": _dcgm,
}


def load_images(root: str) -> dict:
    images = profiles.load(os.path.join(root, "profiles", "images.env"))
    local = os.path.join(root, "images.env")
    if os.path.isfile(local):
        images.update({k: v for k, v in profiles.load(local).items() if v})
    images.update({k: v for k, v in os.environ.items() if k.startswith("IMAGE_") and v})
    return images


def pull_ref(ref: str) -> str:
    """The reference to hand skopeo or podman pull. images.env pins "name:tag@sha256:..." so a reader
    sees the version, but skopeo refuses a reference with both a tag and a digest. The digest alone
    names the same image, so the tag is dropped."""
    name, at, digest = ref.partition("@")
    if not at:
        return ref
    # A ":" after the last "/" is a tag; one before it is a registry port (registry:5000/repo).
    slash = name.rfind("/")
    colon = name.rfind(":")
    if colon > slash:
        name = name[:colon]
    return f"{name}@{digest}"


def build_spec(benchmark: str, profile_name: str, values: dict, mode: str, nodes: list,
               gpu_count: int, gpus: list, root: str, run_id: str = "", node_free_memory: int = 0) -> dict:
    if benchmark not in BUILDERS:
        raise UserError(f"unknown benchmark {benchmark} (one of {', '.join(BENCHMARKS)})")
    if values.get("BENCHMARK") and values["BENCHMARK"] != benchmark:
        raise UserError(f"profile {profile_name} is for {values['BENCHMARK']}, not {benchmark}")
    if mode not in MODES:
        raise UserError(f"--mode must be one of {', '.join(MODES)}")
    gpu_profile = match_gpu_profile(gpus[0]["name"], root) if gpus else {}
    ctx = {"mode": mode, "nodes": nodes, "gpu_count": gpu_count, "gpus": gpus, "gpu_profile": gpu_profile,
           "node_free_memory": node_free_memory}
    b = BUILDERS[benchmark](values, ctx)
    if mode not in b["supported_modes"]:
        raise UserError(f"{benchmark} with this profile supports modes {', '.join(b['supported_modes'])}, not {mode}."
                        " See docs/execution-modes.md for why.")
    load = values.get("LOAD", "sustained")
    if load not in ("smoke", "sustained"):
        raise UserError("LOAD must be smoke or sustained")
    if b.get("load_override"):
        load = b["load_override"]
    if b.get("duration", 0) > SMOKE_MAX_SECONDS:
        load = "sustained"
    images = load_images(root)
    image = images.get(b["image_key"], "")
    return {
        "run_id": run_id,
        "benchmark": benchmark,
        "profile_name": profile_name,
        "profile": values,
        "mode": mode,
        "nodes": nodes,
        "gpu_count": gpu_count if b.get("needs_gpu", True) else 0,
        "gpus": gpus,
        "gpu_profile": gpu_profile,
        "image_key": b["image_key"],
        "image": image,
        "command": b["command"],
        "env": b.get("env", {}),
        "files": b.get("files", {}),
        "timeout": int(values.get("TIMEOUT", b["timeout"])),
        "load": load,
        "needs_gpu": b.get("needs_gpu", True),
        "shm": values.get("SHM_SIZE", b.get("shm", "8Gi")),
        "cpu": values.get("CPU", ""),
        "memory": values.get("MEMORY", b.get("memory", "")),
        # Mode R has no OpenShift security context; the run is a process of the invoking user.
        "security": "server process (no OpenShift)" if mode == "rhel" else b.get("security", "restricted"),
        # How Mode R starts it: native (payload binaries / host-installed tools) or podman (NGC image).
        "runner": b.get("rhel_runner", "native") if mode == "rhel" else None,
        "storage": b.get("storage"),
        "supported_modes": b["supported_modes"],
        "result_class": b["result_class"],
        "hpl": b.get("hpl"),
        "transport": b.get("transport"),
        "notes": b.get("notes", []),
    }


def _cmd_spec(args) -> int:
    root = os.environ.get("BENCH_ROOT", os.getcwd())
    path = profiles.resolve(args.profile, "benchmarks", root)
    values = profiles.apply_overrides(profiles.load(path), args.set)
    if args.duration:
        values["DURATION"] = args.duration
    gpus = gpu_facts_from_csv(open(args.gpu_facts).read()) if args.gpu_facts else []
    if args.gpus == "all":
        count = len(gpus)
    else:
        count = int(args.gpus or 0)
        if gpus and count > len(gpus):
            raise UserError(f"--gpus {count} but the node has {len(gpus)} GPU(s)")
    spec = build_spec(args.benchmark, os.path.basename(path)[:-4], values, args.mode,
                      [n for n in args.nodes.split(",") if n], count, gpus, root, args.run_id,
                      int(args.node_free_memory or 0))
    if spec["needs_gpu"] and spec["gpu_count"] < 1:
        raise UserError("no GPUs available for this run (check --gpus and the node)")
    text = json.dumps(spec, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    else:
        sys.stdout.write(text + "\n")
    return 0


def _cmd_default_profile(args) -> int:
    print({"gpu-burn": "gpu-burn-smoke", "nccl": "nccl-smoke", "hpl": "hpl-smoke",
           "hpl-mxp": "hpl-mxp-smoke", "vdbench": "vdbench-smoke", "dcgm": "dcgm-r1"}[args.benchmark])
    return 0


def _cmd_image_ref(args) -> int:
    ref = load_images(os.environ.get("BENCH_ROOT", os.getcwd())).get(args.key, "")
    print(pull_ref(ref) if args.pull and ref else ref)
    return 0


def register(sub) -> None:
    p = sub.add_parser("image-ref", help="the image reference configured for an IMAGE_* key")
    p.add_argument("key")
    p.add_argument("--pull", action="store_true", help="digest-only form for skopeo and podman pull")
    p.set_defaults(func=_cmd_image_ref)
    p = sub.add_parser("run-spec", help="build the run spec for a benchmark run")
    p.add_argument("benchmark", choices=BENCHMARKS)
    p.add_argument("--profile", required=True)
    p.add_argument("--mode", default="job")
    p.add_argument("--nodes", required=True)
    p.add_argument("--gpus", default="all")
    p.add_argument("--gpu-facts", help="nvidia-smi query CSV captured from the node")
    p.add_argument("--duration")
    p.add_argument("--set", action="append")
    p.add_argument("--run-id", default="")
    p.add_argument("--node-free-memory", help="bytes of memory a new pod can still request (smallest node)")
    p.add_argument("--out")
    p.set_defaults(func=_cmd_spec)
    p = sub.add_parser("default-profile")
    p.add_argument("benchmark", choices=BENCHMARKS)
    p.set_defaults(func=_cmd_default_profile)
