import os
import unittest

from benchlib import benchmarks as b
from benchlib.errors import UserError
from tests.python.helpers import ROOT, gpus


def spec(bench, values, mode="job", nodes=("n1",), count=1, gpu_list=None):
    gl = gpus(count) if gpu_list is None else gpu_list
    return b.build_spec(bench, "t", dict(values), mode, list(nodes), count, gl, ROOT, "run-1")


class Helpers(unittest.TestCase):
    def test_process_grid(self):
        self.assertEqual(b.process_grid(1), (1, 1))
        self.assertEqual(b.process_grid(4), (2, 2))
        self.assertEqual(b.process_grid(8), (2, 4))
        self.assertEqual(b.process_grid(8, p_ge_q=True), (4, 2))
        self.assertEqual(b.process_grid(6), (2, 3))

    def test_problem_size_is_a_multiple_of_nb_and_fits(self):
        mem = 23034 * (1 << 20)
        n = b.hpl_problem_size(mem, 0.8, 1024)
        self.assertEqual(n % 1024, 0)
        self.assertLessEqual(n * n * 8, mem * 0.8)
        with self.assertRaises(UserError):
            b.hpl_problem_size(mem, 0.99, 1024)

    def test_parse_size(self):
        self.assertEqual(b.parse_size("128M"), 128 << 20)
        self.assertEqual(b.parse_size("8"), 8)

    def test_gpu_profile_match(self):
        self.assertEqual(b.match_gpu_profile("NVIDIA L4", ROOT).get("ARCH"), "ada")
        self.assertEqual(b.match_gpu_profile("NVIDIA B300 SXM6 AC", ROOT).get("ARCH"), "blackwell-ultra")

    def test_gpu_profiles_skip_hidden_files(self):
        # A toolkit copied with macOS tar carries "._l4.env" AppleDouble files: binary, not UTF-8.
        import shutil
        import tempfile
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        shutil.copytree(os.path.join(ROOT, "profiles", "gpu"), os.path.join(root, "profiles", "gpu"))
        with open(os.path.join(root, "profiles", "gpu", "._a100.env"), "wb") as fh:
            fh.write(b"\x00\x05\x16\x07\xa3\xff")
        self.assertEqual(b.match_gpu_profile("NVIDIA L4", root).get("ARCH"), "ada")


class GpuBurn(unittest.TestCase):
    def test_smoke_profile_is_smoke_load(self):
        s = spec("gpu-burn", {"BENCHMARK": "gpu-burn", "DURATION": "30", "LOAD": "smoke"})
        self.assertEqual(s["load"], "smoke")
        self.assertIn("./gpu_burn -m 90% 30", s["command"])

    def test_long_runs_are_always_sustained(self):
        s = spec("gpu-burn", {"DURATION": "600", "LOAD": "smoke"})
        self.assertEqual(s["load"], "sustained")

    def test_rejects_bad_memory(self):
        with self.assertRaises(UserError):
            spec("gpu-burn", {"GPU_BURN_MEMORY": "90%; rm -rf /"})


class Hpl(unittest.TestCase):
    def test_single_node_uses_no_multinode(self):
        s = spec("hpl", {"HPL_MEM_FRACTION": "0.1"}, count=4)
        self.assertIn("--no-multinode", s["command"])
        self.assertIn("--gpu-affinity 0:1:2:3", s["command"])
        self.assertEqual((s["hpl"]["P"], s["hpl"]["Q"], s["hpl"]["NB"]), (2, 2, 1024))
        self.assertIn("HPL.dat", s["files"])
        self.assertEqual(s["result_class"], "hpl-fp64-native")

    def test_no_host_mode(self):
        with self.assertRaises(UserError):
            spec("hpl", {"HPL_MEM_FRACTION": "0.1"}, mode="host")

    def test_t4_is_refused(self):
        with self.assertRaises(UserError):
            spec("hpl", {"HPL_MEM_FRACTION": "0.1"}, gpu_list=gpus(1, "Tesla T4", 15360, "7.5"))

    def test_emulation_only_on_blackwell(self):
        with self.assertRaises(UserError):
            spec("hpl", {"HPL_MEM_FRACTION": "0.1", "HPL_EMULATE_DOUBLE_PRECISION": "2"})
        s = spec("hpl", {"HPL_MEM_FRACTION": "0.1", "HPL_EMULATE_DOUBLE_PRECISION": "2"}, count=8,
                 gpu_list=gpus(8, "NVIDIA B300 SXM6 AC", 275040, "10.3"))
        self.assertEqual(s["result_class"], "hpl-fp64-emulated-ozaki2")
        self.assertEqual(s["env"]["HPL_EMULATE_DOUBLE_PRECISION"], "2")
        self.assertEqual((s["hpl"]["P"], s["hpl"]["Q"], s["hpl"]["NB"]), (4, 2, 4096))

    def test_explicit_n(self):
        s = spec("hpl", {"HPL_N": "20480"})
        self.assertEqual(s["hpl"]["N"], 20480)
        self.assertIn("20480", s["files"]["HPL.dat"])
        with self.assertRaises(UserError):
            spec("hpl", {"HPL_N": "1000000"})  # 8 TB matrix on one L4

    def test_mxp_requests_host_memory(self):
        s = spec("hpl-mxp", {"HPL_MEM_FRACTION": "0.1"})
        self.assertIn("--nporder row", s["command"])
        n = s["hpl"]["N"]
        self.assertEqual(s["memory"], f"{-(-(n * n * 8 + b.HPL_MXP_HOST_HEADROOM) // (1 << 20))}Mi")
        self.assertEqual(s["hpl"]["NB"], 2048)


