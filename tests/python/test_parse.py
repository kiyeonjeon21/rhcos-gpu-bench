import unittest

from benchlib import parse
from tests.python.helpers import fixture


class GpuBurn(unittest.TestCase):
    def setUp(self):
        self.m = parse.parse_gpu_burn(fixture("outputs", "synthetic-gpu-burn-2gpu.log"))

    def test_verdicts_come_from_the_final_summary(self):
        self.assertTrue(self.m["parse_ok"])
        self.assertFalse(self.m["passed"])
        self.assertEqual([g["result"] for g in self.m["gpus"]], ["OK", "FAULTY"])

    def test_errors_are_summed_across_reset_windows(self):
        # Window 1 ends at 2 errors, window 2 at 3: gpu-burn resets the counter at each summary.
        self.assertEqual(self.m["gpus"][1]["errors"], 5)
        self.assertEqual(self.m["gpus"][0]["errors"], 0)
        self.assertEqual(self.m["total_errors"], 5)

    def test_steady_state_ignores_warmup(self):
        g0 = self.m["gpus"][0]
        self.assertEqual(g0["gflops_max"], 12160.0)
        self.assertGreaterEqual(g0["gflops_steady_median"], 12100.0)
        self.assertEqual(g0["precision"], "floats")

    def test_empty_output_is_not_a_pass(self):
        m = parse.parse_gpu_burn("")
        self.assertFalse(m["parse_ok"])
        self.assertFalse(m["passed"])


class Nccl(unittest.TestCase):
    def setUp(self):
        self.m = parse.parse_nccl(fixture("outputs", "synthetic-nccl-4gpu.log"))

    def test_sections_per_op(self):
        self.assertEqual(sorted(self.m["ops"]), ["all_gather", "all_reduce"])
        ar = self.m["ops"]["all_reduce"]
        self.assertEqual(len(ar["rows"]), 3)
        self.assertEqual(ar["peak_busbw_gbs"], 19.32)
        self.assertEqual(ar["peak_at_bytes"], 67108864)
        self.assertAlmostEqual(ar["avg_busbw_gbs"], 10.7933)
        self.assertEqual(ar["out_of_bounds"], 0)

    def test_na_wrong_column_is_not_an_error(self):
        ag = self.m["ops"]["all_gather"]
        self.assertIsNone(ag["rows"][0]["oop_wrong"])
        self.assertEqual(ag["wrong_values"], 0)
        self.assertTrue(self.m["passed"])

    def test_wrong_values_fail_the_run(self):
        text = fixture("outputs", "synthetic-nccl-4gpu.log").replace(
            "   19.32       0", "   19.32       3", 1)
        self.assertFalse(parse.parse_nccl(text)["passed"])

    def test_headline(self):
        self.assertEqual(self.m["headline"]["value"], 19.32)


class Hpl(unittest.TestCase):
    def test_nvidia_format_with_per_gpu_column(self):
        m = parse.parse_hpl(fixture("outputs", "synthetic-hpl.log"))
        self.assertTrue(m["passed"])
        run = m["runs"][0]
        self.assertEqual((run["N"], run["NB"], run["P"], run["Q"]), (34816, 1024, 2, 2))
        self.assertEqual(run["gflops"], 672.7)
        self.assertEqual(run["gflops_per_gpu"], 168.2)

    def test_failed_residual(self):
        m = parse.parse_hpl(fixture("outputs", "synthetic-hpl.log").replace("PASSED", "FAILED"))
        self.assertTrue(m["parse_ok"])
        self.assertFalse(m["passed"])

    def test_no_residual_check_is_not_a_pass(self):
        text = "\n".join(l for l in fixture("outputs", "synthetic-hpl.log").splitlines() if "Ax-b" not in l)
        self.assertFalse(parse.parse_hpl(text)["passed"])

    def test_mxp_total_not_lu(self):
        m = parse.parse_hpl_mxp(fixture("outputs", "synthetic-hpl-mxp.log"))
        self.assertTrue(m["passed"])
        self.assertEqual(m["gflops"], 12345.0)
        self.assertEqual(m["lu_gflops"], 15012.0)


class Dcgm(unittest.TestCase):
    def test_failed_test_is_reported(self):
        m = parse.parse_dcgm(fixture("outputs", "synthetic-dcgm-diag.json"))
        self.assertTrue(m["parse_ok"])
        self.assertFalse(m["passed"])
        self.assertEqual(m["failed_tests"], ["memory"])

    def test_garbage(self):
        self.assertFalse(parse.parse_dcgm("not json")["parse_ok"])