class Nccl(unittest.TestCase):
    def test_local_caps_max_bytes(self):
        s = spec("nccl", {"NCCL_MAX_BYTES": "64G"}, count=4)
        self.assertTrue(s["notes"])
        self.assertIn("-g 4", s["command"])

    def test_multinode_is_job_only(self):
        with self.assertRaises(UserError):
            spec("nccl", {"NCCL_TRANSPORT": "tcp"}, mode="podman", nodes=("a", "b"))
        s = spec("nccl", {"NCCL_TRANSPORT": "tcp"}, nodes=("a", "b"), count=4)
        self.assertIn("-np 8", s["command"])
        self.assertEqual(s["env"]["NCCL_IB_DISABLE"], "1")

    def test_transport_needs_matching_node_count(self):
        with self.assertRaises(UserError):
            spec("nccl", {"NCCL_TRANSPORT": "tcp"})
        with self.assertRaises(UserError):
            spec("nccl", {}, nodes=("a", "b"))


class Vdbench(unittest.TestCase):
    V = {"VDB_WORKLOADS": "seq-read,rand-write"}

    def test_pvc_default(self):
        s = spec("vdbench", self.V, gpu_list=[], count=0)
        self.assertFalse(s["needs_gpu"])
        self.assertEqual(s["storage"]["target"], "pvc")
        params = s["files"]["vdbench.params"]
        self.assertIn("anchor=/data/vdbench", params)
        self.assertIn("format=only", params)
        # Never storage definitions (sd=), which address raw devices or LUNs.
        self.assertFalse([l for l in params.splitlines() if l.startswith("sd=")])

    def test_host_dir_rules(self):
        with self.assertRaises(UserError):
            spec("vdbench", dict(self.V, VDB_TARGET="host-dir", VDB_HOST_DIR="/var"), mode="podman", gpu_list=[], count=0)
        with self.assertRaises(UserError):
            spec("vdbench", dict(self.V, VDB_TARGET="host-dir", VDB_HOST_DIR="/mnt/x"), mode="job", gpu_list=[], count=0)
        s = spec("vdbench", dict(self.V, VDB_TARGET="host-dir", VDB_HOST_DIR="/mnt/bench"), mode="host", gpu_list=[], count=0)
        self.assertIn("anchor=/mnt/bench/rhcos-gpu-bench-vdbench", s["files"]["vdbench.params"])

    def test_rejects_unknown_workload(self):
        with self.assertRaises(UserError):
            spec("vdbench", {"VDB_WORKLOADS": "trim"}, gpu_list=[], count=0)


class Dcgm(unittest.TestCase):
    def test_levels(self):
        self.assertEqual(spec("dcgm", {"DCGM_LEVEL": "3"})["load"], "sustained")
        self.assertEqual(spec("dcgm", {"DCGM_LEVEL": "1", "LOAD": "smoke"})["security"], "restricted")
        self.assertEqual(spec("dcgm", {"DCGM_LEVEL": "1", "DCGM_PRIVILEGED": "1"})["security"], "privileged-diag")
        with self.assertRaises(UserError):
            spec("dcgm", {"DCGM_LEVEL": "1"}, mode="host")


class Profiles(unittest.TestCase):
    def test_every_benchmark_profile_builds(self):
        d = os.path.join(ROOT, "profiles", "benchmarks")
        for f in sorted(os.listdir(d)):
            if not f.endswith(".env"):
                continue
            from benchlib import profiles
            values = profiles.load(os.path.join(d, f))
            bench = values["BENCHMARK"]
            nodes = ("a", "b") if "multinode" in f else ("a",)
            count = 0 if bench == "vdbench" else 4
            gl = [] if bench == "vdbench" else gpus(4, "NVIDIA B300 SXM6 AC", 275040, "10.3")
            with self.subTest(profile=f):
                s = b.build_spec(bench, f[:-4], values, "job", list(nodes), count, gl, ROOT, "r")
                self.assertTrue(s["command"])
                self.assertIn(s["load"], ("smoke", "sustained"))
                if f.endswith("-smoke.env"):
                    self.assertEqual(s["load"], "smoke", f)