class Telemetry(unittest.TestCase):
    def test_stats_and_clock_event_reasons(self):
        t = parse.summarize_telemetry(fixture("outputs", "synthetic-telemetry.csv"))
        self.assertTrue(t["sampled"])
        g1 = t["gpus"]["1"]
        self.assertEqual(g1["samples"], 2)
        self.assertEqual(g1["stats"]["temperature.gpu"]["max"], 66.0)
        # 0x4 = SW power cap, 0x20 = SW thermal slowdown
        self.assertEqual(g1["clock_event_reason_samples"], {"sw_power_cap": 2, "sw_thermal_slowdown": 1})


class SmiHealth(unittest.TestCase):
    XML = """<?xml version="1.0" ?><nvidia_smi_log><driver_version>580.95.05</driver_version>
<cuda_version>13.0</cuda_version><gpu id="00000000:38:00.0"><product_name>NVIDIA L4</product_name>
<uuid>GPU-1</uuid><ecc_errors><volatile><sram_correctable>{c}</sram_correctable>
<dram_uncorrectable>0</dram_uncorrectable></volatile></ecc_errors></gpu></nvidia_smi_log>"""

    def test_delta(self):
        before = parse.smi_health(self.XML.format(c=1))
        after = parse.smi_health(self.XML.format(c=4))
        self.assertEqual(before["driver_version"], "580.95.05")
        self.assertEqual(parse.health_delta(before, after)["GPU-1"]["ecc_delta"], {"volatile_sram_correctable": 3})



class Captured(unittest.TestCase):
    """Real output from the first lab run: 1x L4, OCP 4.20.46, driver 595.91.07, Mode C (sanitized)."""

    def test_gpu_burn(self):
        m = parse.parse_gpu_burn(fixture("outputs", "captured-gpu-burn-l4x1-smoke.log"))
        self.assertTrue(m["parse_ok"])
        self.assertTrue(m["passed"])
        self.assertGreater(m["headline"]["value"], 1000)

    def test_nccl_single_rank_uses_algorithm_bandwidth(self):
        m = parse.parse_nccl(fixture("outputs", "captured-nccl-l4x1-smoke.log"))
        self.assertTrue(m["passed"])
        self.assertEqual(m["ranks"], 1)
        self.assertIn("algorithm bandwidth", m["headline"]["name"])
        self.assertGreater(m["headline"]["value"], 0)

    def test_nccl_multi_rank_uses_bus_bandwidth(self):
        m = parse.parse_nccl(fixture("outputs", "synthetic-nccl-4gpu.log"))
        self.assertEqual(m["ranks"], 4)
        self.assertIn("bus bandwidth", m["headline"]["name"])

    def test_dcgm(self):
        m = parse.parse_dcgm(fixture("outputs", "captured-dcgm-r1-l4.json"))
        self.assertTrue(m["passed"])
        self.assertEqual(m["headline"]["value"], "1/1")

    def test_telemetry_maps_renamed_columns(self):
        # nvidia-smi prints clocks.sm as "clocks.current.sm [MHz]".
        t = parse.summarize_telemetry(fixture("outputs", "captured-telemetry-l4x1-gpu-burn.csv"))
        stats = t["gpus"]["0"]["stats"]
        self.assertIn("clocks.sm", stats)
        self.assertGreater(stats["clocks.sm"]["max"], 1000)
        self.assertIn("sw_power_cap", t["gpus"]["0"]["clock_event_reason_samples"])


class KernelEvents(unittest.TestCase):
    def _run(self, events):
        import json
        import os
        import tempfile
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "raw"))
        with open(os.path.join(d, "run-spec.json"), "w") as fh:
            json.dump({"benchmark": "gpu-burn", "result_class": "gpu-burn-fp32"}, fh)
        with open(os.path.join(d, "raw", "stdout.log"), "w") as fh:
            fh.write(fixture("outputs", "captured-gpu-burn-l4x1-smoke.log"))
        with open(os.path.join(d, "events.log"), "w") as fh:
            fh.write(events)
        return parse.parse_run(d)

    def test_note_about_unreadable_log_is_not_an_xid(self):
        # Seen on the lab when the GPU node was removed before the run's events were read.
        m = self._run("n1: kernel log not readable for n1; Xid events were not collected\n")
        self.assertEqual(m["xid_events"], [])
        self.assertFalse(m["kernel_log_collected"])

    def test_empty_log_means_collected_and_clean(self):
        m = self._run("")
        self.assertEqual(m["xid_events"], [])
        self.assertTrue(m["kernel_log_collected"])

    def test_driver_xid_is_counted(self):
        m = self._run("n1: [ 12.3] NVRM: Xid (PCI:0000:31:00): 79, pid=1, GPU has fallen off the bus.\n"
                      "n1: [ 12.4] NVRM: GPU at PCI:0000:31:00: GPU-x\n")
        self.assertEqual(len(m["xid_events"]), 1)
        self.assertTrue(m["kernel_log_collected"])


if __name__ == "__main__":
    unittest.main()