def mxp(values, free, nodes=("n1",)):
    gl = gpus(1)
    return b.build_spec("hpl-mxp", "t", dict(values), "job", list(nodes), 1, gl, ROOT, "run-1", node_free_memory=free)


class HplMxpHostMemory(unittest.TestCase):
    """g6.xlarge: 1x L4 (23034 MiB) on a node with 9.6 GiB free for a pod (first lab run)."""

    FREE = int(9.63 * (1 << 30))

    def _mib(self, s):
        self.assertTrue(s["memory"].endswith("Mi"))
        return int(s["memory"][:-2]) * (1 << 20)

    def test_n_lowered_to_fit_host_memory(self):
        s = mxp({"HPL_MEM_FRACTION": "0.8"}, self.FREE)
        n = s["hpl"]["N"]
        self.assertEqual(n % s["hpl"]["NB"], 0)
        self.assertLessEqual(n * n * 8 + b.HPL_MXP_HOST_HEADROOM, self.FREE)
        self.assertLessEqual(self._mib(s), self.FREE)
        self.assertTrue(any("N lowered" in x for x in s["notes"]))

    def test_large_host_keeps_gpu_sized_n(self):
        s = mxp({"HPL_MEM_FRACTION": "0.8"}, 512 << 30)
        self.assertEqual(s["hpl"]["N"], b.hpl_problem_size(23034 * (1 << 20), 0.8, s["hpl"]["NB"]))
        self.assertEqual(s["notes"], [])

    def test_explicit_n_that_does_not_fit_is_refused(self):
        with self.assertRaises(UserError):
            mxp({"HPL_N": "40960"}, self.FREE)

    def test_too_little_host_memory_is_refused(self):
        with self.assertRaises(UserError):
            mxp({"HPL_MEM_FRACTION": "0.8"}, 3 << 30)

    def test_matrix_is_split_across_nodes(self):
        one = mxp({"HPL_N": "24576"}, 64 << 30)
        two = mxp({"HPL_N": "24576"}, 64 << 30, nodes=("n1", "n2"))
        self.assertLess(self._mib(two), self._mib(one))


class DcgmParams(unittest.TestCase):
    def test_params_are_passed_and_recorded(self):
        p = "pcie.h2d_d2h_single_pinned.min_pci_width=8;pcie.h2d_d2h_single_unpinned.min_pci_width=8"
        s = spec("dcgm", {"DCGM_LEVEL": "2", "DCGM_PARAMS": p})
        self.assertIn(f"dcgmi diag -r 2 -p '{p}' -j", s["command"])
        self.assertTrue(any("thresholds changed" in n for n in s["notes"]))

    def test_shell_metacharacters_are_refused(self):
        for bad in ("x=1'; rm -rf /", "a=$(id)", "a=1 b=2", "noequals"):
            with self.assertRaises(UserError, msg=bad):
                spec("dcgm", {"DCGM_LEVEL": "2", "DCGM_PARAMS": bad})

    def test_default_has_no_params(self):
        s = spec("dcgm", {"DCGM_LEVEL": "2"})
        self.assertNotIn(" -p ", s["command"])
        self.assertEqual(s["notes"], [])


class HplDeviceReserve(unittest.TestCase):
    """1x L4: N=48128 (80% of 22.5 GiB) failed in cudaMalloc; HPL took ~9 GiB beyond the matrix."""

    def test_full_profile_leaves_room_for_hpl(self):
        s = spec("hpl", {"HPL_MEM_FRACTION": "0.8"})
        n, mem = s["hpl"]["N"], 23034 * (1 << 20)
        self.assertLess(n, 48128)
        self.assertLessEqual(n * n * 8 + b.HPL_DEVICE_RESERVE_GIB * (1 << 30), mem)
        self.assertTrue(any("N lowered" in x for x in s["notes"]))

    def test_smoke_fraction_is_unchanged(self):
        s = spec("hpl", {"HPL_MEM_FRACTION": "0.1"})
        self.assertEqual(s["hpl"]["N"], 16384)  # ran on the L4 lab: 393 Gflop/s, residual passed
        self.assertEqual(s["notes"], [])

    def test_explicit_n_over_the_cap_is_refused(self):
        with self.assertRaises(UserError):
            spec("hpl", {"HPL_N": "48128"})

    def test_large_gpus_are_bound_by_the_fraction(self):
        big = gpus(8, name="NVIDIA B300", mib=275040, cc="10.3")
        s = spec("hpl", {"HPL_MEM_FRACTION": "0.8"}, count=8, gpu_list=big)
        self.assertEqual(s["notes"], [])


class ModeR(unittest.TestCase):
    """Mode R: a standalone RHEL server, no OpenShift."""

    def test_payload_benchmarks_run_natively(self):
        for bench, values in (("gpu-burn", {"DURATION": "30", "LOAD": "smoke"}), ("nccl", {})):
            s = spec(bench, values, mode="rhel")
            self.assertEqual(s["runner"], "native")
            self.assertEqual(s["security"], "server process (no OpenShift)")

    def test_hpl_runs_the_ngc_image_under_podman(self):
        for bench in ("hpl", "hpl-mxp"):
            s = spec(bench, {"HPL_MEM_FRACTION": "0.3"}, mode="rhel")
            self.assertEqual(s["runner"], "podman")
            self.assertEqual(s["image_key"], "IMAGE_HPC_BENCHMARKS")

    def test_dcgm_uses_a_running_host_engine_when_there_is_one(self):
        s = spec("dcgm", {"DCGM_LEVEL": "1"}, mode="rhel")
        self.assertEqual(s["runner"], "native")
        self.assertIn("dcgmi discovery -l >/dev/null 2>&1", s["command"])
        self.assertIn('kill "$he"', s["command"])
        self.assertNotIn("%1", s["command"])
        # The OpenShift modes still start their own host engine in the DCGM image.
        self.assertIn("kill %1", spec("dcgm", {"DCGM_LEVEL": "1"})["command"])

    def test_multinode_nccl_is_not_offered(self):
        with self.assertRaises(UserError):
            spec("nccl", {"NCCL_TRANSPORT": "tcp"}, mode="rhel", nodes=("a", "b"))

    def test_vdbench_writes_to_the_dedicated_mount(self):
        s = spec("vdbench", {"VDB_TARGET": "host-dir", "VDB_HOST_DIR": "/mnt/test", "VDB_WORKLOADS": "seq-read"},
                 mode="rhel", count=0, gpu_list=[])
        self.assertIn("anchor=/mnt/test/rhcos-gpu-bench-vdbench", s["files"]["vdbench.params"])
        with self.assertRaises(UserError):
            spec("vdbench", {"VDB_TARGET": "pvc", "VDB_WORKLOADS": "seq-read"}, mode="rhel", count=0, gpu_list=[])

    def test_openshift_modes_have_no_runner(self):
        self.assertIsNone(spec("gpu-burn", {"DURATION": "30", "LOAD": "smoke"})["runner"])

    def test_every_profile_that_fits_a_single_server_builds(self):
        from benchlib import profiles
        d = os.path.join(ROOT, "profiles", "benchmarks")
        for f in sorted(os.listdir(d)):
            values = profiles.load(os.path.join(d, f))
            if "multinode" in f or values["BENCHMARK"] == "vdbench":
                continue
            with self.subTest(profile=f):
                s = b.build_spec(values["BENCHMARK"], f[:-4], values, "rhel", ["srv"], 8,
                                 gpus(8, "NVIDIA B300 SXM6 AC", 275040, "10.3"), ROOT, "r", node_free_memory=2 << 40)
                self.assertIn(s["runner"], ("native", "podman"))


class PullRef(unittest.TestCase):
    D = "sha256:848d0dede0058d7fd5aff6a25d4282412090a72a7d6b524ac3aba781331524e7"

    def test_tag_and_digest_keeps_the_digest(self):
        self.assertEqual(b.pull_ref(f"nvcr.io/nvidia/hpc-benchmarks:26.02.01@{self.D}"),
                         f"nvcr.io/nvidia/hpc-benchmarks@{self.D}")

    def test_registry_port_is_not_a_tag(self):
        self.assertEqual(b.pull_ref(f"mirror.lab:5000/nvidia/hpc-benchmarks@{self.D}"),
                         f"mirror.lab:5000/nvidia/hpc-benchmarks@{self.D}")
        self.assertEqual(b.pull_ref(f"mirror.lab:5000/nvidia/hpc:1@{self.D}"),
                         f"mirror.lab:5000/nvidia/hpc@{self.D}")

    def test_without_digest_unchanged(self):
        self.assertEqual(b.pull_ref("nvcr.io/nvidia/hpc-benchmarks:26.02.01"),
                         "nvcr.io/nvidia/hpc-benchmarks:26.02.01")


if __name__ == "__main__":
    unittest.main()
